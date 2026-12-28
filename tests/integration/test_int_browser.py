"""Real Playwright sandbox + scripted provider: a red-square task end to end."""
from __future__ import annotations

from pathlib import Path

import pytest

from qa_int_support import RED_SQUARE_JS, make_config, open_forge_or_skip, require

pytestmark = [pytest.mark.browser, pytest.mark.slow]

pytest.importorskip("forge.api")
pytest.importorskip("forge.sandbox")
pytest.importorskip("playwright.sync_api")

from forge.contracts import types as T  # noqa: E402
from forge.sandbox import _isolation  # noqa: E402

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _task():
    return T.GenerativeTask(
        id="qa-red-square", prompt="draw a red square on the canvas",
        checks=["window.__forge.colorFraction('#ff0000') > 0.1"],
        visual=T.VisualExpectation(non_blank=True, dominant_colors=["#ff0000"], min_color_coverage=0.1),
        width=256, height=256, timeout_s=10.0)


@pytest.fixture(scope="module")
def browser_forge(tmp_path_factory):
    # Only the platform decides: where the sandbox is supported, one that does not start must fail these tests.
    if not _isolation.platform_supported():
        pytest.skip("the sandbox has no network isolation on this platform and refuses to run")
    models = require("forge.models", "ScriptedProvider")
    tmp = tmp_path_factory.mktemp("browser")
    cfg = make_config(tmp, sandbox="playwright")
    # One provider for the whole module so only one Chromium is ever alive (machine safety).
    def respond(req):
        if "QA-BROKEN" in req.prompt:
            return "```js\nthis is not javascript(\n```"
        return "```js\n%s\n```" % RED_SQUARE_JS
    f = open_forge_or_skip(cfg, provider=models.ScriptedProvider(responses=respond))
    try:
        yield f
    finally:
        f.close()


def test_red_square_screenshot_and_scores(browser_forge):
    run = browser_forge.run_task(_task())
    best = run.best
    assert best is not None and best.sandbox is not None
    assert best.sandbox.ok, (best.sandbox.error, best.sandbox.page_errors)
    assert not best.sandbox.timed_out
    shot = best.sandbox.screenshot
    assert shot is not None, "no screenshot artifact"
    p = Path(shot.path)
    assert p.is_file() and p.read_bytes()[:8] == PNG_MAGIC
    assert shot.kind == "screenshot" and shot.size == p.stat().st_size
    assert all(c.passed for c in best.sandbox.checks), best.sandbox.checks
    assert best.evaluation is not None and best.evaluation.score > 0.0
    assert best.evaluation.components.get("visual", 0) > 0.0, best.evaluation.components
    assert best.evaluation.components.get("executed", 0) > 0.0


def test_screenshot_is_really_rendered_not_fake(browser_forge):
    """FakeSandbox must never be silently substituted: the centre pixel must be red."""
    image = require("forge.evaluation.image", "decode_png")
    run = browser_forge.run_task(_task())
    img = image.decode_png(Path(run.best.sandbox.screenshot.path).read_bytes())
    x, y = img.width // 2, img.height // 2
    i = (y * img.width + x) * 4
    r, g, b = img.rgba[i], img.rgba[i + 1], img.rgba[i + 2]
    assert r > 200 and g < 60 and b < 60, (r, g, b)
    corner = img.rgba[0:3]
    assert all(v > 200 for v in corner), corner


def test_broken_code_scores_zero_not_crash(browser_forge):
    task = _task()
    task.id, task.prompt = "qa-broken", "QA-BROKEN draw a red square"
    run = browser_forge.run_task(task)
    best = run.best or run.candidates[0]
    assert not best.sandbox or not best.sandbox.ok or best.reward == 0.0
    assert best.evaluation is None or best.evaluation.components.get("checks", 0.0) == 0.0
    # the sandbox host survives: the next good task still works
    assert browser_forge.run_task(_task()).best.sandbox.ok
