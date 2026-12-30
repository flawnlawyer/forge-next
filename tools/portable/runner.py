"""Runs FORGE's checks and tests from the portable kit and writes a report. Started by RUN-FORGE-TEST.cmd.

Folder of this file: python/ site/ browsers/ app/ (the repository at one commit) and kit.json.
Exit codes: 0 passed or unstable, 1 failed, 2 incomplete.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import html
import json
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional

KIT = Path(__file__).resolve().parent
APP = KIT / "app"
# One part at a time: at most one browser runs, and the network tests count packets of the whole computer.
PARTS = [
    ("Sandbox", ["tests/sandbox"], 1800),
    ("Security", ["tests/security"], 2400),
    ("Limits and jobs", ["tests/resources", "tests/runtime", "tests/regression", "tests/storage", "tests/artifacts"], 1800),
    ("Evaluation", ["tests/evaluation", "tests/optimize", "tests/pipeline", "tests/models"], 1800),
    ("Whole system", ["tests/api", "tests/cli", "tests/config", "tests/contracts", "tests/dashboard", "tests/integration", "tests/portable"], 1800),
]
# Everything else in the environment (tokens, database addresses) stays out of the tests and the report.
KEEP_ENV = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
            "USERNAME", "USERDOMAIN", "COMPUTERNAME", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
            "PROGRAMW6432", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS")
DRAW = """
const g = document.getElementById('forge-canvas').getContext('2d');
g.fillStyle = '#101828'; g.fillRect(0, 0, 320, 200);
for (let i = 0; i < 9; i++) { g.fillStyle = 'hsl(' + (i * 40) + ',85%,58%)'; g.beginPath(); g.arc(40 + i * 30, 100 + 45 * Math.sin(i), 14, 0, 7); g.fill(); }
g.fillStyle = '#ffffff'; g.font = '18px sans-serif'; g.fillText('drawn inside the FORGE sandbox', 30, 185);
"""


def scrubber() -> Any:
    """Function that removes this user's and computer's names from text."""
    pairs = []
    for value, name in ((str(KIT), "<kit>"), (os.environ.get("USERPROFILE"), "<home>"), (os.environ.get("COMPUTERNAME"), "<computer>"),
                        (socket.gethostname(), "<computer>"), (os.environ.get("USERDOMAIN"), "<domain>"), (os.environ.get("USERNAME"), "<user>")):
        if value:
            for form in {value, value.replace("\\", "\\\\"), value.replace("\\", "/")}:
                part = re.escape(form)
                if name in ("<user>", "<domain>", "<computer>"):      # whole words: a user called "test" must not change every word
                    part = r"(?<![A-Za-z0-9])" + part + r"(?![A-Za-z0-9])"
                pairs.append((len(form), re.compile(part, re.I), name))
    pairs.sort(key=lambda p: -p[0])

    def scrub(text: str) -> str:
        for _, pattern, name in pairs:
            text = pattern.sub(lambda _m, n=name: n, text)
        return text
    return scrub


def child_env(work: Path) -> Dict[str, str]:
    env = {k: os.environ[k] for k in KEEP_ENV if k in os.environ}
    system = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32")
    env["PATH"] = os.pathsep.join([system, os.path.dirname(system), os.path.join(system, "Wbem"), os.path.join(system, "WindowsPowerShell", "v1.0")])
    env.update(PLAYWRIGHT_BROWSERS_PATH=str(KIT / "browsers"), PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    return env


def machine() -> Dict[str, Any]:
    import psutil
    cpu = platform.processor()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            cpu = str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
    except (ImportError, OSError):
        pass
    battery = psutil.sensors_battery()
    admin = bool(ctypes.windll.shell32.IsUserAnAdmin()) if sys.platform == "win32" else False
    return {"cpu": cpu, "cores": psutil.cpu_count(logical=False), "threads": psutil.cpu_count(),
            "memory_gb": round(psutil.virtual_memory().total / 2**30, 1),
            "memory_free_gb_at_start": round(psutil.virtual_memory().available / 2**30, 1),
            "windows": "%s %s" % (platform.release(), platform.version()), "administrator": admin,
            "power": "no battery" if battery is None else "plugged in" if battery.power_plugged else "on battery"}


def kill_tree(proc: "subprocess.Popen[str]") -> None:
    import psutil
    try:
        children = psutil.Process(proc.pid).children(recursive=True)
    except psutil.Error:
        children = []
    for p in children:
        try:
            p.kill()
        except psutil.Error:
            pass
    proc.kill()


# ------------------------------------------------------------------ basic checks, in their own process
def basic_checks(work: Path) -> List[Dict[str, Any]]:
    """Three things anyone can understand: it draws, the network is closed, an endless program is stopped."""
    from forge.artifacts import FileArtifactStore
    from forge.contracts.config import SandboxConfig
    from forge.contracts.types import SandboxRequest
    from forge.sandbox import PlaywrightSandbox

    out: List[Dict[str, Any]] = []

    def check(name: str, fn: Any) -> None:
        t0, row = time.monotonic(), {"name": name, "ok": False}
        try:
            row["ok"], row["detail"] = fn(row)
        except Exception as exc:                        # the report must show the reason, whatever it is
            row["detail"] = "%s: %s" % (type(exc).__name__, str(exc)[:600])
        row["seconds"] = round(time.monotonic() - t0, 2)
        out.append(row)

    store = FileArtifactStore(str(work / "artifacts"))
    with PlaywrightSandbox(SandboxConfig(timeout_s=10.0), artifacts=store) as sandbox:
        def draws(row: Dict[str, Any]) -> Any:
            r = sandbox.execute(SandboxRequest(code=DRAW, width=320, height=200, checks=["__forge.colorFraction('#101828') > 0.3"]))
            if r.screenshot is not None:
                row["png"] = base64.b64encode(store.read_bytes(r.screenshot.id)).decode()
            return bool(r.ok and r.screenshot and r.checks and r.checks[0].passed), str(r.error or "picture drawn and checked")

        def network(row: Dict[str, Any]) -> Any:
            with socket.create_server(("127.0.0.1", 0)) as server:
                port = server.getsockname()[1]
                server.settimeout(5)
                socket.create_connection(("127.0.0.1", port), timeout=5).close()
                server.accept()[0].close()              # control: the listener does notice a connection
                r = sandbox.execute(SandboxRequest(settle_ms=1500, code=(
                    "fetch('http://127.0.0.1:%d/').catch(function(){}); new Image().src = 'http://127.0.0.1:%d/i.png';" % (port, port))))
                server.settimeout(1)
                try:
                    server.accept()[0].close()
                    return False, "THE PROGRAM REACHED THE NETWORK"
                except TimeoutError:
                    return bool(r.ok), str(r.error or "two connection attempts, none arrived")

        def endless(row: Dict[str, Any]) -> Any:
            r = sandbox.execute(SandboxRequest(code="while (true) {}", timeout_s=3.0))
            return bool(r.timed_out and not r.ok), "stopped" if r.timed_out else "not stopped: %s" % (r.error,)

        check("Draws a picture", draws)
        check("Keeps generated programs off the network", network)
        check("Stops an endless program", endless)
    return out


def run_basic(work: Path, env: Dict[str, str]) -> List[Dict[str, Any]]:
    target = work / "basic.json"
    try:
        res = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--basic", str(target)], env=env, cwd=str(work),
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
        if target.is_file():
            return json.loads(target.read_text(encoding="utf-8"))
        why = (res.stderr or res.stdout)[-800:]
    except subprocess.TimeoutExpired:
        why = "no answer within 180 s"
    return [{"name": "Starts the sandbox", "ok": False, "detail": why, "seconds": 0}]


# ------------------------------------------------------------------ tests
def read_junit(path: Path) -> Dict[str, Any]:
    out: Dict[str, Any] = {"passed": 0, "failed": [], "skipped": [], "xfailed": 0}
    for case in ET.parse(path).getroot().iter("testcase"):
        name = "%s::%s" % (case.get("classname", ""), case.get("name", ""))
        bad = [c for c in case if c.tag in ("failure", "error")]
        skip = case.find("skipped")
        if bad:
            out["failed"].append({"test": name, "message": (bad[0].get("message") or "")[:500], "text": (bad[0].text or "")[-4000:]})
        elif skip is not None and skip.get("type") == "pytest.xfail":
            out["xfailed"] += 1
        elif skip is not None:
            out["skipped"].append({"test": name, "reason": (skip.get("message") or "")[:300]})
        else:
            out["passed"] += 1
    return out


def pytest_run(label: str, args: List[str], limit_s: float, work: Path, env: Dict[str, str], tag: str, cache: str) -> Dict[str, Any]:
    xml, log = work / (tag + ".xml"), work / (tag + ".log")
    cmd = [sys.executable, "-m", "pytest", "-m", "not live", "-v", "--tb=short", "--junitxml=%s" % xml,
           "--basetemp=%s" % (work / ("t-" + tag)), "-o", "cache_dir=%s" % (work / cache)] + args
    t0, done, total, bad = time.monotonic(), 0, 0, 0
    with log.open("w", encoding="utf-8") as sink:
        proc = subprocess.Popen(cmd, cwd=str(APP), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace")
        late = threading.Event()
        timer = threading.Timer(limit_s, lambda: (late.set(), kill_tree(proc)))
        timer.daemon = True
        timer.start()
        try:
            for line in proc.stdout or ():
                sink.write(line)
                found = re.search(r"collected (\d+) items(?:.* (\d+) selected)?", line)
                if found:
                    total = int(found.group(2) or found.group(1))
                if re.search(r" (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b.*\[ *\d+%\]", line):
                    done += 1
                    bad += bool(re.search(r" (FAILED|ERROR)\b", line))
                    print("\r  %-16s %4d of %-4d  failed: %-3d %4d s " % (label, done, total, bad, time.monotonic() - t0), end="", flush=True)
            code = proc.wait(timeout=60)
        except BaseException:
            kill_tree(proc)
            raise
        finally:
            timer.cancel()
    print()
    res = read_junit(xml) if xml.is_file() else {"passed": 0, "failed": [], "skipped": [], "xfailed": 0}
    # pytest: 0 all passed, 1 some failed. Anything else means that tests are missing from the count.
    res.update(name=label, seconds=round(time.monotonic() - t0, 1), complete=code in (0, 1) and xml.is_file() and not late.is_set())
    if not res["complete"]:
        res["reason"] = "stopped after %d s" % limit_s if late.is_set() else "the test program ended with code %s" % code
        res["log_end"] = log.read_text(encoding="utf-8", errors="replace")[-3000:]
    return res


def run_part(name: str, paths: List[str], limit_s: float, work: Path, env: Dict[str, str]) -> Dict[str, Any]:
    tag = re.sub(r"\W+", "-", name.lower())
    first = pytest_run(name, paths, limit_s, work, env, tag, "cache-" + tag)
    first["unstable"] = []
    if first["complete"] and first["failed"]:
        again = pytest_run("  failed ones", paths + ["--lf", "--lfnf=none"], limit_s, work, env, tag + "-again", "cache-" + tag)
        first["repeat_complete"] = again["complete"]
        still = {f["test"] for f in again["failed"]}
        # A test counts as unstable only if the repeat really ran and passed it, not if it was skipped or left out.
        if again["complete"] and not again["skipped"] and again["passed"] + len(still) >= len(first["failed"]):
            first["unstable"] = [f for f in first["failed"] if f["test"] not in still]
            first["failed"] = [f for f in first["failed"] if f["test"] in still]
    return first


def verdict(basic: List[Dict[str, Any]], parts: List[Dict[str, Any]], planned: int, interrupted: bool) -> str:
    if any(not b["ok"] for b in basic) or any(p["failed"] for p in parts):
        return "FAILED"
    if interrupted or not basic or len(parts) < planned or any(not p["complete"] or not p["passed"] for p in parts):
        return "INCOMPLETE"
    return "UNSTABLE" if any(p["unstable"] for p in parts) else "PASSED"


# ------------------------------------------------------------------ report
STYLE = """body{font:16px/1.5 'Segoe UI',sans-serif;margin:0 auto;max-width:900px;padding:32px 20px;color:#1d2433;background:#fff}
h1{font-size:28px;margin:0}h2{font-size:19px;margin:32px 0 8px}table{border-collapse:collapse;width:100%}
td,th{text-align:left;padding:7px 10px 7px 0;border-bottom:1px solid #dfe3ea;vertical-align:top}td.n{white-space:nowrap}
.v{display:inline-block;margin:14px 0 4px;padding:4px 14px;border-radius:4px;color:#fff;font-weight:600}
.PASSED{background:#1b7f4b}.FAILED{background:#b42318}.UNSTABLE,.INCOMPLETE{background:#9a5b00}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f4f6f9;padding:10px;font-size:13px}img{border:1px solid #dfe3ea;max-width:100%}
p.s{color:#596275}"""
MEANING = {"PASSED": "Every test that can run on this computer ran and passed.",
           "UNSTABLE": "Some tests failed at first and passed when they were repeated. See below.",
           "FAILED": "At least one check failed. See below.",
           "INCOMPLETE": "Not every part finished, so this is not a pass."}


def e(value: Any) -> str:
    return html.escape(str(value))


def page(title: str, body: str) -> str:
    return "<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width'><title>%s</title><style>%s</style><body>%s" % (
        e(title), STYLE, body)


def render(r: Dict[str, Any]) -> str:
    m, k = r["machine"], r["kit"]
    o = ["<h1>FORGE on %s</h1>" % e(m["cpu"]), "<div class='v %s'>%s</div><p>%s</p>" % (r["verdict"], r["verdict"], MEANING[r["verdict"]]),
         "<p class=s>%s cores, %s threads, %s GB memory, Windows %s, %s%s<br>FORGE %s, commit %s. Report %s, %s, %d min.</p>" % (
             e(m["cores"]), e(m["threads"]), e(m["memory_gb"]), e(m["windows"]), e(m["power"]), ", run as administrator" if m["administrator"] else "",
             e(k["forge"]), e(k["commit"][:7]), e(r["id"]), e(r["started_utc"]), r["seconds"] // 60),
         "<h2>Basic checks</h2><table>"]
    for b in r["basic"]:
        o.append("<tr><td>%s<td>%s<td>%s<td class=n>%s s" % ("OK" if b["ok"] else "<b>FAILED</b>", e(b["name"]), e(b["detail"]), b["seconds"]))
    o.append("</table>")
    o += ["<p><img alt='Picture drawn on this computer' src='data:image/png;base64,%s'>" % b["png"] for b in r["basic"] if b.get("png")]
    o.append("<h2>Tests</h2><table><tr><th>Part<th>Passed<th>Failed<th>Unstable<th>Skipped<th>Known gaps<th>Time")
    for p in r["parts"]:
        o.append("<tr><td>%s%s<td>%d<td>%d<td>%d<td>%d<td>%d<td class=n>%d s" % (e(p["name"]), "" if p["complete"] else "<br><b>not finished:</b> " + e(p["reason"]),
                 p["passed"], len(p["failed"]), len(p["unstable"]), len(p["skipped"]), p["xfailed"], p["seconds"]))
    o.append("</table>")
    for title, key in (("Failed twice, or not repeated", "failed"), ("Unstable: failed first, passed when repeated", "unstable")):
        rows = [f for p in r["parts"] for f in p[key]]
        if rows:
            o.append("<h2>%s</h2>" % title)
            o += ["<details><summary>%s</summary><pre>%s\n\n%s</pre></details>" % (e(f["test"]), e(f["message"]), e(f["text"])) for f in rows]
    ends = [p for p in r["parts"] if p.get("log_end")]
    o += ["<h2>End of the log: %s</h2><pre>%s</pre>" % (e(p["name"]), e(p["log_end"])) for p in ends]
    reasons: Dict[str, int] = {}
    for p in r["parts"]:
        for s in p["skipped"]:
            reasons[s["reason"]] = reasons.get(s["reason"], 0) + 1
    if reasons:
        o.append("<h2>Skipped tests</h2><p class=s>Skipped is not passed. These did not run here:</p><table>")
        o += ["<tr><td>%d<td>%s" % (n, e(why)) for why, n in sorted(reasons.items(), key=lambda x: -x[1])]
        o.append("</table>")
    o.append("<p class=s>Tests with a live AI model are not part of this kit. User name, computer name and home folder were removed from this report.</p>")
    return page("FORGE test: %s" % r["verdict"], "\n".join(o))


def write_index(results: Path) -> None:
    rows = []
    for f in sorted(results.glob("*/report.json"), reverse=True):
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
            rows.append("<tr><td><span class='v %s'>%s</span><td><a href='%s/report.html'>%s</a><td>%s GB<td>Windows %s<td>%s, %s<td>%d passed, %d failed" % (
                e(r["verdict"]), e(r["verdict"]), e(f.parent.name), e(r["machine"]["cpu"]), e(r["machine"]["memory_gb"]), e(r["machine"]["windows"]),
                e(r["kit"]["forge"]), e(r["kit"]["commit"][:7]), sum(p["passed"] for p in r["parts"]), sum(len(p["failed"]) for p in r["parts"])))
        except (OSError, ValueError, KeyError, TypeError):
            rows.append("<tr><td colspan=6>%s could not be read" % e(f.parent.name))
    (results / "index.html").write_text(page("FORGE on all tested computers", "<h1>FORGE on all tested computers</h1><table>%s</table>" % "\n".join(rows)), encoding="utf-8")


def save(report: Dict[str, Any], out: Path, scrub: Any) -> Path:
    """Write the report next to the kit, or on the desktop if the stick is read-only."""
    # The names are removed from every string before anything is written.
    def clean(v: Any) -> Any:
        if isinstance(v, dict):
            return {k: x if k == "png" else clean(x) for k, x in v.items()}
        return [clean(x) for x in v] if isinstance(v, list) else scrub(v) if isinstance(v, str) else v
    report = clean(report)
    for base in (out, Path(os.environ.get("USERPROFILE", ".")) / "FORGE-test-results"):
        try:
            folder = base / report["id"]
            folder.mkdir(parents=True)
            (folder / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
            (folder / "report.html").write_text(render(report), encoding="utf-8")
            write_index(base)
            return folder / "report.html"
        except OSError as exc:
            print("  Cannot write to %s (%s)" % (base, exc))
    raise SystemExit(2)


def browser_copies() -> Any:
    """Folders of browser copies that the sandbox made in the user's profile."""
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "forge" / "sandbox-browser-2"
    return {p for p in root.iterdir()} if root.is_dir() else set()


def only_one() -> Any:
    """Handle that marks this run, or None if another one is running: two would disturb each other's measurements and browser."""
    if sys.platform != "win32":
        return True
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.restype, k.CreateMutexW.argtypes = ctypes.c_void_p, [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    handle = k.CreateMutexW(None, 0, "Local\\ForgePortableTest")
    return handle if handle and ctypes.get_last_error() != 183 else None       # ERROR_ALREADY_EXISTS


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path.cwd() / "results")
    ap.add_argument("--part", action="append", help="run only this part (for development; the result is never PASSED)")
    ap.add_argument("--basic", type=Path, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    work = KIT / "work"
    work.mkdir(exist_ok=True)
    if a.basic:
        a.basic.write_text(json.dumps(basic_checks(work)), encoding="utf-8")
        return 0
    lock = True if a.part else only_one()                   # kept until the program ends
    if not lock:
        print("  This test is already running on this computer.")
        return 2
    if sys.platform == "win32":
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)      # no sleep while this program runs
    t0, env, scrub, before = time.monotonic(), child_env(work), scrubber(), browser_copies()
    started = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    report: Dict[str, Any] = {"id": "%s-%s" % (time.strftime("%Y%m%d-%H%M", time.gmtime()), uuid.uuid4().hex[:4]), "started_utc": started,
                              "kit": json.loads((KIT / "kit.json").read_text(encoding="utf-8")), "machine": machine(), "basic": [], "parts": []}
    m = report["machine"]
    print("  %s, %s GB, Windows %s, %s\n" % (m["cpu"], m["memory_gb"], m["windows"], m["power"]))
    interrupted = False
    try:
        report["basic"] = run_basic(work, env)
        for b in report["basic"]:
            print("  %-6s %s: %s" % ("OK" if b["ok"] else "FAILED", b["name"], scrub(b["detail"])[:200]))
        print()
        for name, paths, limit_s in PARTS:
            if not a.part or name in a.part:
                report["parts"].append(run_part(name, paths, limit_s, work, env))
    except KeyboardInterrupt:
        interrupted = True
        print("\n  Stopped by you.")
    report["seconds"] = round(time.monotonic() - t0)
    report["verdict"] = verdict(report["basic"], report["parts"], len(PARTS), interrupted)
    where = save(report, a.out.resolve(), scrub)
    # Remove only copies that appeared during this run and came from this kit's browser revision.
    import shutil
    for copy in set() if a.part else browser_copies() - before:
        if copy.name.startswith(tuple(p.name for p in (KIT / "browsers").iterdir())):
            shutil.rmtree(copy, ignore_errors=True)
    print("\n  RESULT: %s. %s\n  Report: %s" % (report["verdict"], MEANING[report["verdict"]], where))
    if not os.environ.get("FORGE_PORTABLE_UNATTENDED"):
        try:
            os.startfile(where)                         # type: ignore[attr-defined]
        except OSError:
            pass
    return {"PASSED": 0, "UNSTABLE": 0, "FAILED": 1}.get(report["verdict"], 2)


if __name__ == "__main__":
    sys.exit(main())
