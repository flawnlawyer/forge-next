"""How much RLIMIT_DATA counts for each process of a sandbox, and at which cap it still starts: memory_reservation.py <out.json>

RLIMIT_DATA counts private writable mappings (VmData), used or not. The browser runs with and without that limit; the polled cap stays."""
import json, os, pathlib, platform, sys, tempfile, threading, time
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "src"))
from forge.artifacts import FileArtifactStore
from forge.contracts.config import SandboxConfig
from forge.contracts.types import ProcessLimits, SandboxRequest
from forge.resources import limits as limmod
from forge.sandbox import PlaywrightSandbox

MiB = 1 << 20
REQ = dict(code="document.querySelector('canvas').getContext('2d').fillRect(0,0,9,9)", width=512, height=512, timeout_s=8)
backend = limmod._PosixBackend
real_init = backend.__init__


def kind(pid):
    try:
        args = pathlib.Path("/proc/%s/cmdline" % pid).read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        name = pathlib.Path("/proc/%s/comm" % pid).read_text().strip()
    except OSError:
        return None
    return name + (" " + args.split("--type=")[1].split()[0] if "--type=" in args else "")


def status(pid):
    try:
        lines = pathlib.Path("/proc/%s/status" % pid).read_text().splitlines()
    except OSError:
        return None
    return {x.split(":")[0]: int(x.split()[1]) * 1024 for x in lines if x.startswith(("VmData:", "RssAnon:", "RssShmem:"))}


def run(cap, kernel):
    def init(self, *a, **k):
        real_init(self, *a, **k)
        self.kernel_cap = self.kernel_cap and kernel
    backend.__init__ = init
    seen, stop, out = {}, threading.Event(), {"cap_mib": cap // MiB, "rlimit_data": kernel}
    limits = ProcessLimits(memory_bytes=cap, cpu_time_s=60.0, wall_timeout_s=60.0)
    with tempfile.TemporaryDirectory() as d, PlaywrightSandbox(SandboxConfig(worker_limits=limits), artifacts=FileArtifactStore(d)) as sb:
        def watch():
            while not stop.wait(0.003):
                total = 0
                for pid in sb.worker_job_pids():
                    k, s = kind(pid), status(pid)
                    if not k or not s:
                        continue
                    used = s.get("RssAnon", 0) + s.get("RssShmem", 0)
                    total += used
                    best = seen.setdefault(k, {"VmData": 0, "used": 0})
                    best["VmData"], best["used"] = max(best["VmData"], s.get("VmData", 0)), max(best["used"], used)
                out["peak_sum_used_mib"] = round(max(out.get("peak_sum_used_mib", 0), total / MiB), 1)
        t = threading.Thread(target=watch); t.start()
        try:
            rs = [sb.execute(SandboxRequest(**REQ)) for _ in range(3)]
            out["ok"] = [r.ok for r in rs]
            out["errors"] = [r.error for r in rs if r.error]
        except Exception as exc:
            out["ok"], out["errors"] = [False], [str(exc)[:200], str(getattr(exc, "details", ""))[-600:]]
        h = sb._holder[0]
        out["stderr"] = h.tail()[-900:] if h else ""
        stop.set(); t.join()
    out["peak_mib"] = {k: {n: round(v / MiB, 1) for n, v in s.items()} for k, s in sorted(seen.items())}
    return out


res = {"system": platform.platform(), "python": platform.python_version(), "cpus": os.cpu_count(),
       "runs": [run(1536 * MiB, False), run(512 * MiB, False)] + [run(c * MiB, True) for c in (512, 512, 640, 768, 1024, 1536)]}
print(json.dumps(res, indent=1))
pathlib.Path(sys.argv[1]).write_text(json.dumps(res, indent=1) + "\n", encoding="utf-8")
