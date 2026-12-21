"""SmartPDU USB monitor and explicitly confirmed, board-timed rack cycle."""

import logging
import math
import os
import secrets
import select
import threading
import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from core.settings import settings

router = APIRouter()
logger = logging.getLogger(__name__)
DEVICE = "/dev/serial/by-id/usb-Arduino_LLC_Arduino_Micro-if00"
SAMPLE_SECONDS = 5
SAVE_SECONDS = 15
RETENTION = 30 * 86400
FIELDS = {
    "Pwr": ("watts", "W"), "Erg": ("kwh", "kWh"), "Batt": ("battery_v", "V"),
    "Curr": ("amps", "A"), "Volt": ("volts", "V"), "Freq": ("hz", "Hz"), "PF": ("pf", ""),
}


def parse_status(reply):
    lines = [line.strip() for line in reply.splitlines()]
    result = {}
    for line in lines:
        label, _, raw = line.partition(":")
        if label == "PDU":
            result["relay"] = raw.strip()
        if label in FIELDS:
            key, unit = FIELDS[label]
            parts = raw.split()
            if len(parts) != (2 if unit else 1) or (unit and parts[-1] != unit):
                raise ValueError(f"Unexpected {label} format")
            number = float(parts[0])
            result[key] = number if math.isfinite(number) and number >= 0 else None
    if len(result) != len(FIELDS) + 1 or result["relay"] not in ("ON", "OFF"):
        raise ValueError("Incomplete status frame")
    result["cycle_supported"] = "SmartPDU/2 CYCLE20" in lines
    if not result["cycle_supported"]:
        # Legacy firmware reported the coil state, not the state of the NC load.
        result["relay"] = None
    return result


class SerialPort:
    """One exclusive raw Linux CDC session. No bootloader baud or toggle fallback."""

    def __init__(self, path):
        import fcntl
        import termios
        import tty

        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            tty.setraw(self.fd)
            config = termios.tcgetattr(self.fd)
            config[4] = config[5] = termios.B115200
            termios.tcsetattr(self.fd, termios.TCSANOW, config)
        except Exception:
            self.close()
            raise

    def close(self):
        os.close(self.fd)

    def status(self):
        import termios

        termios.tcflush(self.fd, termios.TCIFLUSH)
        if os.write(self.fd, b"status\n") != 7:
            raise OSError("Incomplete status request")
        data = bytearray()
        end = time.monotonic() + 2.5
        while len(data) < 2048:
            if not select.select([self.fd], [], [], max(0, end - time.monotonic()))[0]:
                raise TimeoutError("SmartPDU status timeout")
            chunk = os.read(self.fd, 512)
            if not chunk:
                raise OSError("USB disconnected")
            data.extend(chunk)
            _, echo, frame = data.partition(b"status\r\n")
            if echo and b"\r\n> " in frame:
                return parse_status(frame.split(b"\r\n> ", 1)[0].decode("ascii"))
        raise ValueError("Oversized USB response")

    def cycle(self):
        # Old firmware treats unknown "pdu ..." commands as toggles. This
        # deliberately uses a different verb. Never retry a partial write.
        command = b"cycle 20 confirm\n"
        if os.write(self.fd, command) != len(command):
            raise OSError("Incomplete cycle request")


