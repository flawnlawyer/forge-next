"""forge.sandbox — run untrusted generated JavaScript in a locked-down headless browser (A4 GenExec).

Importing this package never imports Playwright; a missing browser surfaces as
``SandboxUnavailable`` when a ``PlaywrightSandbox`` is used.
"""
from forge.contracts.registry import REGISTRY

from ._fake import FakeSandbox, fake_png
from ._harness import CSP, build_harness, is_page_check
from ._playwright import PlaywrightSandbox, find_browser, probe_available
from ._timeout import check_timeout, resolve_timeout

__all__ = ["PlaywrightSandbox", "FakeSandbox", "build_harness", "is_page_check", "fake_png", "find_browser", "probe_available", "CSP",
           "check_timeout", "resolve_timeout"]


def _playwright_factory(config, *, artifacts, limiter=None):
    return PlaywrightSandbox(config.sandbox, artifacts=artifacts, limiter=limiter)


def _fake_factory(config, *, artifacts, limiter=None):
    return FakeSandbox(artifacts=artifacts)


REGISTRY.register("sandbox", "playwright", _playwright_factory, replace=True)
REGISTRY.register("sandbox", "fake", _fake_factory, replace=True)
