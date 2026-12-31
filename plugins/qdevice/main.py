"""Read the independent QNetd service without access to its NSS database."""
import asyncio
import re
from ipaddress import IPv4Address

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from core.console import console

router = APIRouter(dependencies=[Depends(console)])
SOCKET = "/run/hos-qdevice.sock"


class Watch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    cluster: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")
    first: IPv4Address
    second: IPv4Address


def setup(services):
    global store
    store = services["@credentials"]


def parse(raw, watch):
    status, marker, clients = raw.partition("---clients---\n")
    fields = dict(re.findall(r"^([^:\n]+):[ \t]*(.*)$", status, re.M))
    address, port = fields["QNetd address"].rsplit(":", 1)
    if not marker or port != "5403":
        raise ValueError()
    host = str(IPv4Address(address))
    selected = None
    if watch:
        selected = []
        current = None
        for line in clients.splitlines():
            cluster = re.match(r'\s*Cluster "([^"]+)"', line)
            if cluster:
                current = cluster[1]
            peer = re.match(r"\s*Client address:\s*(?:\[?::ffff:)?([0-9.]+)(?:\]?:\d+)?\s*$", line)
            if peer and current == watch["cluster"]:
                selected.append(peer[1])
    return dict(address=host, tls=fields["TLS"], clients=int(fields["Connected clients"]),
                clusters=int(fields["Connected clusters"]), peers=selected, details=clients.strip())


async def report():
    watch = store.read()
    try:
        async with asyncio.timeout(4):
            reader, writer = await asyncio.open_unix_connection(SOCKET)
            try:
                raw = await reader.readuntil(b"---end---\n")
            finally:
                writer.close()
                await writer.wait_closed()
        data = parse(raw.decode().removesuffix("---end---\n"), watch)
    except (OSError, EOFError, ValueError, KeyError, asyncio.LimitOverrunError, AttributeError):
        data = None
    return {"watch": watch, "status": data}


@router.get("/witness")
async def witness():
    return await report()


@router.put("/witness")
async def configure(request: Request):
    try:
        watch = Watch.model_validate_json(await request.body())
        if watch.first == watch.second or any(ip.is_unspecified or ip.is_loopback or
               ip.is_multicast or ip.is_reserved for ip in (watch.first, watch.second)):
            raise ValueError()
    except ValueError:
        raise HTTPException(400, "Provide the exact cluster name and two different node IPv4 addresses.") from None
    store.write(watch.model_dump(mode="json"))
    return await report()