class History:
    def __init__(self, database):
        self.database = database
        with database() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS samples (
                ts INTEGER PRIMARY KEY, watts REAL NOT NULL, kwh REAL
            )""")
            self.last = db.execute("SELECT COALESCE(MAX(ts),0) FROM samples").fetchone()[0]

    def record(self, reading):
        now = reading["ts"]
        if reading["watts"] is None or now - self.last < SAVE_SECONDS:
            return
        with self.database() as db:
            db.execute("INSERT INTO samples VALUES (?, ?, ?)", (now, reading["watts"], reading["kwh"]))
            db.execute("DELETE FROM samples WHERE ts < ?", (now - RETENTION,))
        self.last = now

    def query(self, seconds):
        end = int(time.time())
        start = end - seconds
        bucket = max(SAVE_SECONDS, seconds // 180)
        with self.database() as db:
            rows = db.execute("""
                SELECT min(ts) AS ts, round(avg(watts), 2) AS watts,
                       min(watts) AS low, max(watts) AS high, count(*) AS samples
                FROM samples WHERE ts BETWEEN ? AND ?
                GROUP BY (ts - ?) / ? ORDER BY ts
            """, (start, end, start, bucket)).fetchall()
        return {"start": start, "end": end, "bucket": bucket, "points": [dict(row) for row in rows]}


class Monitor:
    def __init__(self, database):
        self.history = History(database)
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.port = None
        self.reading = None
        self.fault = "Waiting for SmartPDU"
        self.last_read = 0
        self.pending = None
        self.cooldown = 0
        self.worker = threading.Thread(target=self.run, name="smart-pdu", daemon=True)

    def disconnect(self):
        self.pending = None
        if self.port is not None:
            port, self.port = self.port, None
            port.close()

    def poll(self):
        with self.lock:
            if time.monotonic() < self.cooldown or self.stop.is_set():
                return
            try:
                if self.port is None:
                    self.port = SerialPort(DEVICE)
                sample = self.port.status()
                sample["ts"] = int(time.time())
                self.reading = sample
                self.last_read = time.monotonic()
                self.fault = None if sample["watts"] is not None else "Meter unavailable"
            except (OSError, ValueError):
                self.fault = "SmartPDU disconnected or invalid response"
                self.disconnect()
                return
        self.history.record(sample)

    def run(self):
        while not self.stop.is_set():
            try:
                self.poll()
            except Exception:
                self.fault = "Monitoring or storage error"
                logger.exception("SmartPDU sampling failed")
            self.stop.wait(SAMPLE_SECONDS)

    def close(self):
        self.stop.set()
        if self.worker.is_alive():
            self.worker.join()
        with self.lock:
            self.disconnect()

    def check_ready(self):
        if (self.stop.is_set() or not self.port or self.fault or not self.reading
                or time.monotonic() - self.last_read > 15 or time.monotonic() < self.cooldown):
            raise HTTPException(409, "SmartPDU is unavailable or busy")
        if not self.reading["cycle_supported"] or self.reading["relay"] != "ON":
            raise HTTPException(409, "Requires SmartPDU/2 with powered outputs")

    def prepare(self):
        with self.lock:
            self.check_ready()
            token = secrets.token_urlsafe(24)
            self.pending = (token, time.monotonic() + 30)
            return {"token": token, "message": (
                "This cuts power to the entire rack, including this Pi, for 20 seconds. "
                "Unsaved data may be lost. The PDU will restore power automatically. "
                "Confirm within 30 seconds."
            )}

    def cycle(self, token):
        with self.lock:
            self.check_ready()
            pending, self.pending = self.pending, None
            if not pending or pending[0] != token or time.monotonic() >= pending[1]:
                raise HTTPException(409, "Expired confirmation. Start again.")
            try:
                # Check the capability again on this same connection. No relay
                # command is sent to unknown firmware or after reconnecting.
                check = self.port.status()
                if not check["cycle_supported"] or check["relay"] != "ON" or check["watts"] is None:
                    raise HTTPException(409, "SmartPDU did not confirm readiness")
                if not settings.mock_hal:
                    os.sync()
                self.cooldown = time.monotonic() + 30
                self.fault = "Power cycle requested"
                self.port.cycle()
            except (OSError, ValueError) as exc:
                self.disconnect()
                self.fault = "Check rack power before trying again"
                raise HTTPException(503, self.fault) from exc
        return {"state": "20-second power cycle requested"}


def setup(services):
    global monitor
    monitor = Monitor(services["database-core"])
    if not settings.mock_hal:
        monitor.worker.start()
    else:
        monitor.fault = "USB disabled in simulation"
    return monitor.close


def health_message():
    return monitor.fault


@router.get("/status")
async def status():
    sample = monitor.reading
    stale = not sample or time.monotonic() - monitor.last_read > 15
    return {"reading": sample, "online": not stale and not monitor.fault,
            "message": monitor.fault or ("Stale reading" if stale else None)}


@router.get("/history")
def history(range: Literal["15m", "1h", "24h", "7d", "30d"] = "1h"):
    windows = {"15m": 900, "1h": 3600, "24h": 86400, "7d": 604800, "30d": RETENTION}
    return monitor.history.query(windows[range])


def require_kiosk(request):
    host = request.headers.get("host")
    if (not request.client or request.client.host != "127.0.0.1"
            or host != f"127.0.0.1:{settings.port}"
            or request.headers.get("origin") != f"http://{host}"
            or request.headers.get("content-type", "").split(";")[0] != "application/json"):
        raise HTTPException(403, "Power cycling is only available at the local kiosk")


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["confirm"]
    token: str


@router.post("/action/pdu_cycle/prepare")
def prepare(request: Request):
    require_kiosk(request)
    return monitor.prepare()


@router.post("/action/pdu_cycle")
def cycle(request: Request, body: Confirmation):
    require_kiosk(request)
    return monitor.cycle(body.token)
