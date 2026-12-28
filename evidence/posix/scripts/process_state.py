"""State of every process of a running sandbox, read from the kernel: process_state.py <out.json>"""
import json, os, pathlib, platform, sys, tempfile, threading, time
ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests/security")]
from test_sec_linux_namespaces import contained
from forge.artifacts import FileArtifactStore
from forge.contracts.config import SandboxConfig
from forge.contracts.types import SandboxRequest
from forge.sandbox import PlaywrightSandbox, _isolation, _netns

REQ = dict(code="document.querySelector('canvas').getContext('2d').fillRect(0,0,9,9)", width=512, height=512, timeout_s=8)
res = {"system": platform.platform(), "distribution": platform.freedesktop_os_release().get("PRETTY_NAME"), "machine": platform.machine(),
       "python": platform.python_version(), "mechanism": _isolation.MECHANISM, "problem": _netns.problem()}


def without_container():
    """The same browser with the same switches and its native sandbox, started without FORGE's container: what Chromium does by itself."""
    from playwright.sync_api import sync_playwright
    from forge.sandbox._playwright import find_browser
    from forge.sandbox._worker import CHROMIUM_ARGS
    exe, out = find_browser(), []
    with sync_playwright() as pw, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        opts = _isolation.launch_options(exe, "", 9, CHROMIUM_ARGS, headless=True)
        args = [x for x in opts["args"][5:] if not x.startswith("--user-data-dir")] + ["--user-data-dir=" + profile]
        browser = pw.chromium.launch(executable_path=exe, args=args, ignore_default_args=True)
        page = browser.new_page()
        page.set_content("<canvas></canvas>")
        time.sleep(0.5)
        host = _netns.inspect_process(os.getpid())
        for pid, (_, name) in sorted(_netns.processes().items()):
            try:
                if os.path.samefile("/proc/%d/exe" % pid, exe):
                    i = _netns.inspect_process(pid)
                    out.append({"type": i["type"], "own_user_namespace": i["user"] != host["user"], "own_network": i["net"] != host["net"],
                                "capabilities": i["capabilities"], "seccomp_filters": i["seccomp_filters"] - host["seccomp_filters"]})
            except OSError:
                pass
        browser.close()
    return sorted(out, key=lambda i: i["type"])


res["chromium_without_container"] = without_container()
with tempfile.TemporaryDirectory() as d, PlaywrightSandbox(SandboxConfig(), artifacts=FileArtifactStore(d)) as sb:
    r = sb.execute(SandboxRequest(**REQ))
    if not r.ok:
        sys.exit(str(r.error))
    res["chromium"], res["cold_start_s"] = sb.worker_info["browser_version"], [round(sb.last_start_s, 3)]
    t = threading.Thread(target=lambda: sb.execute(SandboxRequest(**REQ, settle_ms=2500)))
    t.start(); time.sleep(1.2)
    pids = sb.worker_job_pids()
    first, others = contained(pids)
    names = {}
    def short(v):                              # inode numbers mean nothing later: number the namespaces in order of appearance
        return names.setdefault(v, "%s-%d" % (v.split(":")[0], sum(n.startswith(v.split(":")[0] + "-") for n in names.values())))
    for k in ("net", "user", "pid", "mnt"):
        short(_netns._ns(sb.worker_pid, k))        # number 0 is the host's
    res["note"] = "namespace number 0 of each kind is the host's"
    res["processes"] = [dict({k: ([short(x) for x in v] if isinstance(v, list) else short(v) if isinstance(v, str) and ":[" in v else v)
                              for k, v in i.items()}, type="(first process)" if p in first else i["type"])
                        for p, i in sorted({**first, **others}.items())]
    res["outside"] = sorted(n for p, (_, n) in _netns.processes().items() if p in pids and p not in first and p not in others)
    t.join()
    warm = [sb.execute(SandboxRequest(**REQ, settle_ms=0)) for _ in range(20)]
    res["warm_request_s"] = [round(x.duration_s, 4) for x in warm]
    res["peak_rss_sum_bytes"] = warm[-1].resource_usage.peak_memory_bytes
    for _ in range(5):
        sb._drop_worker(sb._holder[0], kill=False)
        res["cold_start_s"].append(round(sb.warm(), 3))
print(json.dumps(res, indent=1))
pathlib.Path(sys.argv[1]).write_text(json.dumps(res, indent=1) + "\n", encoding="utf-8")
