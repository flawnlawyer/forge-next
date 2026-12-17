"""Plugin registry (contract v1).

Kinds: "provider", "sandbox", "evaluator", "reward", "optimizer", "job", "monitor".
Built-in modules register their factories on import; third-party packages expose an
entry point in group ``forge.plugins`` whose target is a callable ``register(registry)``.
"""
from __future__ import annotations

import threading
from typing import Any, Callable, Dict, List, Tuple

from .errors import NotFound, PluginError

KINDS = ("provider", "sandbox", "evaluator", "reward", "optimizer", "job", "monitor")
ENTRY_POINT_GROUP = "forge.plugins"


class Registry:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._items: Dict[Tuple[str, str], Callable[..., Any]] = {}
        self._entry_points_loaded = False
        self._ep_lock = threading.RLock()     # serialises entry-point loading (CR-06)
        self._ep_loading = False
        self.errors: List[str] = []           # entry-point load failures, observable later (CR-07)

    def register(self, kind: str, name: str, factory: Callable[..., Any], *, replace: bool = False) -> None:
        if kind not in KINDS:
            raise PluginError("unknown plugin kind %r" % kind, details={"kinds": list(KINDS)})
        if not name or not isinstance(name, str):
            raise PluginError("plugin name must be a non-empty string")
        with self._lock:
            key = (kind, name)
            if key in self._items and not replace and self._items[key] is not factory:
                raise PluginError("%s %r already registered" % (kind, name))
            self._items[key] = factory

    def unregister(self, kind: str, name: str) -> None:
        with self._lock:
            self._items.pop((kind, name), None)

    def get(self, kind: str, name: str) -> Callable[..., Any]:
        self.load_entry_points()
        with self._lock:
            try:
                return self._items[(kind, name)]
            except KeyError:
                raise NotFound("no %s named %r" % (kind, name),
                               details={"available": self.names(kind),
                                        "plugin_errors": list(self.errors)}) from None

    def create(self, kind: str, name: str, *args: Any, **kwargs: Any) -> Any:
        return self.get(kind, name)(*args, **kwargs)

    def names(self, kind: str) -> List[str]:
        with self._lock:
            return sorted(n for (k, n) in self._items if k == kind)

    def load_entry_points(self) -> List[str]:
        """Load third-party plugins once. Failures are recorded in ``self.errors``, never fatal.

        Concurrent callers block until loading has finished, so ``get()`` never observes a
        half-loaded registry. Re-entrant calls from a plugin's own ``register`` return at once.
        """
        if self._entry_points_loaded:
            return list(self.errors)
        with self._ep_lock:
            if self._entry_points_loaded or self._ep_loading:
                return list(self.errors)
            self._ep_loading = True
            try:
                try:
                    from importlib.metadata import entry_points
                    eps = entry_points(group=ENTRY_POINT_GROUP)
                except Exception as exc:  # pragma: no cover - metadata backend failure
                    self.errors.append("entry point discovery failed: %r" % exc)
                    eps = []
                for ep in eps:
                    try:
                        ep.load()(self)
                    except Exception as exc:
                        self.errors.append("%s: %r" % (getattr(ep, "name", "?"), exc))
            finally:
                self._ep_loading = False
                self._entry_points_loaded = True
            return list(self.errors)


REGISTRY = Registry()
