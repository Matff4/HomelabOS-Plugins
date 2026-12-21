"""Headless cooling loop. Dashboard clients only read status and set overrides."""

import logging
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from core.settings import settings

router = APIRouter()
logger = logging.getLogger(__name__)
PULSES_PER_REV = 2
INTERVAL = 2.0
PWM_HZ = 25_000


def temperature():
    if settings.mock_hal:
        return 55.0
    return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000


def duty_for(temp, manual):
    if temp is None or temp >= 75:
        return 100
    if manual is not None:
        return manual
    return round(max(25, 25 + (temp - 45) * 2.5))


class Fan:
    def __init__(self, gpio):
        self.lock = Lock()
        self.stop = Event()
        self.count = 0
        self.manual = None
        self.temp = None
        self.rpm = None
        self.fault = None
        self.duty = 100
        self.pwm = gpio.pwm(18, PWM_HZ)
        gpio.falling_edge(15, self.pulse, debounce_us=1500, carrier=True)
        self.last = monotonic()
        self.worker = Thread(target=self.run, name="cpu-fan", daemon=True)

    def pulse(self):
        with self.lock:
            self.count += 1

    def sample(self, now):
        try:
            temp = temperature()
        except (OSError, ValueError):
            temp = None
        with self.lock:
            elapsed = now - self.last
            self.last = now
            self.rpm = round(self.count * 60 / (elapsed * PULSES_PER_REV))
            self.count = 0
            self.temp = temp
            self.fault = None
            if temp is None:
                self.fault = "Temperature unavailable"
            elif not self.rpm and not settings.mock_hal:
                self.fault = "No tach pulses"
            duty = 100 if self.fault else duty_for(temp, self.manual)
            self.pwm.value = duty / 100
            self.duty = duty

    def run(self):
        while not self.stop.wait(INTERVAL):
            try:
                self.sample(monotonic())
            except Exception:
                logger.exception("Fan control error")
                with self.lock:
                    self.fault = "PWM control error"
                    self.duty = None
                    try:
                        self.pwm.value = 1.0
                        self.duty = 100
                    except Exception:
                        logger.exception("Full duty unavailable")

    def close(self):
        self.stop.set()
        self.worker.join()

    def status(self):
        with self.lock:
            return {"rpm": self.rpm, "temp_c": self.temp, "duty": self.duty,
                    "manual": self.manual, "fault": self.fault, "frequency": PWM_HZ,
                    "mock": settings.mock_hal}


def setup(services):
    global fan
    fan = Fan(services["gpio-core"])
    fan.worker.start()
    return fan.close


def health_message():
    return fan.status()["fault"]


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid")
    duty: int | None = Field(ge=25, le=100, strict=True)


@router.get("/status")
async def status():
    return fan.status()


@router.post("/control")
async def control(body: Control):
    with fan.lock:
        fan.manual = body.duty
    return fan.status()
