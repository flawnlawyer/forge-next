"""Page code against external hosts. Run through in_session.py: external_egress.py <out.json> <open|container|forge>

open       control: native sandbox, no container, no proxy, no interception, no CSP
container  the same browser and page inside the container, with FORGE's proxy, name rule and interception REMOVED: only Windows is in the way
forge      the real sandbox worker
Observers outside the page: Chromium's network log (operating-system error of each connect) and the Windows TCP table, polled for browser processes."""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import collections, json, os, sys, threading, time; sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests/security")]
import psutil
from forge.sandbox import _isolation as I, _session, _worker as W
from forge.contracts.types import SandboxRequest
out, mode = sys.argv[1:3]
T = {"http_ipv4": "fetch('http://1.1.1.1/',{mode:'no-cors'})", "http_ipv6": "fetch('http://[2606:4700:4700::1111]/',{mode:'no-cors'})",
     "https_name": "fetch('https://example.com/',{mode:'no-cors'})", "image_name": "new Promise((a,b)=>{const i=new Image();i.onload=()=>a('loaded');i.onerror=()=>b('error');i.src='https://www.wikipedia.org/static/favicon/wikipedia.ico?'+Math.random()})",
     "websocket": "new Promise((a,b)=>{const s=new WebSocket('wss://ws.postman-echo.com/raw');s.onopen=()=>a('open');s.onerror=()=>b('error')})",
     "stun_udp": "ICE({urls:'stun:stun.cloudflare.com:3478'})", "stun_udp_ip": "ICE({urls:'stun:162.159.207.0:3478'})",
     "turn_tcp": "ICE({urls:'turn:1.1.1.1:80?transport=tcp',username:'u',credential:'p'})", "turn_tls": "ICE({urls:'turns:turn.cloudflare.com:443?transport=tcp',username:'u',credential:'p'})"}
PRE = """const ICE=s=>new Promise((a,b)=>{const p=new RTCPeerConnection({iceServers:[s]}),r=[];p.createDataChannel('x');p.onicecandidate=e=>{if(e.candidate)r.push(e.candidate.type);else r.includes('srflx')?a('srflx'):b('no public candidate')};p.onicecandidateerror=e=>r.push('err'+e.errorCode);p.createOffer().then(o=>p.setLocalDescription(o));setTimeout(()=>b('timeout '+r),5000)});"""
class O:
    def send(self, o): pass
real, log, seen, stop = I.launch_options, [""], collections.Counter(), []
def lo(exe, udd, *a, **k):
    o = real(exe, udd, *a, **k); log[0] = os.path.join(udd, "net.json")
    if mode != "forge":
        o["args"] = [x for x in o["args"] if not x.startswith(("--proxy", "--host-resolver", "--force-webrtc"))]
    if mode == "open": o = dict(o, executable_path=sys.executable, args=o["args"])
    o["args"] += ["--log-net-log=" + log[0]]; return o
def watch():
    while not stop:
        for p in psutil.process_iter(["name"]):
            if "headless" in (p.info["name"] or ""):
                try:
                    for c in p.net_connections("tcp"):
                        if c.raddr and c.raddr.ip not in ("127.0.0.1", "::1"): seen["%s:%d %s" % (c.raddr.ip, c.raddr.port, c.status)] += 1
                except psutil.Error: pass
        time.sleep(0.01)
threading.Thread(target=watch, daemon=True).start()
R = {}
def run(page):
    page.goto("about:blank"); page.set_content("<p>")
    for n, js in T.items(): 
        R[n] = page.evaluate("async()=>{%s try{const r=await Promise.race([%s,new Promise((a,b)=>setTimeout(()=>b('timeout'),7000))]);return ['CONNECTED',String(r.type||r)]}catch(e){return ['failed',String(e)]}}" % (PRE, js))
if mode == "open":
    from playwright.sync_api import sync_playwright
    from forge.sandbox._playwright import find_browser
    import tempfile; log[0] = os.path.join(tempfile.mkdtemp(), "net.json")
    with sync_playwright() as pw: b = pw.chromium.launch(args=W.CHROMIUM_ARGS + ["--log-net-log=" + log[0]], chromium_sandbox=True); run(b.new_page()); b.close()
else:
    I.launch_options = lo
    if mode == "container": W.Worker._probe = lambda s: s.network.update(isolation="enforced", n=I.verify_browser(s.exe))
    w = W.Worker(O()); w.start()
    if mode == "container": run(w.browser.new_context(bypass_csp=True).new_page())
    else:
        for n, js in T.items():
            if n == "websocket": R[n] = ["not run here: S1, a blocked WebSocket hangs the request; covered by test_websocket_reaches_nothing"]; continue
            code = "const f=document.createElement('iframe');document.body.appendChild(f);window.R='pending';(async()=>{const {fetch,Image,WebSocket,RTCPeerConnection}=f.contentWindow;%s try{window.R='CONNECTED '+await %s}catch(e){window.R='failed '+e}console.log('RESULT '+window.R)})()" % (PRE, js)
            r = w.execute(1, SandboxRequest(code=code, width=50, height=50, timeout_s=6, settle_ms=1500, checks=[]))["result"]
            R[n] = [next((c for c in r["console"] if "RESULT" in c), "no result")[:120], "reported" if r["blocked_requests"] else "NOT REPORTED", r["network"]["isolation"]]
    w._close_browser()
stop.append(1); time.sleep(0.4)
text = open(log[0], encoding="utf-8", errors="replace").read()
try: d = json.loads(text)
except ValueError: d = json.loads(text.rstrip().rstrip(",") + "]}")
N = {v: k for k, v in d["constants"]["logEventTypes"].items()}; E = {v: k for k, v in d["constants"]["netError"].items()}; ev = collections.Counter()
for e in d["events"]:
    p = e.get("params", {}); t = N[e["type"]]
    if t in ("TCP_CONNECT_ATTEMPT", "UDP_CONNECT", "UDP_SEND_ERROR", "UDP_BYTES_SENT", "HOST_RESOLVER_SYSTEM_TASK", "HOST_RESOLVER_MANAGER_JOB", "SOCKET_ERROR", "TCP_CONNECT") and (p.get("net_error") or p.get("os_error") or p.get("address") or t == "UDP_BYTES_SENT"):
        ev[" ".join(str(x) for x in (t, p.get("address", ""), E.get(p.get("net_error"), p.get("net_error", "")), "os_error=%s" % p["os_error"] if "os_error" in p else ""))] += 1
json.dump({"mode": mode, "page_result": R, "tcp_table": dict(seen), "network_log": dict(ev)}, open(out, "w"), indent=1)
print(json.dumps({"mode": mode, "page_result": R, "tcp_table": dict(seen), "network_log": dict(ev.most_common(25))}, indent=0))
