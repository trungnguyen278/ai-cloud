# SPDX-License-Identifier: MIT
"""How the worker and the agent are told to stop: by a signal, handled in their loop."""

import asyncio
import signal
import threading

import pytest

from ai_cloud.entry.stopping import STOP_SIGNALS, when_told_to_stop

pytestmark = pytest.mark.anyio


async def test_each_signal_to_stop_is_told_in_the_loop_and_no_more_after() -> None:
    assert {signal.SIGINT, signal.SIGTERM} <= set(STOP_SIGNALS)
    before = {each: signal.getsignal(each) for each in STOP_SIGNALS}
    told: asyncio.Queue[tuple[signal.Signals, asyncio.Task[object] | None]] = asyncio.Queue()
    with when_told_to_stop(lambda signum: told.put_nowait((signum, asyncio.current_task()))):
        for each in STOP_SIGNALS:
            signal.raise_signal(each)
            # Not from the signal's own handler, which interrupts whatever runs.
            assert told.empty()
            assert await asyncio.wait_for(told.get(), 5) == (each, None)
    assert {each: signal.getsignal(each) for each in STOP_SIGNALS} == before


def _from_outside(signum: signal.Signals) -> None:
    """Send ``signum`` as another process does: Windows would have ``os.kill`` end this one."""
    if hasattr(signal, "pthread_kill"):
        main = threading.main_thread().ident
        assert main is not None
        signal.pthread_kill(main, signum)
    else:
        signal.raise_signal(signum)


async def test_a_signal_wakes_a_loop_that_waits() -> None:
    """A process that has nothing to do hears it at once."""
    told = asyncio.Event()
    with when_told_to_stop(lambda _signum: told.set()):
        sending = threading.Timer(0.2, _from_outside, [signal.SIGTERM])
        sending.start()
        async with asyncio.timeout(5):
            await told.wait()
        sending.join()


async def test_a_block_that_fails_gives_the_signals_back() -> None:
    before = {each: signal.getsignal(each) for each in STOP_SIGNALS}
    with pytest.raises(RuntimeError), when_told_to_stop(lambda _signum: None):
        raise RuntimeError
    assert {each: signal.getsignal(each) for each in STOP_SIGNALS} == before
