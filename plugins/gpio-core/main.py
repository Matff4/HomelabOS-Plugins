"""Give each consumer its own lifetime and ownership of GPIO devices."""

from contextlib import ExitStack, contextmanager

from fastapi import APIRouter

from core.hal import get_hal
from core.settings import settings

router = APIRouter()
hal = get_hal(mock=settings.mock_hal)


class GPIO:
    def __init__(self, owner, stack):
        self._owner = owner
        self._stack = stack

    def _open(self, method, pin, *args):
        device = method(pin, self._owner, *args)
        self._stack.callback(hal.release_pin, pin, self._owner)
        return device

    def pwm(self, pin, frequency, duty_percent=100):
        return self._open(hal.setup_pwm, pin, frequency, duty_percent)

    def falling_edge(self, pin, callback, *, debounce_us=0, carrier=False):
        return self._open(hal.setup_interrupt, pin, callback, debounce_us, carrier)

    def output(self, pin):
        return self._open(hal.setup_output, pin)


@contextmanager
def service_for(plugin_id):
    with ExitStack() as stack:
        yield GPIO(plugin_id, stack)


@router.get("/pins")
async def pins():
    return {"mock": settings.mock_hal, "pins": hal.allocations()}
