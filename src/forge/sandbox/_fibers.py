"""The part of ``greenlet`` that Playwright's synchronous API uses, in plain Python.

``greenlet`` is a compiled module without a signature. Windows computers with Smart App Control or a similar policy may refuse
it, and Playwright cannot be imported without it. This replacement needs no program file. Every fiber is a thread, and exactly one of
them runs at any time: the others wait until control is handed to them. FORGE uses it only if the real module cannot be loaded.

Not a general replacement: no ``throw``, no garbage collection of unfinished fibers (their threads are daemons), no tracing.
"""
from __future__ import annotations

import asyncio
import sys
import threading
from typing import Any, Callable, Optional

_local = threading.local()


class GreenletExit(BaseException):
    """Only for programs that name it; never raised here."""


class error(Exception):
    pass


class greenlet:
    def __init__(self, run: Optional[Callable[..., Any]] = None, parent: Optional["greenlet"] = None) -> None:
        if run is not None:
            self.run = run
        self.parent: Optional[greenlet] = parent if parent is not None else getcurrent()
        self._root: greenlet = self.parent._root
        self._start()

    def _start(self) -> None:
        self._wake = threading.Semaphore(0)
        self._started = self.dead = False
        self._value: Any = None
        self._error: Optional[BaseException] = None
        self._loop: Any = None

    def __bool__(self) -> bool:
        return self._started and not self.dead

    def switch(self, *args: Any, **kwargs: Any) -> Any:
        """Give control to this fiber; return when somebody gives control back to the caller."""
        me = getcurrent()
        if me._root is not self._root:
            raise error("cannot switch to a different thread")
        target: greenlet = self
        while target.dead and target.parent is not None:        # like greenlet: a finished fiber passes control to its parent
            target = target.parent
        value = kwargs if kwargs and not args else args[0] if len(args) == 1 else args
        if target is me:
            return value
        if target._started:
            _hand_over(target, value)
        else:
            target._started, target._loop = True, asyncio._get_running_loop()
            threading.Thread(target=target._main, args=(args, kwargs), name="forge-fiber", daemon=True).start()
        return me._wait()

    def _wait(self) -> Any:
        self._wake.acquire()
        # All fibers of a thread share its event loop in greenlet. asyncio keeps the loop per thread, so it travels along.
        asyncio._set_running_loop(self._loop)
        value, exc, self._value, self._error = self._value, self._error, None, None
        if exc is not None:
            raise exc
        return value

    def _main(self, args: Any, kwargs: Any) -> None:
        _local.current = self
        asyncio._set_running_loop(self._loop)
        value, exc = None, None
        try:
            value = self.run(*args, **kwargs)
        except BaseException as caught:                         # belongs to the parent, as in greenlet
            exc = caught
        self.dead = True
        target = self.parent
        while target is not None and target.dead:
            target = target.parent
        if target is not None:
            _hand_over(target, value, exc)


def _hand_over(target: greenlet, value: Any, exc: Optional[BaseException] = None) -> None:
    target._value, target._error, target._loop = value, exc, asyncio._get_running_loop()
    target._wake.release()


def getcurrent() -> greenlet:
    """The running fiber. A thread that is not a fiber is the root of its own family."""
    current = getattr(_local, "current", None)
    if current is None:
        current = greenlet.__new__(greenlet)
        current._start()
        current.parent, current._root, current._started = None, current, True
        _local.current = current
    return current


def settrace(callback: Any) -> None:
    """Playwright asks for it only in its own debug mode."""


greenlet.getcurrent = staticmethod(getcurrent)                 # type: ignore[attr-defined]  # both spellings exist in greenlet
greenlet.settrace = staticmethod(settrace)                     # type: ignore[attr-defined]


def install_if_needed() -> bool:
    """Make ``import greenlet`` work if the real module cannot be loaded. True if this replacement is in use."""
    try:
        import greenlet as real
        return getattr(real, "__name__", "") == __name__
    except ImportError:
        for name in [n for n in sys.modules if n == "greenlet" or n.startswith("greenlet.")]:
            del sys.modules[name]                               # what a refused import left behind
        sys.modules["greenlet"] = sys.modules[__name__]
        return True
