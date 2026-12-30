"""The portable kit's runner: a report must never say PASSED without the tests behind it, and must not name the user."""
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("forge_portable_runner", ROOT / "tools" / "portable" / "runner.py")
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)

OK = [{"name": "Draws a picture", "ok": True, "detail": "", "seconds": 1}]


@pytest.fixture(autouse=True)
def _own_folder(monkeypatch, tmp_path_factory):
    monkeypatch.setattr(runner, "KIT", tmp_path_factory.mktemp("kit"))      # the runner writes its temporary files there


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
            "machine": {"code": "PC-000000", "details": {"maker": "Acme", "model": "One", "type": 2, "vbs": 2, "disks": ["d"]}, "cpu": "CPU", "cores": 1, "threads": 2, "memory_gb": 4, "memory_free_gb_at_start": 2, "windows": "11", "power": "on battery", "administrator": False},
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
    assert "r1/report.html" in (tmp_path / "results" / "all-computers.html").read_text(encoding="utf-8")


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


def test_all_computers_are_listed_and_a_broken_report_does_not_stop_the_others(tmp_path):
    for i, code in enumerate(("PC-A", "PC-A", "PC-B")):
        rep = _report("x")
        rep["id"], rep["machine"]["code"] = "r%d" % i, code
        if code == "PC-B":
            rep["machine"]["details"] = {"error": "Windows did not answer: TimeoutExpired"}
        runner.save(rep, tmp_path, lambda s: s)
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "report.json").write_text("{")
    runner.write_index(tmp_path)
    page = (tmp_path / "all-computers.html").read_text(encoding="utf-8")
    assert "Reports: 3. Computers: 2." in page and "bad could not be read" in page
    with (tmp_path / "all-computers.csv").open(encoding="utf-8-sig", newline="") as f:
        rows = list(runner.csv.DictReader(f))
    assert [x["code"] for x in rows] == ["PC-B", "PC-A", "PC-A"] and rows[0]["computer"] == "CPU" and rows[1]["computer"] == "Acme One"


def test_missing_system_details_are_shown_as_unknown():
    m = dict(_report("x")["machine"], details={"error": "Windows did not answer: OSError"})
    rows = dict(runner.system_rows(m))
    assert rows["Graphics"] == rows["Antivirus"] == "unknown" and "did not answer" in rows["Not complete"]


def test_machine_code_is_stable_and_does_not_show_the_number():
    guid = "01234567-89ab-cdef-0123-456789abcdef"
    code = runner.machine_code(guid)
    assert code == runner.machine_code(guid) != runner.machine_code(guid + "0") and len(code) == 9 and code[3:].lower() not in guid


def test_the_query_asks_for_no_serial_number_or_address():
    q = runner.SYSTEM_QUERY.lower()
    assert not any(w in q for w in ("serial", "macaddress", "ipaddress", "username", "win32_networkadapter", "uuid"))


def test_combine_collects_separate_copies_and_never_replaces_a_report(tmp_path, capsys):
    for stick, name, text in (("one", "a", "x"), ("two", "b", "x"), ("three", "a", "different")):
        rep = _report(text)
        rep["id"] = name
        runner.save(rep, tmp_path / "collected" / stick / "results", lambda s: s)
    target = tmp_path / "all"
    assert runner.combine([tmp_path / "collected"], target) == 2 and "same name" in capsys.readouterr().out
    kept = (target / "a" / "report.json").read_bytes()
    assert runner.combine([tmp_path / "collected"], target) == 0 and (target / "a" / "report.json").read_bytes() == kept
    assert "Reports: 2." in (target / "all-computers.html").read_text(encoding="utf-8")


def test_combine_refuses_a_folder_without_reports(tmp_path, capsys):
    assert runner.main(["--combine", str(tmp_path / "typo"), "--out", str(tmp_path / "all")]) == 2
    assert "No reports found" in capsys.readouterr().out and not (tmp_path / "all").exists()


def test_refused_files_are_blocked_and_never_hide_a_failure():
    assert runner.verdict([], [part()], 5, False, True) == "BLOCKED"
    assert runner.verdict([], [part(failed=[FAIL])], 5, False, True) == "FAILED"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_only_refusals_of_windows_count_as_refused(monkeypatch, tmp_path):
    (runner.KIT / "site" / "pkg").mkdir(parents=True)
    broken = runner.KIT / "site" / "pkg" / "broken.pyd"
    broken.write_bytes(b"not a library")                       # does not load either, but nobody refused it
    assert runner.refused_files(tmp_path, dict(os.environ)) == []
    answer = [[str(broken), 4551, "An Application Control policy has blocked this file"]]
    monkeypatch.setattr(runner.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=json.dumps(answer)))
    assert [f["file"] for f in runner.refused_files(tmp_path, {})] == ["site/pkg/broken.pyd"]


