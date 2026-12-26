# SPDX-License-Identifier: MIT
"""How a client of a store logs an outage of it: one warning for each cause while it lasts, and
one line as it ends, not one for each request that meets it, which would fill the logs while a
fleet waits (docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)."""

import logging


class OutageLog:
    """An outage of a store, as one of its clients meets it, written to ``logger``: ``failed``
    warns with ``failing``, the error and its cause the first time that it meets each cause
    while the outage lasts, and ``served``, as the store serves again, says ``serving`` once.

    Every cause is warned of once, however they take turns: under load, a pool whose host
    answers nothing meets both its connections' timeouts and its own, by turns, and kept only
    the last cause, so that it warned at each turn (the review of #87, finding 1). A cause names
    no value: it is a type or a code, of which there are few."""

    def __init__(self, logger: logging.Logger, failing: str, serving: str) -> None:
        self._logger = logger
        self._failing = failing
        self._serving = serving
        # The causes warned of since the store last served.
        self._causes: set[str] = set()

    def failed(self, error: BaseException, cause: str) -> None:
        """The store failed with ``error``, for ``cause``: warned of unless it was already,
        since the store last served."""
        if cause in self._causes:
            return
        self._causes.add(cause)
        self._logger.warning(self._failing, exc_info=error, extra={"cause": cause})

    def served(self) -> None:
        """The store served: said once if it failed before."""
        if self._causes:
            self._causes.clear()
            self._logger.info(self._serving)
