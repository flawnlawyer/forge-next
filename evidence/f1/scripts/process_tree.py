"""Token of every process below a sandbox while it works, crashes and restarts: process_tree.py <out.json>  (polled every 5 ms from outside)"""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import collections, json, sys, tempfile, threading, time; sys.path.insert(0, str(ROOT / "src"))
import psutil, forge.artifacts as A
from forge.sandbox import PlaywrightSandbox, _appcontainer as ac, _isolation as I
from forge.contracts.config import SandboxConfig
from forge.contracts.types import SandboxRequest
seen, stage, stop, first = {}, ["start"], [], {}
KEYS = ("app_container", "capabilities", "sid", "restricted", "integrity", "type")
def watch(sb):
    while not stop:
        for p in sb.worker_job_pids():
            try: i = ac.inspect_process(p); n = psutil.Process(p).name(); born = psutil.Process(p).create_time()
            except (OSError, psutil.Error): continue
            k = (p, born); first.setdefault(k, i["integrity"]); seen[k] = dict({x: i[x] for x in KEYS}, name=n, stage=seen.get(k, {}).get("stage", stage[0]))
        time.sleep(0.005)
def req(code="1", **k): return SandboxRequest(code=code, width=50, height=50, settle_ms=k.pop("settle", 300), timeout_s=6, checks=[])
out = []
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d, PlaywrightSandbox(SandboxConfig(), artifacts=A.FileArtifactStore(d)) as sb:
    threading.Thread(target=watch, args=(sb,), daemon=True).start()
    def go(name, code="1", during=None, **k):
        stage[0] = name; t = threading.Timer(1.0, during) if during else None; t and t.start(); r = sb.execute(req(code, **k)); t and t.join()
        n = (r.resource_usage.limits_applied or {}).get("network", {}); out.append({"stage": name, "ok": r.ok, "error": (r.error or {}).get("message"), "isolation": n.get("isolation"), "verified": n.get("verified"), "worker": sb.worker_pid}); print(out[-1])
    def kill(kind):
        def f():
            for (p, b), v in list(seen.items()):
                if v["type"] == kind and "headless" in v["name"] and psutil.pid_exists(p) and p in sb.worker_job_pids(): psutil.Process(p).kill()
        return f
    for i in range(3): go("normal")
    go("many frames", "for(let i=0;i<20;i++){const f=document.createElement('iframe');document.body.appendChild(f)}")
    go("out of memory", "const a=[];for(;;)a.push(new Array(1e6).fill(Math.random()))")
    go("after out of memory")
    for kind in ("renderer", "gpu-process", "utility", "browser"):
        go("kill " + kind, during=kill(kind), settle=2500); go("after kill " + kind); go("again after kill " + kind)
    stop.append(1); time.sleep(0.1)
B = [dict(v, first_integrity=first[k]) for k, v in seen.items() if "headless" in v["name"]]; O = [v for k, v in seen.items() if "headless" not in v["name"]]
sids = {b["sid"] for b in B}
summary = {"browser processes seen": len(B), "outside the container": sum(not b["app_container"] or b["capabilities"] != 0 for b in B), "container identities": len(sids),
           "by type": {t: {"count": len(x), "restricted": sum(b["restricted"] for b in x), "last integrity seen": dict(collections.Counter(b["integrity"] for b in x))} for t in sorted({b["type"] for b in B}) for x in [[b for b in B if b["type"] == t]]},
           "trusted processes, outside by design": dict(collections.Counter(v["name"] for v in O))}
json.dump({"summary": summary, "requests": out, "browser": B}, open(sys.argv[1], "w"), indent=1); print(json.dumps(summary, indent=1))
