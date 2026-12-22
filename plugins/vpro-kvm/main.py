"""An opt-in marker for the separately installed, fixed-target KVM gateway."""
import secrets
import socket

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse

router = APIRouter()
# A fresh value on activation makes the gateway close even long-lived upgrades
# when the plugin is replaced. This is a generation marker, not a credential.
_generation = secrets.token_hex(16)


@router.get("/generation")
async def generation(request: Request):
    if not request.client or request.client.host != "127.0.0.1":
        raise HTTPException(403, "Local gateway only")
    return PlainTextResponse(_generation, headers={"Cache-Control": "no-store"})


@router.get("/status")
async def status():
    return {"entry": "/plugins/vPro-KVM/", "backend": "MeshCentral",
            "backend_reachable": health_message() is None}


def health_message():
    try:
        with socket.create_connection(("127.0.0.1", 4430), timeout=0.3):
            return None
    except OSError:
        return "MeshCentral unavailable. Check the separate vPro-KVM service installation."
