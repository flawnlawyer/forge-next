"""The portable kit's runner: a report must never say PASSED without the tests behind it, and must not name the user."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("forge_portable_runner", ROOT / "tools" / "portable" / "runner.py")
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)

OK = [{"name": "Draws a picture", "ok": True, "detail": "", "seconds": 1}]


def part(**kw):
    return dict({"name": "Sandbox", "passed": 5, "failed": [], "unstable": [], "skipped": [], "xfailed": 0, "seconds": 1, "complete": True}, **kw)


FAIL = {"test": "t::a", "message": "m", "text": "x"}


@pytest.mark.parametrize("basic,parts,planned,interrupted,expected", [
    (OK, [part()], 1, False, "PASSED"),
    (OK, [part(unstable=[FAIL])], 1, False, "UNSTABLE"),
    (OK, [part(failed=[FAIL])], 1, False, "FAILED"),
    ([dict(OK[0], ok=False)], [part()], 1, False, "FAILED"),
    (OK, [part()], 2, False, "INCOMPLETE"),                    # a part never ran
    (OK, [part(complete=False)], 1, False, "INCOMPLETE"),
    (OK, [part(passed=0)], 1, False, "INCOMPLETE"),            # everything was skipped
    (OK, [part()], 1, True, "INCOMPLETE"),
    ([], [part()], 1, False, "INCOMPLETE"),
    (OK, [part(complete=False, failed=[FAIL])], 1, False, "FAILED"),
])
def test_verdict(basic, parts, planned, interrupted, expected):
    assert runner.verdict(basic, parts, planned, interrupted) == expected


@pytest.mark.parametrize("again,unstable,failed", [
    (part(passed=1), 1, 0),                                    # the repeat passed
    (part(passed=0, failed=[FAIL]), 0, 1),
    (part(passed=0), 0, 1),                                    # the repeat ran nothing
    (part(passed=1, complete=False), 0, 1),
    (part(passed=0, skipped=[{"test": "t::a", "reason": "r"}]), 0, 1),
])
def test_only_a_real_repeat_makes_a_failure_unstable(monkeypatch, tmp_path, again, unstable, failed):
    runs = [part(failed=[dict(FAIL)]), again]
    monkeypatch.setattr(runner, "pytest_run", lambda *a: runs.pop(0))
    r = runner.run_part("Sandbox", [], 1, tmp_path, {})
    assert (len(r["unstable"]), len(r["failed"])) == (unstable, failed)


def test_junit_outcomes_are_kept_apart(tmp_path):
    f = tmp_path / "j.xml"
    f.write_text("<testsuites><testsuite hostname='SECRETPC'><testcase classname='m' name='a'/><testcase classname='m' name='b'><failure message='no'>t</failure>"
                 "</testcase><testcase classname='m' name='c'><error message='setup'>t</error></testcase><testcase classname='m' name='d'>"
                 "<skipped type='pytest.skip' message='why'/></testcase><testcase classname='m' name='e'><skipped type='pytest.xfail' message='gap'/>"
                 "</testcase></testsuite></testsuites>", encoding="utf-8")
    r = runner.read_junit(f)
    assert (r["passed"], [x["test"] for x in r["failed"]], len(r["skipped"]), r["xfailed"]) == (1, ["m::b", "m::c"], 1, 1)
    assert "SECRETPC" not in json.dumps(r)


def _report(text):
    return {"id": "r1", "started_utc": "2026-01-01 00:00 UTC", "seconds": 60, "verdict": "FAILED", "kit": {"forge": "0", "commit": "abcdef012"},
            "machine": {"cpu": "CPU", "cores": 1, "threads": 2, "memory_gb": 4, "windows": "11", "power": "on battery", "administrator": False},
            "basic": [dict(OK[0], detail=text, png="alicepng")], "parts": [part(failed=[{"test": "t", "message": text, "text": text}])]}


def test_report_removes_names_and_escapes_html(monkeypatch, tmp_path):
    for k, v in {"USERNAME": "alice", "USERPROFILE": r"C:\Users\alice", "COMPUTERNAME": "ALICEPC", "USERDOMAIN": "ALICEPC"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(runner.socket, "gethostname", lambda: "AlicePC")
    text = r"C:\Users\alice\x 'C:\\Users\\alice\\y' C:/Users/Alice/z alicepc\alice malice <script>1</script>"
    where = runner.save(_report(text), tmp_path / "results", runner.scrubber())
    data = json.loads(where.with_name("report.json").read_text(encoding="utf-8"))
    assert data["basic"][0]["detail"].lower().count("alice") == 1 and "malice" in data["basic"][0]["detail"]
    assert data["basic"][0]["png"] == "alicepng"               # the picture is not text
    page = where.read_text(encoding="utf-8")
    assert "<script>" not in page and "&lt;script&gt;" in page
    assert "r1/report.html" in (tmp_path / "results" / "index.html").read_text(encoding="utf-8")


def test_read_only_stick_falls_back_to_the_profile(monkeypatch, tmp_path):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    (tmp_path / "stick").write_text("a file, so no folder can be made here")
    where = runner.save(_report("x"), tmp_path / "stick" / "results", lambda s: s)
    assert (tmp_path / "home") in where.parents and where.is_file()


def test_secrets_of_the_environment_do_not_reach_the_tests(monkeypatch, tmp_path):
    monkeypatch.setenv("MY_API_TOKEN", "s3cret")
    monkeypatch.setenv("PYTHONPATH", "elsewhere")
    env = runner.child_env(tmp_path)
    assert "s3cret" not in str(env) and "PYTHONPATH" not in env


def test_every_test_folder_belongs_to_exactly_one_part():
    listed = [p for _, paths, _ in runner.PARTS for p in paths]
    folders = {"tests/" + d.name for d in (ROOT / "tests").iterdir() if d.is_dir() and any(d.glob("test_*.py"))}
    assert len(listed) == len(set(listed)) and set(listed) == folders
