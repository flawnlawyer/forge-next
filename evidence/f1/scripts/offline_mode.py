"""Does Chromium's offline mode stop the six escaping vectors? offline_mode.py <out.json>. No container, no FORGE worker."""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import importlib.metadata, json, sys, time
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests/security")]
from playwright.sync_api import sync_playwright
from net_vectors import DRAW, VECTORS, Listeners
from forge.contracts.types import SandboxRequest
from forge.sandbox._harness import build_harness
from forge.sandbox._worker import CHROMIUM_ARGS
NAMES = ["speculation_prerender", "speculation_prefetch", "webrtc_frame_turn_tcp", "webrtc_frame_turns_tls",
         "webrtc_frame_turn_tcp_ipv6", "webrtc_srcdoc_turn_tcp"]
page_of = build_harness(SandboxRequest(code=DRAW, width=100, height=100, timeout_s=6, checks=[], settle_ms=700))
with Listeners() as net, sync_playwright() as pw:
    b = pw.chromium.launch(args=CHROMIUM_ARGS, chromium_sandbox=True)
    res = {"playwright": importlib.metadata.version("playwright"), "chromium": b.version, "connections": []}
    for offline in (True, False):
        for intercept in (True, False):
            hits = {}
            for name in NAMES:
                c = b.new_context(offline=offline, service_workers="block")
                if intercept:
                    c.route("**/*", lambda r: r.abort())
                p = c.new_page(); p.set_content(page_of); net.take(0)
                p.evaluate("(c) => window.__forgeRun(c)", net.fill(VECTORS[name]))
                end = time.monotonic() + 3
                while not net.hits and time.monotonic() < end:
                    p.wait_for_timeout(50)
                hits[name] = net.take(0); c.close()
            res["connections"].append({"offline": offline, "interception": intercept, "vectors": hits})
    b.close()
json.dump(res, open(sys.argv[1], "w"), indent=1)
