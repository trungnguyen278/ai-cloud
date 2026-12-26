# SPDX-License-Identifier: MIT
"""An outage of a store, as its clients log it: once for each cause while it lasts, and once
as it ends (docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)."""

import logging

import pytest

from ai_cloud.shared.outages import OutageLog

FAILING = "the store cannot serve"
SERVING = "the store serves again"


def test_an_outage_is_told_once_for_each_cause_while_it_lasts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Causes that take turns, as two timeouts do, are told once each, with the error that
    first met each; the outage's end once, and a store that serves on, never."""
    logger = logging.getLogger("tests.outages")
    caplog.set_level(logging.INFO, logger=logger.name)
    outage = OutageLog(logger, FAILING, SERVING)
    first = TimeoutError()
    outage.served()
    for error, cause in [
        (first, "timeout"),
        (ConnectionRefusedError(), "refused"),
        (TimeoutError(), "timeout"),
        (ConnectionRefusedError(), "refused"),
    ]:
        outage.failed(error, cause)
    outage.served()
    outage.served()
    outage.failed(TimeoutError(), "timeout")
    records = [record for record in caplog.records if record.name == logger.name]
    told = [
        (record.levelno, record.getMessage(), getattr(record, "cause", None)) for record in records
    ]
    assert told == [
        (logging.WARNING, FAILING, "timeout"),
        (logging.WARNING, FAILING, "refused"),
        (logging.INFO, SERVING, None),
        (logging.WARNING, FAILING, "timeout"),
    ]
    assert records[0].exc_info is not None
    assert records[0].exc_info[1] is first
