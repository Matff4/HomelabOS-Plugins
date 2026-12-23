"""Read-only direct PVE collection. One poll per cluster across all widgets."""
import asyncio
import http.client
import json
import re
import ssl
import time
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from core.console import console

router = APIRouter(dependencies=[Depends(console)])


class Resource(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    type: Literal["node", "lxc", "qemu", "storage"]
    node: str = Field(max_length=128)
    name: str = Field(default="", max_length=256)
    storage: str = Field(default="", max_length=128)
    shared: bool = False
    vmid: int | None = None
    status: str = Field(default="unknown", max_length=32)
    cpu: float | None = Field(default=None, ge=0)
    maxcpu: int | None = None
    mem: int | None = None
    maxmem: int | None = None
    disk: int | None = None
    maxdisk: int | None = None
    uptime: int | None = None


def summarize(resources, name):
    cluster = dict(id="direct", name=name, last_seen=time.time())
    nodes, guests, storage = [], [], {}
    for item in resources:
        row = item.model_dump()
        if item.type == "node":
            nodes.append(row)
        elif item.type == "storage":
            key = (None if item.shared else item.node, item.storage)
            if key not in storage or item.status == "available":
                storage[key] = row
        else:
            guests.append(row)
    online = [n for n in nodes if n["status"] == "online"]

    def usage(used, total, fraction=False):
        rows = [n for n in online if n[used] is not None and n[total]]
        if not rows or len(rows) < len(online):
            return None
        return sum(n[used] * (n[total] if fraction else 1) for n in rows) / sum(n[total] for n in rows)

    return dict(cluster, cpu=usage("cpu", "maxcpu", True), memory=usage("mem", "maxmem"),
                nodes=sorted(nodes, key=lambda n: n["node"]),
                guests=sorted(guests, key=lambda g: g["vmid"] or 0),
                storage=list(storage.values()))


class Connection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=64)
    url: str = Field(max_length=255)
    token_id: str = Field(pattern=r"^[a-zA-Z0-9._-]+@[a-zA-Z0-9._-]+![a-zA-Z0-9._-]+$", max_length=192)
    secret: str = Field(pattern=r"^[!-~]+$", max_length=256, repr=False)

    def origin(self):
        if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?/?", self.url):
            raise ValueError()
        url = urlsplit(self.url)
        if url.port == 0:
            raise ValueError()
        return url


class PollError(Exception):
    pass


def poll(cfg):
    origin = cfg.origin()
    conn = http.client.HTTPSConnection(origin.hostname, origin.port or 443,
                                       timeout=8, context=ssl.create_default_context())
    try:
        # Never follow a redirect with the token. No arbitrary request paths.
        conn.request("GET", "/api2/json/cluster/resources", headers={
            "Authorization": f"PVEAPIToken={cfg.token_id}={cfg.secret}"})
        response = conn.getresponse()
        if response.status != 200:
            raise PollError(f"PVE HTTP {response.status}")
        limit = 4 << 20
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise PollError("PVE response exceeds 4 MiB")
        rows = json.loads(raw)["data"]
        resources = [Resource.model_validate(r) for r in rows
                     if r.get("type") in ("node", "lxc", "qemu", "storage")
                     and r.get("template") not in (1, "1")]
        if not any(r.type == "node" for r in resources):
            raise PollError("No nodes visible. Check user and token permissions.")
        return summarize(resources, cfg.name)
    except ssl.SSLError:
        raise PollError("PVE TLS verification failed") from None
    except (OSError, http.client.HTTPException):
        raise PollError("Cannot reach PVE") from None
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise PollError("Invalid PVE response") from None
    finally:
        conn.close()


class Monitor:
    def __init__(self, store):
        self.store = store
        self.snapshot = None
        self.error = None
        self.lock = asyncio.Lock()
        self.closed = False
        self.config = None
        try:
            saved = store.read()
            if saved:
                self.config = Connection.model_validate(saved)
                self.config.origin()
        except Exception:
            self.config = None
            self.error = "Unable to open saved credentials"

    async def run(self):
        while True:
            async with self.lock:
                if self.config:
                    try:
                        self.snapshot = await asyncio.to_thread(poll, self.config)
                        self.error = None
                    except PollError as e:
                        self.error = str(e)
                        if self.error in ("PVE HTTP 401", "PVE HTTP 403") or self.error.startswith("No nodes"):
                            self.snapshot = None
            await asyncio.sleep(15)

    def result(self):
        if self.snapshot and 0 <= time.time() - self.snapshot["last_seen"] < 60:
            return [dict(self.snapshot, stale=self.error)]
        if self.config or self.error:
            return [dict(id="direct", name=self.config.name if self.config else "PVE",
                         error=self.error or "Waiting for PVE", last_seen=None)]
        return []


def setup(services):
    global monitor
    monitor = Monitor(services["@credentials"])
    task = asyncio.get_running_loop().create_task(monitor.run())

    def close():
        monitor.closed = True
        task.cancel()
    return close


@router.get("/status")
async def status():
    return monitor.result()


@router.get("/connection")
async def connection():
    cfg = monitor.config
    return {"configured": bool(cfg), "name": cfg.name if cfg else "",
            "url": cfg.url if cfg else "", "error": monitor.error}


@router.put("/connection")
async def configure(request: Request):
    # Parse privately. Framework validation responses may echo submitted values.
    try:
        payload = bytearray()
        async for part in request.stream():
            if len(payload) + len(part) > 4096:
                raise ValueError()
            payload.extend(part)
        cfg = Connection.model_validate_json(payload)
        cfg.origin()
    except ValueError:
        raise HTTPException(400, "Check the HTTPS origin, cluster name, token ID and secret.") from None
    async with monitor.lock:
        try:
            result = await asyncio.to_thread(poll, cfg)
        except PollError as e:
            raise HTTPException(400, str(e)) from None
        if monitor.closed:
            raise HTTPException(409, "Plugin was reloaded")
        monitor.store.write(cfg.model_dump())
        monitor.config, monitor.snapshot, monitor.error = cfg, result, None
    return {"nodes": len(result["nodes"]), "guests": len(result["guests"])}


@router.delete("/connection")
async def disconnect():
    async with monitor.lock:
        if monitor.closed:
            raise HTTPException(409, "Plugin was reloaded")
        monitor.store.clear()
        monitor.config = monitor.snapshot = monitor.error = None
    return {"ok": True}
