"""The plain Python replacement for ``greenlet``: same hand-over of control as the real module, and enough for the sandbox."""
import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from forge.sandbox import _fibers

SRC = Path(__file__).resolve().parents[2] / "src"
REFUSED = "raise ImportError('DLL load failed while importing _greenlet: An Application Control policy has blocked this file.')"


def implementations():
    out = [_fibers]
    try:
        import greenlet
        if greenlet is not _fibers:
            out.append(greenlet)
    except ImportError:
        pass
    return out


@pytest.fixture(params=implementations(), ids=lambda m: m.__name__)
def g(request):
    return request.param


def test_control_and_values_go_back_and_forth(g):
    main, seen = g.getcurrent(), []

    def run(first):
        seen.append(first)
        seen.append(main.switch("one"))
        return "last"
    fiber = g.greenlet(run)
    assert not fiber and fiber.switch("start") == "one" and fiber
    assert fiber.switch("again") == "last" and fiber.dead and not fiber
    assert seen == ["start", "again"] and g.greenlet.getcurrent() is main


def test_an_exception_reaches_the_parent(g):
    def run():
        raise ValueError("inside")
    with pytest.raises(ValueError, match="inside"):
        g.greenlet(run).switch()


def test_a_fiber_started_in_a_fiber_returns_to_it(g):
    order = []

    def inner():
        order.append("inner")

    def outer():
        order.append("before")
        g.greenlet(inner).switch()
        order.append("after")
    g.greenlet(outer).switch()
    assert order == ["before", "inner", "after"]


def test_the_event_loop_belongs_to_all_fibers(g):
    """Playwright runs the loop in one fiber and creates tasks for it from another."""
    main, loop, out = g.getcurrent(), asyncio.new_event_loop(), []

    async def forever():
        while not out:
            await asyncio.sleep(0)
            main.switch()
        return "done"
    fiber = g.greenlet(lambda: loop.run_until_complete(forever()))
    try:
        fiber.switch()
        assert asyncio.get_running_loop() is loop
        out.append(1)
        while not fiber.dead:
            fiber.switch()
        assert asyncio._get_running_loop() is None              # else the loop could not be closed and used again
        assert loop.run_until_complete(asyncio.sleep(0, "free")) == "free"
    finally:
        loop.close()


def _blocked(tmp_path, code, timeout):
    (tmp_path / "greenlet").mkdir()
    (tmp_path / "greenlet" / "__init__.py").write_text(REFUSED, encoding="utf-8")
    head = "import sys; sys.path[:0] = [%r, %r]\n" % (str(tmp_path), str(SRC))
    return subprocess.run([sys.executable, "-c", head + code], capture_output=True, text=True, timeout=timeout, env=dict(os.environ))


def test_it_is_used_only_if_the_real_module_is_refused(tmp_path):
    r = _blocked(tmp_path, "from forge.sandbox import _fibers; print(_fibers.install_if_needed()); import greenlet; print(greenlet is _fibers)", 60)
    assert r.stdout.split() == ["True", "True"], r.stderr


@pytest.mark.browser
def test_the_worker_starts_and_verifies_its_browser_without_greenlet(tmp_path):
    from forge.sandbox import _isolation, _playwright
    if not _isolation.platform_supported() or not _playwright.probe_available()[0]:
        pytest.skip("no sandbox on this computer")
    # The worker is a new process; PYTHONPATH does not reach an embedded Python, so the blocked module is put in front by the code.
    code = """
import json
sys.argv = ["worker"]
from forge.sandbox import _fibers, _isolation, _session, _worker
if __name__ == "__main__" and _isolation.NEEDS_SESSION and not _session.entered():
    import pathlib
    me = pathlib.Path(%r); me.write_text(pathlib.Path(%r).read_text())
    sys.exit(_session.run_in_new_session([sys.executable, str(me)]))
""" % (str(tmp_path / "w.py"), str(tmp_path / "body.py"))
    body = "import sys; sys.path[:0] = [%r, %r]\n" % (str(tmp_path), str(SRC)) + """
from forge.sandbox import _fibers, _worker
w = _worker.Worker(None)
try:
    w.start()
    print(sys.modules["greenlet"] is _fibers, w.network["isolation"], w.network["probe"], w.chromium_sandbox, flush=True)
finally:
    w.stop()
"""
    (tmp_path / "body.py").write_text(body, encoding="utf-8")
    r = _blocked(tmp_path, code if _isolation.NEEDS_SESSION else body, 120)
    assert r.stdout.split() == ["True", "enforced", "blocked", "True"], r.stdout + r.stderr
