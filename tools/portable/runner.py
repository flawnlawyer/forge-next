"""Runs FORGE's checks and tests from the portable kit and writes a report. Started by RUN-FORGE-TEST.cmd.

Folder of this file: python/ site/ browsers/ app/ (the repository at one commit) and kit.json.
Exit codes: 0 passed or unstable, 1 failed, 2 incomplete.
"""
from __future__ import annotations

import argparse
import base64
import csv
import ctypes
import hashlib
import html
import json
import os
import platform
import re
import shutil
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
NO_BROWSER_NEEDED = "Limits and jobs"                   # the part that still says something when Windows refuses the browser
WHOLE_TASKS = "tests/integration"                       # runs whole tasks, for which FORGE wants free memory
# Everything else in the environment (tokens, database addresses) stays out of the tests and the report.
KEEP_ENV = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
            "USERNAME", "USERDOMAIN", "COMPUTERNAME", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
            "PROGRAMW6432", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS")
# Hardware and settings that can explain a different result. No serial numbers, network addresses or names of accounts.
SYSTEM_QUERY = r"""
$ErrorActionPreference='SilentlyContinue'; $r=[ordered]@{}
$s=Get-CimInstance Win32_ComputerSystem; $r.maker=$s.Manufacturer; $r.model=$s.Model; $r.type=$s.PCSystemType; $r.hypervisor=$s.HypervisorPresent
$c=@(Get-CimInstance Win32_Processor)[0]; $r.max_mhz=$c.MaxClockSpeed; $r.l3_kb=$c.L3CacheSize
$r.memory=@(Get-CimInstance Win32_PhysicalMemory | %{ '{0} GB {1} MHz' -f ($_.Capacity/1GB),$_.ConfiguredClockSpeed })
$r.graphics=@(Get-CimInstance Win32_VideoController | %{ '{0} (driver {1})' -f $_.Name,$_.DriverVersion })
$r.disks=@(Get-PhysicalDisk | %{ '{0}, {1} {2}, {3} GB' -f $_.FriendlyName,$_.BusType,$_.MediaType,[math]::Round($_.Size/1GB) })
$r.bios=(Get-CimInstance Win32_BIOS).SMBIOSBIOSVersion
$r.vbs=(Get-CimInstance -Namespace root\Microsoft\Windows\DeviceGuard Win32_DeviceGuard).VirtualizationBasedSecurityStatus
$r.antivirus=@(Get-CimInstance -Namespace root\SecurityCenter2 AntiVirusProduct | %{ $_.displayName })
$r.smart_app_control=(Get-ItemProperty HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy).VerifiedAndReputablePolicyState
$v=Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion'; $r.windows='{0} {1}, build {2}.{3}' -f $v.EditionID,$v.DisplayVersion,$v.CurrentBuild,$v.UBR
$r.power_plan=(powercfg /getactivescheme) -replace '^.*\((.*)\)\s*$','$1'
[Console]::OutputEncoding=[Text.Encoding]::UTF8; $r | ConvertTo-Json -Compress
"""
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
    return {"code": own_code(), "details": system_details(), "cpu": cpu, "cores": psutil.cpu_count(logical=False), "threads": psutil.cpu_count(),
            "memory_gb": round(psutil.virtual_memory().total / 2**30, 1),
            "memory_free_gb_at_start": round(psutil.virtual_memory().available / 2**30, 1),
            "windows": "%s %s" % (platform.release(), platform.version()), "administrator": admin,
            "power": "no battery" if battery is None else "plugged in" if battery.power_plugged else "on battery"}


def system_details() -> Dict[str, Any]:
    """Answers of SYSTEM_QUERY, or the reason why there are none. A computer that refuses the query can still be tested."""
    exe = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    try:
        res = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", SYSTEM_QUERY], capture_output=True, stdin=subprocess.DEVNULL,
                             text=True, encoding="utf-8", errors="replace", timeout=90)
        found = json.loads(res.stdout)
        return found if isinstance(found, dict) else {"error": "unexpected answer"}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"error": "Windows did not answer: %s" % type(exc).__name__}


