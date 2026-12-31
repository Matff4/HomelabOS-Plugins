"""One PVE poll per cluster with opt-in local guest controls."""
import asyncio
import http.client
import json
import re
import secrets
import ssl
import time
from typing import Literal
from urllib.parse import quote, urlencode, urlsplit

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
    manage: bool = False

    def origin(self):
        if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?/?", self.url):
            raise ValueError()
        url = urlsplit(self.url)
        if url.port == 0:
            raise ValueError()
        return url


class PollError(Exception):
    pass


def api(cfg, path, form=None):
    origin = cfg.origin()
    conn = http.client.HTTPSConnection(origin.hostname, origin.port or 443,
                                       timeout=8, context=ssl.create_default_context())
    try:
        # Never follow a redirect with the token. No arbitrary request paths.
        headers = {"Authorization": f"PVEAPIToken={cfg.token_id}={cfg.secret}"}
        if form is None:
            conn.request("GET", "/api2/json/" + path, headers=headers)
        else:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            conn.request("POST", "/api2/json/" + path, body=urlencode(form), headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            raise PollError(f"PVE HTTP {response.status}")
        limit = 4 << 20
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise PollError("PVE response exceeds 4 MiB")
        return json.loads(raw)["data"]
    except ssl.SSLError:
        raise PollError("PVE TLS verification failed") from None
    except (OSError, http.client.HTTPException):
        raise PollError("Cannot reach PVE") from None
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise PollError("Invalid PVE response") from None
    finally:
        conn.close()


def poll(cfg):
    rows = api(cfg, "cluster/resources")
    try:
        resources = [Resource.model_validate(r) for r in rows
                     if r.get("type") in ("node", "lxc", "qemu", "storage")
                     and r.get("template") not in (1, "1", True)]
    except (ValueError, TypeError, AttributeError):
        raise PollError("Invalid PVE response") from None
    if not any(r.type == "node" for r in resources):
        raise PollError("No nodes visible. Check user and token permissions.")
    return summarize(resources, cfg.name)


class Monitor:
    def __init__(self, store):
        self.store = store
        self.snapshot = None
        self.error = None
        self.lock = asyncio.Lock()
        self.closed = False
        self.config = None
        self.pending = {}
        self.jobs = []
        self.tasks = set()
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
        for watcher in monitor.tasks:
            watcher.cancel()
    return close


@router.get("/status")
async def status():
    return monitor.result()


@router.get("/connection")
async def connection():
    cfg = monitor.config
    return {"configured": bool(cfg), "manage": bool(cfg and cfg.manage), "name": cfg.name if cfg else "",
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
        monitor.pending.clear()
        monitor.jobs.clear()
        monitor.config, monitor.snapshot, monitor.error = cfg, result, None
    return {"nodes": len(result["nodes"]), "guests": len(result["guests"])}


@router.delete("/connection")
async def disconnect():
    async with monitor.lock:
        if monitor.closed:
            raise HTTPException(409, "Plugin was reloaded")
        monitor.store.clear()
        monitor.pending.clear()
        monitor.jobs.clear()
        monitor.config = monitor.snapshot = monitor.error = None
    return {"ok": True}


class GuestAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vmid: int = Field(strict=True, ge=100, le=999999999)
    node: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9.-]{0,62}$")
    type: Literal["qemu", "lxc"]
    name: str = Field(max_length=256)
    action: Literal["start", "shutdown", "reboot", "backup"]
    storage: str | None = Field(default=None, pattern=r"^[a-zA-Z][a-zA-Z0-9_.-]{0,63}$")


class Confirmation(BaseModel):
    ticket: str = Field(pattern=r"^[a-f0-9]{48}$")


def require_management():
    if monitor.closed or not monitor.config or not monitor.config.manage:
        raise HTTPException(409, "Enable touchscreen management in PVE settings.")
    return monitor.config


def check_guest(snapshot, req):
    if not any(n["node"] == req.node and n["status"] == "online" for n in snapshot["nodes"]):
        raise HTTPException(409, "Node unavailable. Refresh guest list.")
    guest = next((g for g in snapshot["guests"] if g["vmid"] == req.vmid), None)
    if not guest or any(guest[k] != getattr(req, k) for k in ("node", "name", "type")):
        raise HTTPException(409, "Guest changed or migrated. Refresh guest list.")
    states = {"start": ("stopped",), "backup": ("running", "stopped")}
    if guest["status"] not in states.get(req.action, ("running",)):
        raise HTTPException(409, "Guest state changed. Refresh guest list.")
    if any(j["vmid"] == req.vmid and not j["done"] for j in monitor.jobs):
        raise HTTPException(409, "This guest already has a task in progress.")


def targets(cfg, node):
    rows = api(cfg, f"nodes/{node}/storage?content=backup")
    if not isinstance(rows, list):
        raise PollError("Invalid storage list")
    return [dict(id=r["storage"], free=r.get("avail")) for r in rows if isinstance(r, dict)
            and r.get("active") in (1, "1") and r.get("enabled", 1) in (1, "1")
            and "backup" in str(r.get("content", "")).split(",")
            and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{0,63}", str(r.get("storage", "")))]


async def read(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except PollError as exc:
        raise HTTPException(409, str(exc)) from None


@router.get("/targets")
async def backup_targets(node: str):
    cfg = require_management()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,62}", node) or not any(
            n["node"] == node for n in (monitor.snapshot or {}).get("nodes", [])):
        raise HTTPException(400, "Unknown node")
    return await read(targets, cfg, node)


@router.post("/prepare")
async def prepare(req: GuestAction):
    async with monitor.lock:
        require_management()
        if bool(req.storage) != (req.action == "backup"):
            raise HTTPException(400, "Select a backup destination for backup only.")
        if not monitor.snapshot or monitor.error or time.time()-monitor.snapshot["last_seen"] > 60:
            raise HTTPException(409, "Wait for a healthy PVE reading.")
        check_guest(monitor.snapshot, req)
        now = time.monotonic()
        monitor.pending = {k: v for k, v in monitor.pending.items() if v[0] > now and v[1].vmid != req.vmid}
        key = secrets.token_hex(24)
        monitor.pending[key] = (now+45, req)
        return {"ticket": key}


def launch(cfg, req):
    if req.action == "backup":
        return api(cfg, f"nodes/{req.node}/vzdump", dict(vmid=req.vmid, storage=req.storage,
                   mode="snapshot", compress="zstd", remove=0))
    return api(cfg, f"nodes/{req.node}/{req.type}/{req.vmid}/status/{req.action}", {})


async def follow(cfg, job, upid):
    path = f"nodes/{job['node']}/tasks/{quote(upid, safe='')}/status"
    while not monitor.closed and monitor.config is cfg:
        await asyncio.sleep(4)
        try:
            state = await asyncio.to_thread(api, cfg, path)
            if isinstance(state, dict) and state.get("status") == "stopped":
                job.update(done=True, result="Completed" if state.get("exitstatus") == "OK"
                           else "Check task log in PVE")
                return
            job["result"] = "Running"
        except PollError:
            job["result"] = "Status unavailable · check PVE"


@router.post("/execute")
async def execute(confirm: Confirmation):
    async with monitor.lock:
        cfg = require_management()
        pending = monitor.pending.pop(confirm.ticket, None)
        if not pending or pending[0] < time.monotonic():
            raise HTTPException(409, "Confirmation expired. Select the guest again.")
        req = pending[1]
        snapshot = await read(poll, cfg)
        check_guest(snapshot, req)
        if req.storage and not any(t["id"] == req.storage for t in await read(targets, cfg, req.node)):
            raise HTTPException(409, "Backup destination unavailable.")
        require_management()
        try:
            upid = await asyncio.to_thread(launch, cfg, req)
        except PollError as exc:
            raise HTTPException(409, f"{exc}. Check PVE tasks before retrying.") from None
        if not isinstance(upid, str) or not upid.startswith(f"UPID:{req.node}:") or len(upid)>1024:
            raise HTTPException(409, "No task ID returned. Check PVE tasks before retrying.")
        job = dict(req.model_dump(), done=False, result="Submitted", started=time.time())
        monitor.jobs = [job] + [j for i,j in enumerate(monitor.jobs) if i < 19 or not j["done"]]
        task = asyncio.create_task(follow(cfg, job, upid))
        monitor.tasks.add(task)
        task.add_done_callback(monitor.tasks.discard)
        return job


@router.get("/operations")
async def operations():
    return {"manage": bool(monitor.config and monitor.config.manage), "jobs": monitor.jobs,
            "clusters": monitor.result()}
