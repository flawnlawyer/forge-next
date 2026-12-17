"""forge.evaluation core is stdlib-only; optional accelerators only change speed."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from forge.contracts.types import GenerativeTask, VisualExpectation
from forge.evaluation import DefaultEvaluator
from forge.evaluation import image as im

from eval_fakes import MemArtifacts, make_sandbox
from forge.contracts.types import Candidate


def test_import_does_not_pull_optional_deps():
    code = ("import sys; import forge.evaluation as e; e.load_suite('canvas-basic'); "
            "bad=[m for m in ('PIL','numpy','playwright','psutil') if m in sys.modules]; "
            "print(','.join(bad))")
    src = str(Path(__file__).resolve().parents[2] / "src")
    env = dict(os.environ, PYTHONPATH=src)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                       env=env)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == ""


@pytest.mark.parametrize("pil,np_", [(True, True), (False, True), (True, False), (False, False)])
def test_evaluator_same_result_with_and_without_accelerators(monkeypatch, pil, np_):
    if not pil:
        monkeypatch.setattr(im, "_pil", lambda: None)
    if not np_:
        monkeypatch.setattr(im, "_np", lambda: None)
    w = h = 24
    px = b"".join(bytes((0, 160, 0, 255)) if (x - 12) ** 2 + (y - 12) ** 2 < 64
                  else bytes((255, 255, 255, 255)) for y in range(h) for x in range(w))
    arts = MemArtifacts()
    ref = arts.put_bytes(im.encode_png(px, w, h, filters=[0, 1, 2, 3, 4]), "screenshot")
    t = GenerativeTask(id="t", prompt="p", checks=["1"],
                       visual=VisualExpectation(dominant_colors=["#00a000"], min_color_coverage=0.3))
    r = DefaultEvaluator(artifacts=arts).evaluate(
        t, Candidate(id="c", task_id="t", prompt="p", sandbox=make_sandbox(t, screenshot=ref)))
    cov = r.details["visual"]["color_coverage"]["#00a000"]
    assert cov == pytest.approx(sum(1 for y in range(h) for x in range(w)
                                    if (x - 12) ** 2 + (y - 12) ** 2 < 64) / (w * h), abs=1e-6)
    assert r.components["visual"] == pytest.approx(min(1.0, cov / 0.3) / 3 + 2 / 3, abs=1e-5)
