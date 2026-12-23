"""Outbound collectors pair once, then present client certificates on every report."""

import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import ssl
import time
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from pydantic import BaseModel, ConfigDict, Field

from fastapi import APIRouter, Depends, HTTPException
from pydantic_settings import BaseSettings, SettingsConfigDict

from core.console import console
from core.settings import settings

log = logging.getLogger(__name__)


class Pair(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    op: Literal["pair"]
    secret: str = Field(pattern=r"^[a-zA-Z0-9_-]{22}$")
    key: str = Field(max_length=256)
    name: str = Field(min_length=1, max_length=64, pattern=r"^[\w. -]+$")


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["report"]
    version: str = Field(pattern=r"^\d+\.\d+\.\d+$", max_length=30)
    metrics: dict[Literal["pve"], dict]


def save(path, data):
    tmp = path.with_suffix(".tmp")
    with open(tmp, "wb", opener=lambda name, flags: os.open(name, flags, 0o600)) as f:
        f.write(data)
    tmp.replace(path)


def key_bytes(key):
    return key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())


def issue(name, public, signing_key, ca=None, *, client=False):
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(subject)
            .issuer_name(ca.subject if ca else subject)
            .serial_number(x509.random_serial_number()).public_key(public)
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=730 if client else 3650))
            .add_extension(x509.BasicConstraints(ca=ca is None, path_length=None), True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                signing_key.public_key()), False)
            .add_extension(x509.KeyUsage(True, False, False, False, False, ca is None,
                                         ca is None, False, False), True))
    if ca:
        usage = ExtendedKeyUsageOID.CLIENT_AUTH if client else ExtendedKeyUsageOID.SERVER_AUTH
        cert = cert.add_extension(x509.ExtendedKeyUsage([usage]), False)
        if not client:
            cert = cert.add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), False)
    return cert.sign(signing_key, hashes.SHA256())


