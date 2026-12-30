"""The sandbox stays unavailable when Playwright cannot be loaded, and says why."""
import builtins

import pytest

from forge.contracts.errors import SandboxUnavailable
from forge.sandbox import _worker


@pytest.mark.parametrize("error,expected", [
    (ModuleNotFoundError("No module named 'playwright'", name="playwright"), "is not installed"),
    (ImportError("DLL load failed while importing _greenlet: An Application Control policy has blocked this file."), "Application Control policy"),
    (ModuleNotFoundError("No module named 'greenlet'", name="greenlet"), "cannot be loaded"),
])
def test_reason_of_a_failed_import(monkeypatch, error, expected):
    real = builtins.__import__

    def fake(name, *a, **k):
        if name.startswith("playwright"):
            raise error
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", fake)
    worker = _worker.Worker.__new__(_worker.Worker)
    with pytest.raises(SandboxUnavailable, match=expected):
        worker.start()
