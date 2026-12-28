import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from forge.contracts.errors import NotFound, ValidationError
from forge.contracts.types import GenerativeTask
from forge.evaluation import BenchmarkSuite, list_suites, load_suite
from forge.evaluation.tasks import parse_suite, suite_sha256

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def minimal():
    return {"format": 1, "name": "mini", "version": "0.1.0", "description": "d",
            "tasks": [{"id": "a", "prompt": "draw", "checks": ["1"],
                       "visual": {"dominant_colors": ["#FF0000"]}},
                      {"id": "b", "prompt": "draw", "width": 64, "height": 32}],
            "references": {"a": "/* js */"}}


def test_builtin_suites_listed_and_load():
    names = list_suites()
    assert {"smoke", "canvas-basic"} <= set(names)
    smoke = load_suite("smoke")
    basic = load_suite("canvas-basic")
    assert isinstance(smoke, BenchmarkSuite)
    assert len(smoke.tasks) == 5
    assert len(basic.tasks) >= 20
    for s in (smoke, basic):
        assert set(s.references) == set(s.task_ids)
        assert s.source.startswith("builtin:")
        assert len(s.sha256) == 64
        for t in s.tasks:
            assert isinstance(t, GenerativeTask)
            assert t.checks and t.visual is not None
            assert any(tag.startswith("difficulty:") for tag in t.tags)
            assert "forge-canvas" in t.prompt


def test_canvas_basic_has_graded_difficulty_and_categories():
    basic = load_suite("canvas-basic")
    levels = {tag for t in basic.tasks for tag in t.tags}
    assert {"difficulty:1", "difficulty:2", "difficulty:3", "difficulty:4"} <= levels
    assert len({t.category for t in basic.tasks}) >= 8


def test_suite_versions_and_hashes_pinned():
    pinned = json.loads((HERE / "suite_hashes.json").read_text(encoding="utf-8"))
    for name in list_suites():
        s = load_suite(name)
        assert name in pinned, "add %s to suite_hashes.json" % name
        assert s.version in pinned[name], (
            "suite %s content changed: bump its version and add a new hash entry" % name)
        assert pinned[name][s.version] == s.sha256, (
            "suite %s v%s content differs from the pinned hash: bump the version" % (name, s.version))


def test_suite_json_is_up_to_date_with_generator():
    r = subprocess.run([sys.executable, str(ROOT / "benchmarks" / "build_suites.py"), "--check"],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


def test_hash_ignores_formatting():
    d = minimal()
    assert suite_sha256(d) == suite_sha256(json.loads(json.dumps(d, indent=4)))
    d2 = copy.deepcopy(d)
    d2["tasks"][0]["prompt"] = "draw!"
    assert suite_sha256(d) != suite_sha256(d2)


def test_parse_minimal_applies_defaults():
    s = parse_suite(minimal())
    a, b = s.tasks
    assert (a.width, a.height, a.timeout_s) == (512, 512, 10.0)
    assert (b.width, b.height) == (64, 32)
    assert a.visual.dominant_colors == ["#ff0000"]
    assert b.visual is None
    d = minimal()
    d["defaults"] = {"width": 128, "height": 100, "timeout_s": 5}
    s2 = parse_suite(d)
    assert (s2.tasks[0].width, s2.tasks[0].height, s2.tasks[0].timeout_s) == (128, 100, 5.0)
    assert s2.task("b").width == 64
    with pytest.raises(NotFound):
        s2.task("zzz")


@pytest.mark.parametrize("mutate,needle", [
    (lambda d: d["tasks"].append(dict(d["tasks"][0])), "duplicate task id"),
    (lambda d: d["tasks"][0].update(checks=[1]), "check[0]"),
    (lambda d: d["tasks"][0].update(checks="x"), "checks must be a list"),
    (lambda d: d["tasks"][0].update(checks=["", "x"]), "check[0]"),
    (lambda d: d["tasks"][0].update(checks=["x", "x"]), "duplicate checks"),
    (lambda d: d["tasks"][0].update(checks=[" page:window.ok"]), "forge"),
    (lambda d: d["tasks"][0].update(width=10), "width"),
    (lambda d: d["tasks"][0].update(height=100000), "height"),
    (lambda d: d["tasks"][0].update(width=True), "width"),
    (lambda d: d["tasks"][0].update(timeout_s=0), "timeout_s"),
    (lambda d: d["tasks"][0].update(weight=-1), "weight"),
    (lambda d: d["tasks"][0].update(prompt=""), "prompt"),
    (lambda d: d["tasks"][0].update(id="Bad Id"), "id must match"),
    (lambda d: d["tasks"][0].update(foo=1), "unknown keys"),
    (lambda d: d["tasks"][0].update(reward_weights={"checks": -1}), "reward_weights"),
    (lambda d: d["tasks"][0].update(visual={"dominant_colors": ["red"]}), "dominant_colors"),
    (lambda d: d["tasks"][0].update(visual={"min_color_coverage": 2}), "min_color_coverage"),
    (lambda d: d["tasks"][0].update(visual={"bogus": 1}), "visual has unknown keys"),
    (lambda d: d["tasks"][0].update(visual={"reference_artifact": "../x"}), "reference_artifact"),
    (lambda d: d.update(version="1.0"), "semver"),
    (lambda d: d.update(name=""), "name must match"),
    (lambda d: d.update(format=2), "format"),
    (lambda d: d.update(tasks=[]), "non-empty list"),
    (lambda d: d.update(extra=1), "unknown top-level"),
    (lambda d: d["references"].update(zzz="x"), "unknown task"),
    (lambda d: d["references"].update(a=""), "non-empty JavaScript"),
    (lambda d: d.update(defaults={"colour": 1}), "defaults"),
])
def test_validation_errors(mutate, needle):
    d = minimal()
    mutate(d)
    with pytest.raises(ValidationError) as ei:
        parse_suite(d)
    assert needle in str(ei.value.details["errors"]), ei.value.details


def test_all_errors_reported_together():
    d = minimal()
    d["version"] = "x"
    d["tasks"][0]["width"] = 1
    d["tasks"][1]["prompt"] = ""
    with pytest.raises(ValidationError) as ei:
        parse_suite(d)
    assert len(ei.value.details["errors"]) == 3


def test_load_from_path_and_errors(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps(minimal()), encoding="utf-8")
    s = load_suite(str(p))
    assert s.name == "mini" and s.source == str(p)
    bad = tmp_path / "bad.json"
    bad.write_text("{nope", encoding="utf-8")
    with pytest.raises(ValidationError, match="not valid JSON"):
        load_suite(str(bad))
    with pytest.raises(NotFound):
        load_suite("no-such-suite")
    with pytest.raises(ValidationError):
        load_suite("")
    with pytest.raises(ValidationError):
        parse_suite([])
