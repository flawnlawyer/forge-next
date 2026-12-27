"""Providers report the seed they send at the moment they send it, so a benchmark can check it against its plan.

The report comes from the provider and not from the code that calls it: a request can be changed on the way
(``GenerationRequest.options`` overrides ``seed``), and what the caller meant to send proves nothing.

The observer lives in a context variable. Benchmarks that share one provider in different threads therefore see
only their own calls, and no report has to survive an exception to be noted.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator, Optional

log = logging.getLogger(__name__)

SENDING = "sending"      # about to be sent; still this at the end means nobody knows whether it arrived
FAILED = "failed"        # the request was not sent completely
SENT = "sent"            # sent completely, but no answer came
RECEIVED = "received"    # the model server answered, or the provider runs in this process
ARRIVED = (SENT, RECEIVED)


class Delivery:
    """One request on its way to a model. ``seed`` is the value in the request itself, None if it has none."""

    __slots__ = ("seed", "state", "_observer")

    def __init__(self, seed: Any, state: str, observer: Optional[Callable[["Delivery"], None]]) -> None:
        self.seed, self._observer = seed, observer
        self.update(state)

    def update(self, state: str) -> None:
        self.state = state
        if self._observer is None:
            return
        try:
            self._observer(self)
        except Exception:        # a broken observer must not break generation; the seed then stays unverified
            log.warning("could not note a delivered seed", exc_info=True)


_observer: "ContextVar[Optional[Callable[[Delivery], None]]]" = ContextVar("forge_seed_observer", default=None)


def report_delivery(seed: Any, state: str = RECEIVED) -> Delivery:
    """Called by a provider for every request, once per attempt, with the seed that is in the request."""
    return Delivery(seed, state, _observer.get())


@contextmanager
def observe_deliveries(observer: Callable[[Delivery], None]) -> Iterator[None]:
    """Send the reports made in this thread to ``observer``, which is called again when a state changes."""
    token = _observer.set(observer)
    try:
        yield
    finally:
        _observer.reset(token)
