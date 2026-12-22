"""Read the latest validated snapshot. No platform credentials or outbound requests."""
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.routes.agents import console

router = APIRouter()


class Resource(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    type: Literal["node", "lxc", "qemu", "storage"]
    node: str = Field(max_length=128)
    name: str = Field(default="", max_length=256)
    storage: str = Field(default="", max_length=128)
    shared: bool = False
    vmid: int | None = None
    status: str = Field(max_length=32)
    cpu: float | None = Field(default=None, ge=0)
    maxcpu: int | None = None
    mem: int | None = None
    maxmem: int | None = None
    disk: int | None = None
    maxdisk: int | None = None
    uptime: int | None = None


class Snapshot(BaseModel):
    resources: list[Resource] | None = None
    error: str | None = Field(default=None, max_length=100)


def summarize(device):
    cluster = {key: device[key] for key in ("id", "name", "last_seen")}
    if not device["online"]:
        return dict(cluster, error="Agent offline")
    try:
        snap = Snapshot.model_validate(device["data"])
    except ValidationError:
        return dict(cluster, error="Invalid agent report")
    if snap.error or not snap.resources:
        return dict(cluster, error=snap.error or "No visible resources")
    nodes, guests, storage = [], [], {}
    for item in snap.resources:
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


@router.get("/status")
async def status(hub=Depends(console)):
    return [summarize(device) for device in hub.list("pve")]
