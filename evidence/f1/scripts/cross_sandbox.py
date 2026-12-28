"""Can one FORGE sandbox touch another of the same user? cross_sandbox.py <out.json>

A live sandbox is the victim. The attacker is a native program started in a container the way FORGE starts Chromium, i.e. the position of
compromised browser code after it left the renderer. It tries to list, read and write the victim's browser profile and to open its processes."""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import json, os, subprocess, sys, tempfile, threading, time; sys.path.insert(0, str(ROOT / "src"))
import forge.artifacts as A
from forge.sandbox import PlaywrightSandbox, _appcontainer as ac, _isolation as I
from forge.contracts.config import SandboxConfig
from forge.contracts.types import SandboxRequest
ps = os.path.join(os.environ["SystemRoot"], r"System32\WindowsPowerShell\v1.0\powershell.exe")
def attack(cmd, pre):
    r = subprocess.run(pre + [ps, "-NoProfile", "-c", cmd], capture_output=True, text=True, timeout=40); return (r.stdout + r.stderr).strip()[-300:]
import psutil
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d, PlaywrightSandbox(SandboxConfig(), artifacts=A.FileArtifactStore(d)) as sb:
    assert sb.execute(SandboxRequest(code="1", width=50, height=50, settle_ms=0, checks=[])).ok
    pids = [p for p in sb.worker_job_pids() if "headless" in I._processes().get(p, (0, ""))[1]]
    udd = next(a.split("=", 1)[1] for p in pids for a in psutil.Process(p).cmdline() if a.startswith("--user-data-dir="))
    main = min(pids, key=lambda p: psutil.Process(p).create_time())
    f = os.path.join(udd, "Local State")
    if not os.path.exists(f): f = next(os.path.join(r, x) for r, _, fs in os.walk(udd) for x in fs)
    tests = {"list profile": "try{@(gci '%s' -Force -EA Stop).Count}catch{'DENIED '+$_.Exception.Message}" % udd,
             "read profile file": "try{$s=[IO.File]::Open('%s','Open','Read','ReadWrite,Delete');'read '+$s.Length}catch{'DENIED '+$_.Exception.Message}" % f,
             "write into profile": "try{[IO.File]::WriteAllText('%s\\x.txt','x');'written'}catch{'DENIED '+$_.Exception.Message}" % udd,
             "open victim process": "$k=Add-Type -PassThru -Name K -Namespace N -MemberDefinition '[DllImport(\"kernel32.dll\",SetLastError=true)]public static extern IntPtr OpenProcess(uint a,bool i,int p);';foreach($a in 0x1000,0x10,0x20,0x1){$h=$k::OpenProcess($a,$false,%d);'{0:x}:{1}' -f $a,($h -ne 0)}" % main}
    C = [sys.executable, "-I", ac.__file__, "--launch", "forge.sandbox.1.probe"]
    R = {}
    for w, pre in (("control: outside a container", []), ("attacker in FORGE's container", C)):
        R[w] = {k: attack(c, pre) for k, c in tests.items()}
        R[w]["file appeared in the victim's profile"] = os.path.exists(udd + "\\x.txt")
        if os.path.exists(udd + "\\x.txt"): os.remove(udd + "\\x.txt")
json.dump(R, open(sys.argv[1], "w"), indent=1); print(json.dumps(R, indent=1))