class AgentHub:
    def __init__(self, data: Path):
        self.root = data / "agents"
        self.registry = self.root / "agents.json"
        self.devices = {}
        self.samples = {}
        self.invite = None
        self.server = None

    def context(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        ca_path, tls_path = self.root / "authority.pem", self.root / "server.pem"
        if not ca_path.exists() and not self.registry.exists():
            key = ec.generate_private_key(ec.SECP256R1())
            ca = issue("HomelabOS Agent CA", key.public_key(), key)
            save(ca_path, key_bytes(key) + ca.public_bytes(ser.Encoding.PEM))
        raw = ca_path.read_bytes()
        self.key = ser.load_pem_private_key(raw, password=None)
        self.ca = x509.load_pem_x509_certificate(raw)
        self.ca_pem = self.ca.public_bytes(ser.Encoding.PEM).decode()
        if not tls_path.exists():
            key = ec.generate_private_key(ec.SECP256R1())
            cert = issue("homelabos-core", key.public_key(), self.key, self.ca)
            save(tls_path, key_bytes(key) + cert.public_bytes(ser.Encoding.PEM))
        self.pin = x509.load_pem_x509_certificate(tls_path.read_bytes()).fingerprint(hashes.SHA256())
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(tls_path)
        ctx.load_verify_locations(cadata=self.ca_pem)
        ctx.verify_mode = ssl.CERT_OPTIONAL  # only enrollment accepts a missing client cert
        return ctx

    async def start(self, host, port):
        if self.registry.exists():
            self.devices = json.loads(self.registry.read_text(encoding="utf-8"))
        self.server = await asyncio.start_server(
            self.receive, host, port, ssl=self.context(), ssl_handshake_timeout=5,
            limit=524288, ssl_shutdown_timeout=2,
        )
        self.port = self.server.sockets[0].getsockname()[1]

    def close(self):
        if self.server:
            self.server.close()
        self.server = None
        self.invite = None

    def create_invite(self):
        secret = secrets.token_bytes(16)
        self.invite = (base64.urlsafe_b64encode(secret).decode().rstrip("="), time.monotonic()+300)
        return base64.urlsafe_b64encode(self.pin + secret).decode()

    def update(self, devices):
        save(self.registry, json.dumps(devices).encode())
        self.devices = devices

    def remove(self, uid):
        self.update({k: v for k, v in self.devices.items() if k != uid})
        self.samples.pop(uid, None)

    def enroll(self, msg):
        if not self.invite or time.monotonic() >= self.invite[1]:
            return None
        if not secrets.compare_digest(msg.secret, self.invite[0]):
            return None
        public = ser.load_der_public_key(base64.b64decode(msg.key, validate=True))
        if not isinstance(public, ec.EllipticCurvePublicKey) or public.curve.name != "secp256r1":
            return None
        cert = issue(secrets.token_hex(16), public, self.key, self.ca, client=True)
        uid = cert.fingerprint(hashes.SHA256()).hex()
        self.update(self.devices | {uid: {
            "name": msg.name, "paired": int(time.time()),
            "expires": int(cert.not_valid_after_utc.timestamp()),
        }})
        self.invite = None
        return {"ok": True, "cert": cert.public_bytes(ser.Encoding.PEM).decode(), "ca": self.ca_pem}

    async def receive(self, reader, writer):
        try:
            peer = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            data = await asyncio.wait_for(reader.readline(), timeout=6)
            reply = None
            if self.server and not peer:
                reply = self.enroll(Pair.model_validate_json(data))
            elif self.server:
                uid = hashlib.sha256(peer).hexdigest()
                if uid in self.devices:
                    report = Report.model_validate_json(data)
                    self.samples[uid] = (time.time(), report)
                    reply = {"ok": True}
            writer.write(json.dumps(reply or {"ok": False}).encode()+b"\n")
            await writer.drain()
        except (ValueError, TypeError, OSError, TimeoutError):
            # Never log submitted keys, pairing secrets or reports.
            pass
        finally:
            writer.close()

    def list(self, integration=None):
        rows = []
        for uid, device in self.devices.items():
            seen, report = self.samples.get(uid, (None, None))
            metrics = report.metrics if report else {}
            row = dict(device, id=uid, last_seen=seen, online=bool(seen and time.time()-seen < 60),
                       version=report.version if report else None, integrations=list(metrics))
            if integration:
                if integration not in metrics:
                    continue
                row["data"] = metrics[integration] if row["online"] else {}
            rows.append(row)
        return rows


class ListenerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="HOMELABOS_", env_file=".env", extra="ignore")
    agent_port: int = Field(default=8443, ge=1, le=65535)


@contextmanager
def service_for(consumer):
    # Consumers receive copies of snapshots, never the enrollment authority.
    def snapshots(integration):
        if not integration or health_message():
            return []
        return deepcopy(hub.list(integration))
    yield snapshots


router = APIRouter()
hub = None


def setup(services):
    global hub
    hub = AgentHub(settings.data_dir)
    port = 0 if settings.dev else ListenerSettings().agent_port

    async def listen():
        try:
            await hub.start("127.0.0.1" if settings.dev else settings.host, port)
        except (ValueError, OSError):
            log.exception("Agent listener unavailable")

    task = asyncio.get_running_loop().create_task(listen())

    def close():
        task.cancel()
        hub.close()
    return close


def health_message():
    if not hub or not hub.server:
        return "Agent listener unavailable"


def active(_=Depends(console)):
    if health_message():
        raise HTTPException(503, health_message())
    return hub


@router.get("/status")
async def agents(hub=Depends(active)):
    return {"port": hub.port, "devices": hub.list(),
            "pairing": bool(hub.invite and hub.invite[1] > time.monotonic())}


@router.post("/invite")
async def invite(hub=Depends(active)):
    return {"code": hub.create_invite(), "expires_in": 300}


@router.delete("/invite")
async def cancel(hub=Depends(active)):
    hub.invite = None
    return {"ok": True}


@router.delete("/{uid}")
async def revoke(uid: str, hub=Depends(active)):
    if uid not in hub.devices:
        raise HTTPException(404, "Unknown agent")
    hub.remove(uid)
    return {"ok": True}