def machine_code(guid: str) -> str:
    """Short code that stays the same for one Windows installation. The installation's own number cannot be read from it."""
    return "PC-" + hashlib.sha256(("forge portable test:" + guid).encode()).hexdigest()[:6].upper()


def own_code() -> str:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
            return machine_code(str(winreg.QueryValueEx(key, "MachineGuid")[0]))
    except (ImportError, OSError):
        return "PC-unknown"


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


# ------------------------------------------------------------------ what Windows allows, and what a processor limit does here
# Windows errors for a file refused by Smart App Control or a company policy (4550, 4551, 1260) or by an antivirus (225, 226).
REFUSED = (4550, 4551, 1260, 225, 226)
LOAD = "import ctypes,json,sys\nout=[]\nfor f in sys.argv[1:]:\n    try: ctypes.WinDLL(f)\n    except OSError as e: out.append([f,e.winerror,str(e)])\nprint(json.dumps(out))"


def refused_files(work: Path, env: Dict[str, str]) -> List[Dict[str, str]]:
    """Program files of the kit that Windows does not let run. Nothing is done about it except to report it."""
    if sys.platform != "win32":
        return []
    out: List[Dict[str, str]] = []
    libraries = [str(f) for f in sorted((KIT / "site").rglob("*.pyd")) if "tests" not in f.parts]
    try:
        res = subprocess.run([sys.executable, "-c", LOAD] + libraries, env=env, cwd=str(work), stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, encoding="utf-8", errors="replace", timeout=180)
        out += [{"file": Path(f).relative_to(KIT).as_posix(), "reason": why} for f, code, why in json.loads(res.stdout) if code in REFUSED]
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print("  The program libraries could not be checked (%s)" % type(exc).__name__)
    programs = [(KIT / "site/playwright/driver/node.exe", ["--version"])]
    programs += [(f, ["--headless", "--disable-gpu", "--user-data-dir=%s" % (work / "start-profile"), "--dump-dom", "about:blank"])
                 for f in sorted((KIT / "browsers").glob("*/*/chrome-headless-shell.exe"))]
    for exe, args in programs:
        try:
            subprocess.run([str(exe)] + args, env=env, cwd=str(work), stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        except OSError as exc:
            if exc.winerror in REFUSED:                 # type: ignore[attr-defined]
                out.append({"file": exe.relative_to(KIT).as_posix(), "reason": str(exc)})
        except subprocess.SubprocessError:
            pass                                        # it started; whether it works is for the tests to say
    return out


def cpu_cap() -> List[Dict[str, Any]]:
    """What the processor limit does here: the same busy program without a limit and with limits, 3 seconds each."""
    from forge.contracts.types import ProcessLimits
    from forge.resources.limits import default_limiter
    spin = "import time\nend=time.perf_counter()+3\nwhile time.perf_counter()<end: pass"
    rows: List[Dict[str, Any]] = []
    for cap in (None, 0.25, 0.5, 0.25):
        row: Dict[str, Any] = {"cap_cores": cap}
        try:
            r = default_limiter().run([sys.executable, "-c", spin], ProcessLimits(cpu_rate_cores=cap, wall_timeout_s=30))
            row.update(cpu_s=r.cpu_s, wall_s=round(r.wall_s, 3), used_cores=None if r.cpu_s is None else round(r.cpu_s / r.wall_s, 3),
                       applied=r.limits_applied)
        except Exception as exc:                        # a measurement must not stop the test
            row["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:300])
        rows.append(row)
    return rows


def surroundings() -> Dict[str, Any]:
    """Whether this program already runs inside a job of Windows; limits of an outer job can change what an inner one does."""
    try:
        from forge.resources._winapi import is_process_in_job
        return {"already_in_job": is_process_in_job()}
    except Exception as exc:
        return {"already_in_job": "unknown: %s" % type(exc).__name__}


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


def read_log(path: Path) -> Dict[str, Any]:
    """Results of a part that was stopped: pytest writes its report only at the end, but its log names every finished test."""
    out: Dict[str, Any] = {"passed": 0, "failed": [], "skipped": [], "xfailed": 0}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        found = re.match(r"(tests/\S+?\.py::.+?) (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b(?: \((.*)\))?\s*(?:\[ *\d+%\])?\s*$", line)
        if not found:
            continue
        file, name = found.group(1).split("::", 1)
        test, state, why = file[:-3].replace("/", ".") + "::" + name.replace("::", "."), found.group(2), found.group(3) or ""
        if state in ("FAILED", "ERROR"):
            out["failed"].append({"test": test, "message": "failed; the part was stopped before pytest wrote the reason", "text": ""})
        elif state == "SKIPPED":
            out["skipped"].append({"test": test, "reason": why[:300]})
        elif state == "XFAIL":
            out["xfailed"] += 1
        else:
            out["passed"] += 1
    return out


def memory_missing() -> str:
    """Why FORGE would refuse to run a program on this computer now, or "". Asked before the part whose tests run whole tasks."""
    try:
        from forge.contracts.types import ResourceRequest
        from forge.pipeline._pipeline import _BROWSER_MEMORY_BYTES
        from forge.resources import Governor, SystemMonitor, derive_budget
        monitor = SystemMonitor()
        answer = Governor(monitor, derive_budget(monitor.hardware())).admit(
            ResourceRequest(memory_bytes=_BROWSER_MEMORY_BYTES, cpu_cores=1.0, tag="browser"))
    except Exception as exc:                            # then the tests run and speak for themselves
        print("  The free memory could not be checked (%s)" % type(exc).__name__)
        return ""
    return "" if answer.admitted or "memory" not in answer.reason else answer.reason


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
    res = read_junit(xml) if xml.is_file() else read_log(log)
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


def verdict(basic: List[Dict[str, Any]], parts: List[Dict[str, Any]], planned: int, interrupted: bool, refused: bool = False) -> str:
    if any(not b["ok"] for b in basic) or any(p["failed"] for p in parts):
        return "FAILED"                                 # also with refused files: a real failure is never hidden behind them
    if refused:
        return "BLOCKED"
    if interrupted or not basic or len(parts) < planned or any(not p["complete"] or not p["passed"] for p in parts):
        return "INCOMPLETE"
    return "UNSTABLE" if any(p["unstable"] for p in parts) else "PASSED"


# ------------------------------------------------------------------ report
STYLE = """body{font:16px/1.5 'Segoe UI',sans-serif;margin:0 auto;max-width:900px;padding:32px 20px;color:#1d2433;background:#fff}
h1{font-size:28px;margin:0}h2{font-size:19px;margin:32px 0 8px}table{border-collapse:collapse;width:100%}
td,th{text-align:left;padding:7px 10px 7px 0;border-bottom:1px solid #dfe3ea;vertical-align:top}td.n{white-space:nowrap}
.v{display:inline-block;margin:14px 0 4px;padding:4px 14px;border-radius:4px;color:#fff;font-weight:600}
.PASSED{background:#1b7f4b}.FAILED{background:#b42318}.UNSTABLE,.INCOMPLETE,.BLOCKED{background:#9a5b00}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f4f6f9;padding:10px;font-size:13px}img{border:1px solid #dfe3ea;max-width:100%}
p.s{color:#596275}@page{margin:14mm}@media print{body{padding:0;max-width:none;font-size:12px;print-color-adjust:exact}h2{break-after:avoid}tr,img{break-inside:avoid}}"""
MEANING = {"PASSED": "Every test that can run on this computer ran and passed.",
           "UNSTABLE": "Some tests failed at first and passed when they were repeated. See below.",
           "FAILED": "At least one check failed. See below.",
           "BLOCKED": "Windows refused to run some of the kit's program files. The sandbox was not tested, so this is not a pass.",
           "INCOMPLETE": "Not every part finished, so this is not a pass."}


TYPES = {1: "desktop", 2: "laptop", 3: "workstation", 4: "server", 5: "server", 7: "server", 8: "tablet"}
STATES = {"vbs": {0: "off", 1: "on, not running", 2: "running"}, "smart_app_control": {0: "off", 1: "on", 2: "evaluating"}}


def computer_name(m: Dict[str, Any]) -> str:
    d = m.get("details") or {}
    return " ".join(str(d[k]).strip() for k in ("maker", "model") if d.get(k)) or m["cpu"]


def system_rows(m: Dict[str, Any]) -> List[Any]:
    """(label, value) for the report. What the computer did not tell is shown as unknown, never left out."""
    d = m.get("details") or {}

    def get(key: str) -> str:
        v = d.get(key)
        if isinstance(v, list):
            return "; ".join(str(x) for x in v) or "unknown"
        return "unknown" if v in (None, "") else STATES.get(key, {}).get(v, str(v))
    return [("Computer", "%s, %s" % (computer_name(m), TYPES.get(d.get("type"), "type unknown"))), ("Code", m["code"]),
            ("Processor", "%s, %s cores, %s threads, %s MHz, %s KB L3 cache" % (m["cpu"], m["cores"], m["threads"], get("max_mhz"), get("l3_kb"))),
            ("Memory", "%s GB usable, %s GB free at the start; modules: %s" % (m["memory_gb"], m["memory_free_gb_at_start"], get("memory"))),
            ("Graphics", get("graphics")), ("Disks", get("disks")), ("Windows", get("windows") if d.get("windows") else m["windows"]),
            ("BIOS", get("bios")), ("Power", "%s, plan: %s" % (m["power"], get("power_plan"))), ("Antivirus", get("antivirus")),
            ("Virtualization-based security", get("vbs")), ("Smart App Control", get("smart_app_control")),
            ("Hypervisor present", get("hypervisor")), ("Run as administrator", "yes" if m["administrator"] else "no")] + (
                [("Not complete", d["error"])] if d.get("error") else [])


def e(value: Any) -> str:
    return html.escape(str(value))


def page(title: str, body: str) -> str:
    return "<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width'><title>%s</title><style>%s</style><body>%s" % (
        e(title), STYLE, body)


def render(r: Dict[str, Any]) -> str:
    m, k = r["machine"], r["kit"]
    o = ["<h1>FORGE on %s</h1>" % e(computer_name(m)), "<div class='v %s'>%s</div><p>%s</p>" % (r["verdict"], r["verdict"], MEANING[r["verdict"]]),
         "<p class=s>%s<br>FORGE %s, commit %s. Report %s, %s, %d min.</p>" % (
             e(m["cpu"]), e(k["forge"]), e(k["commit"][:7]), e(r["id"]), e(r["started_utc"]), r["seconds"] // 60),
         ]
    if r.get("refused"):
        o.append("<h2>Refused by Windows</h2><p>Smart App Control, a company policy or an antivirus did not let these files run. "
                 "The parts that need the browser were left out. Do not switch protection off for this test.</p><table>")
        o += ["<tr><td>%s<td>%s" % (e(f["file"]), e(f["reason"])) for f in r["refused"]]
        o.append("</table>")
    o.append("<h2>Basic checks</h2><table>" if r["basic"] else "<h2>Basic checks</h2><p>Not run.</p><table>")
    for b in r["basic"]:
        o.append("<tr><td>%s<td>%s<td>%s<td class=n>%s s" % ("OK" if b["ok"] else "<b>FAILED</b>", e(b["name"]), e(b["detail"]), b["seconds"]))
    o.append("</table>")
    o += ["<p><img alt='Picture drawn on this computer' src='data:image/png;base64,%s'>" % b["png"] for b in r["basic"] if b.get("png")]
    o.append("<h2>System</h2><table>")
    o += ["<tr><td class=n>%s<td>%s" % (e(name), e(value)) for name, value in system_rows(m)]
    o.append("</table>")
    o.append("<h2>Tests</h2><table><tr><th>Part<th>Passed<th>Failed<th>Unstable<th>Skipped<th>Known gaps<th>Time")
    for p in r["parts"]:
        o.append("<tr><td>%s%s<td>%d<td>%d<td>%d<td>%d<td>%d<td class=n>%d s" % (e(p["name"]), "" if p["complete"] else "<br><b>not finished:</b> " + e(p["reason"]),
                 p["passed"], len(p["failed"]), len(p["unstable"]), len(p["skipped"]), p["xfailed"], p["seconds"]))
    o.append("</table>")
    if r.get("cpu_cap"):
        o.append("<h2>Processor limit</h2><table><tr><th>Limit in cores<th>Used cores<th>Processor time<th>Time")
        o += ["<tr><td>%s<td>%s<td>%s s<td>%s s" % tuple(e(x) for x in (c["cap_cores"] or "none", c.get("used_cores", c.get("error")), c.get("cpu_s"), c.get("wall_s")))
              for c in r["cpu_cap"]]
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


COLUMNS = ["code", "computer", "result", "started_utc", "forge", "commit", "processor", "cores", "threads", "memory_gb", "windows", "graphics", "power",
           "antivirus", "passed", "failed", "unstable", "skipped", "test_seconds", "picture_seconds", "report"]


def table_row(r: Dict[str, Any], folder: str) -> Dict[str, Any]:
    m, rows = r["machine"], dict(system_rows(r["machine"]))
    count = {k: sum(len(p[k]) for p in r["parts"]) for k in ("failed", "unstable", "skipped")}
    return dict(count, code=m["code"], computer=computer_name(m), result=r["verdict"], started_utc=r["started_utc"], forge=r["kit"]["forge"],
                commit=r["kit"]["commit"][:7], processor=m["cpu"], cores=m["cores"], threads=m["threads"], memory_gb=m["memory_gb"],
                windows=rows["Windows"], graphics=rows["Graphics"], power=rows["Power"], antivirus=rows["Antivirus"],
                passed=sum(p["passed"] for p in r["parts"]), test_seconds=round(sum(p["seconds"] for p in r["parts"])),
                picture_seconds=next((b["seconds"] for b in r["basic"] if b["name"] == "Draws a picture"), ""), report=folder)


def write_index(results: Path) -> None:
    """all-computers.html, .csv and .pdf from every report in the folder."""
    rows, broken = [], []
    for f in sorted(results.glob("*/report.json"), reverse=True):
        try:
            rows.append(table_row(json.loads(f.read_text(encoding="utf-8")), f.parent.name))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            broken.append(f.parent.name)
    body = ["<h1>FORGE on all tested computers</h1><p class=s>Reports: %d. Computers: %d.</p><table><tr><th>Result<th>Computer<th>System<th>Tests<th>Kit" % (
        len(rows), len({x["code"] for x in rows}))]
    for x in rows:
        body.append("<tr><td><span class='v %s'>%s</span><td><a href='%s/report.html'>%s</a><br>%s<td>%s<br>%s GB, %s<td>%d passed<br>%d failed, %d unstable, %d skipped<br>%d s"
                    "<td>%s, %s<br>%s" % tuple(e(x[k]) if isinstance(x[k], str) else x[k] for k in (
                        "result", "result", "report", "computer", "code", "processor", "memory_gb", "windows", "passed", "failed", "unstable", "skipped",
                        "test_seconds", "forge", "commit", "started_utc")))
    body.append("</table>" + "".join("<p>%s could not be read.</p>" % e(b) for b in broken))
    (results / "all-computers.html").write_text(page("FORGE on all tested computers", "\n".join(body)), encoding="utf-8")
    try:
        with (results / "all-computers.csv").open("w", encoding="utf-8-sig", newline="") as f:       # the mark tells Excel that it is UTF-8
            w = csv.DictWriter(f, COLUMNS)
            w.writeheader()
            w.writerows(rows)
    except OSError as exc:                              # open in Excel
        print("  all-computers.csv was not updated (%s)" % type(exc).__name__)
    write_pdf(results / "all-computers.html", results / "all-computers.pdf")


def combine(sources: List[Path], target: Path) -> int:
    """Copy the reports found below ``sources`` into ``target`` and list them all. A report that is already there is left as it is."""
    target.mkdir(parents=True, exist_ok=True)
    added = 0
    for source in sources:
        for f in sorted(source.rglob("report.json")):
            dest = target / f.parent.name
            if not dest.exists():
                shutil.copytree(f.parent, dest)
                added += 1
            elif (dest / "report.json").read_bytes() != f.read_bytes():
                print("  Not added, another report has the same name: %s" % f.parent)
    write_index(target)
    return added


def write_pdf(source: Path, target: Path) -> bool:
    """Print one of our own report pages with the kit's browser, or with the Edge of Windows if that one may not run.
    Edge gets an empty profile of its own. The report does not depend on the PDF."""
    browsers = sorted((KIT / "browsers").glob("*/*/chrome-headless-shell.exe"))
    browsers += [p for v in ("PROGRAMFILES(X86)", "PROGRAMFILES") if os.environ.get(v)
                 for p in [Path(os.environ[v]) / "Microsoft/Edge/Application/msedge.exe"] if p.is_file()]
    why = "no browser"
    for exe in browsers:
        made = KIT / "work" / ("%s.pdf" % uuid.uuid4().hex)
        made.parent.mkdir(exist_ok=True)
        try:
            subprocess.run([str(exe), "--headless", "--disable-gpu", "--no-first-run", "--no-pdf-header-footer",
                            "--user-data-dir=%s" % (KIT / "work" / ("pdf-profile-" + exe.stem)),
                            "--print-to-pdf=%s" % made, source.resolve().as_uri()], stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
            if made.is_file() and made.read_bytes()[:5] == b"%PDF-":
                target.write_bytes(made.read_bytes())
                return True
            why = "%s made no PDF" % exe.name
        except (OSError, subprocess.SubprocessError) as exc:
            why = "%s: %s" % (exe.name, type(exc).__name__)
    print("  %s was not written (%s)" % (target.name, why))
    return False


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
            printable = KIT / "work" / "print.html"             # a closed section would be missing on paper
            printable.parent.mkdir(exist_ok=True)
            printable.write_text(render(report).replace("<details>", "<details open>"), encoding="utf-8")
            write_pdf(printable, folder / "report.pdf")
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
    ap.add_argument("--combine", type=Path, nargs="+", metavar="FOLDER", help="no test: collect the reports below these folders into --out")
    a = ap.parse_args(argv)
    work = KIT / "work"
    work.mkdir(exist_ok=True)
    if a.combine:
        empty = [s for s in a.combine if next(s.rglob("report.json"), None) is None]
        if empty:                                       # a mistyped folder must not look like a finished collection
            print("  Nothing was combined. No reports found in: %s" % ", ".join(str(s) for s in empty))
            return 2
        print("  %d reports added to %s" % (combine(a.combine, a.out.resolve()), a.out.resolve()))
        return 0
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
    report: Dict[str, Any] = {"id": "%s-%s-%s" % (own_code(), time.strftime("%Y%m%d-%H%M", time.gmtime()), uuid.uuid4().hex[:4]), "started_utc": started,
                              "kit": json.loads((KIT / "kit.json").read_text(encoding="utf-8")), "machine": machine(), "basic": [], "parts": []}
    m = report["machine"]
    print("  %s (%s)\n  %s, %s GB, Windows %s, %s\n" % (computer_name(m), m["code"], m["cpu"], m["memory_gb"], m["windows"], m["power"]))
    interrupted = False
    try:
        report["refused"] = refused_files(work, env)
        for f in report["refused"]:
            print("  BLOCKED by Windows: %s" % f["file"])
        report["surroundings"], report["cpu_cap"] = surroundings(), cpu_cap()
        report["basic"] = [] if report["refused"] else run_basic(work, env)
        for b in report["basic"]:
            print("  %-6s %s: %s" % ("OK" if b["ok"] else "FAILED", b["name"], scrub(b["detail"])[:200]))
        print()
        for name, paths, limit_s in PARTS:
            if (not a.part or name in a.part) and (not report["refused"] or name == NO_BROWSER_NEEDED):
                low = memory_missing() if WHOLE_TASKS in paths else ""
                if low:                                 # each of these tests would wait two minutes and then fail
                    print("  LOW MEMORY: %s" % low)
                    paths = [p for p in paths if p != WHOLE_TASKS]
                result = run_part(name, paths, limit_s, work, env)
                if low:
                    result.update(complete=False, reason="%s was left out. %s" % (WHOLE_TASKS, low))
                report["parts"].append(result)
    except KeyboardInterrupt:
        interrupted = True
        print("\n  Stopped by you.")
    report["seconds"] = round(time.monotonic() - t0)
    report["verdict"] = verdict(report["basic"], report["parts"], len(PARTS), interrupted, bool(report.get("refused")))
    where = save(report, a.out.resolve(), scrub)
    # Remove only copies that appeared during this run and came from this kit's browser revision.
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
