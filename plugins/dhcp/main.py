"""Local kiosk controls for the separately supervised DHCP server."""
import asyncio
import json
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request

from core.console import console

router = APIRouter(dependencies=[Depends(console)])
SOCKET = "/run/hos-dhcp-control.sock"
pending = {}


async def command(data):
    try:
        async with asyncio.timeout(30):
            reader, writer = await asyncio.open_unix_connection(SOCKET, limit=1 << 20)
            try:
                writer.write(json.dumps(data).encode() + b"\n")
                await writer.drain()
                reply = json.loads(await reader.readline())
            finally:
                writer.close()
                await writer.wait_closed()
    except (OSError, ValueError, AttributeError):
        raise HTTPException(503, "DHCP controls unavailable. Check hos-dhcp-control.socket on the Pi.") from None
    if "error" in reply:
        raise HTTPException(400, reply["error"])
    return reply


@router.get("/status")
async def status():
    return await command({"action": "status"})


@router.post("/prepare")
async def prepare(request: Request):
    body = await request.body()
    try:
        data = json.loads(body) if len(body) < 2048 else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or data.get("action") not in ("start", "stop", "save"):
        raise HTTPException(400, "Invalid DHCP command.")
    state = await status()
    action = data["action"]
    if action != "stop" and (data.get("previous") != state["config"] or
                             data.get("enabled") is not state["enabled"]):
        raise HTTPException(409, "Settings changed. Reload the app.")
    change = dict(action=action, previous=state["config"], enabled=state["enabled"])
    if action == "save":
        change["config"] = data.get("config")
        if not (state["enabled"] or state["running"]):
            return await command(change)
    token = secrets.token_urlsafe(24)
    pending.clear()
    pending[token] = (time.monotonic() + 60, change)
    return {"token": token}


@router.post("/confirm")
async def confirm(request: Request):
    body = await request.body()
    entry = pending.pop(body.decode("ascii", "ignore"), None) if len(body) == 32 else None
    if not entry or time.monotonic() >= entry[0]:
        raise HTTPException(409, "Confirmation expired. Refresh and retry.")
    return await command(dict(entry[1], confirmed=True))