def test_report_names_refused_files_and_the_processor_limit():
    r = dict(_report("x"), verdict="BLOCKED", basic=[], refused=[{"file": "site/a<b.pyd", "reason": "policy"}],
             cpu_cap=[{"cap_cores": 0.25, "cpu_s": 3.0, "wall_s": 3.1, "used_cores": 0.968}, {"cap_cores": None, "error": "OSError: x"}])
    page = runner.render(r)
    assert "site/a&lt;b.pyd" in page and "0.968" in page and "OSError: x" in page and "Not run." in page


def test_a_browser_that_may_not_run_is_replaced_for_the_pdf(monkeypatch, tmp_path):
    own = runner.KIT / "browsers" / "c" / "w" / "chrome-headless-shell.exe"
    edge = tmp_path / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    for f in (own, edge):
        f.parent.mkdir(parents=True)
        f.write_bytes(b"")
    monkeypatch.setenv("PROGRAMFILES(X86)", str(tmp_path))
    monkeypatch.delenv("PROGRAMFILES", raising=False)

    def run(cmd, **kw):
        if cmd[0] == str(own):
            raise OSError("blocked")
        Path(next(c for c in cmd if c.startswith("--print-to-pdf=")).split("=", 1)[1]).write_bytes(b"%PDF-1")
    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.write_pdf(tmp_path / "a.html", tmp_path / "a.pdf") and (tmp_path / "a.pdf").read_bytes() == b"%PDF-1"


def test_results_of_a_stopped_part_are_read_from_its_log(tmp_path):
    log = tmp_path / "x.log"
    log.write_text("collected 9 items\n"
                   "tests/a/test_b.py::test_ok PASSED                    [ 11%]\n"
                   "tests/a/test_b.py::test_param[a b-1] PASSED [ 22%]\n"
                   "tests/a/test_b.py::test_bad FAILED                   [ 33%]\n"
                   "tests/a/test_b.py::test_setup ERROR                  [ 44%]\n"
                   "tests/a/test_b.py::test_skip SKIPPED (no (real) node) [ 55%]\n"
                   "tests/a/test_b.py::test_gap XFAIL (known)            [ 66%]\n"
                   "tests/a/test_b.py::TestC::test_in_class PASSED       [ 77%]\n"
                   "tests/a/test_b.py::test_was_running ", encoding="utf-8")
    r = runner.read_log(log)
    assert (r["passed"], r["xfailed"], [f["test"] for f in r["failed"]]) == (3, 1, ["tests.a.test_b::test_bad", "tests.a.test_b::test_setup"])
    assert r["skipped"] == [{"test": "tests.a.test_b::test_skip", "reason": "no (real) node"}]
    assert runner.read_log(tmp_path / "missing.log")["passed"] == 0


def test_a_part_that_runs_out_of_time_keeps_its_failures(monkeypatch, tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text(
        "import time\ndef test_ok(): pass\ndef test_bad(): assert 0\ndef test_hangs(): time.sleep(60)\n", encoding="utf-8")
    monkeypatch.setattr(runner, "APP", tmp_path)
    r = runner.pytest_run("x", ["-p", "no:cacheprovider", "tests/test_x.py"], 8, tmp_path, dict(os.environ), "x", "c")
    assert not r["complete"] and "stopped after" in r["reason"]
    assert r["passed"] == 1 and [f["test"] for f in r["failed"]] == ["tests.test_x::test_bad"]
    assert runner.verdict(OK, [r], 1, False) == "FAILED"


def test_low_memory_is_recognised_before_the_long_wait(monkeypatch):
    from forge.contracts.types import ResourceSnapshot
    import forge.resources as resources
    for available, missing in ((638 * 2**20, True), (8 * 2**30, False)):
        monkeypatch.setattr(resources.SystemMonitor, "snapshot", lambda self: ResourceSnapshot(mem_total=16 * 2**30, mem_available=available, mem_load_pct=50.0))
        assert ("memory" in runner.memory_missing()) is missing
