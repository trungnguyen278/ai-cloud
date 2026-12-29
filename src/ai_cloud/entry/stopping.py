# SPDX-License-Identifier: MIT
"""How a process role that serves no HTTP of its own is told to stop: uvicorn has its own way,
for the api."""

import asyncio
import signal
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FrameType

# What tells a process to stop. Windows sends no SIGTERM, but Ctrl+Break.
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM) + (
    (signal.SIGBREAK,) if hasattr(signal, "SIGBREAK") else ()
)


@contextmanager
def when_told_to_stop(told: Callable[[signal.Signals], None]) -> Iterator[None]:
    """Call ``told``, in the running loop, with each of ``STOP_SIGNALS`` that comes during the
    block. What handled them before handles them again after it."""
    loop = asyncio.get_running_loop()

    def handler(signum: int, _frame: FrameType | None) -> None:
        loop.call_soon_threadsafe(told, signal.Signals(signum))

    before = {each: signal.signal(each, handler) for each in STOP_SIGNALS}
    try:
        yield
    finally:
        for each, handled in before.items():
            signal.signal(each, handled)
