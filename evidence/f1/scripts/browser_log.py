"""Do attempts that FORGE does not report reach Chromium's network stack at all? Run through in_session.py: browser_log.py <out.json>

Source: Chromium's own network log (--log-net-log), written by the browser and network processes, read after the browser closed.
Controls: the worker's start probe must be in every log; ``no_offline`` repeats a vector without FORGE's offline mode and interception."""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import json, os, sys, time; sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests/security")]
from net_vectors import VECTORS, DRAW, Listeners
from forge.sandbox import _isolation as I, _session, _worker as W
from forge.sandbox._harness import build_harness
from forge.contracts.types import SandboxRequest
class O:
    def send(self, o): pass
real, log = I.launch_options, [""]
def lo(exe, udd, *a, **k):
    o = real(exe, udd, *a, **k); log[0] = os.path.join(udd, "net.json"); o["args"] += ["--log-net-log=" + log[0]]; return o
I.launch_options = lo; station = _session.create_window_station(); R = {}
def events(targets):
    text = open(log[0], encoding="utf-8", errors="replace").read()
    try: d = json.loads(text)
    except ValueError: d = json.loads(text.rstrip().rstrip(",") + "]}")
    T = {v: k for k, v in d["constants"]["logEventTypes"].items()}; out = [{}, {}]
    for e in d["events"]:
        p = json.dumps(e.get("params", {}))
        for i, t in enumerate(targets):
            if any(x in p for x in t): out[i][T[e["type"]]] = out[i].get(T[e["type"]], 0) + 1
    return out + [len(d["events"])]
NAMES = ["preconnect", "dns_prefetch", "prerender_link", "service_worker", "webtransport_frame", "speculation_prefetch", "speculation_prerender", "fetch_frame", "navigation"]
with Listeners() as L:
    tg = [":%d" % L.t4, ":%d" % L.t6, str(L.u4), "example"]
    for name in NAMES:
        for mode in ("forge", "no_offline"):
            w = W.Worker(O()); w.station = station; w.start(); trip = ["127.0.0.1:%d/" % w.tripwire.port]; code = DRAW + L.fill(VECTORS[name]); req = SandboxRequest(code=code, width=100, height=100, timeout_s=6, settle_ms=900, checks=["1"])
            if mode == "forge": rep = w.execute(1, req)["result"]["blocked_requests"]
            else:
                c = w.browser.new_context(bypass_csp=True); p = c.new_page(); p.set_content(build_harness(req).replace("default-src 'none'", "default-src *")); rep = None
                try: p.evaluate("(c) => window.__forgeRun(c)", code); p.wait_for_timeout(900)
                except Exception as e: rep = str(e)[:80]
            w._close_browser(); time.sleep(0.3); a, b, n = events([tg, trip]); w.stop()
            R.setdefault(name, {})[mode] = {"reported": rep and (rep if isinstance(rep, str) else [x[:80] for x in rep[:2]]), "log_events": n, "target_events": a, "probe_events": sum(b.values()), "tripwire_hits": w.tripwire.hits}
            print(name, mode, R[name][mode], flush=True)
    R["listener_hits"] = L.take()
json.dump(R, open(sys.argv[1], "w"), indent=1)
