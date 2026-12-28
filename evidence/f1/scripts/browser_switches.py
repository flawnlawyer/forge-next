"""Which Chromium switches stop the escapes WITHOUT the container: browser_switches.py <shard i/n>"""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import sys, os, json, tempfile, socket, threading, time
sys.path.insert(0,str(ROOT / "tests/security")); sys.path.insert(0,str(ROOT / "src"))
from net_vectors import VECTORS, DRAW, Listeners
from playwright.sync_api import sync_playwright
from forge.sandbox._worker import CHROMIUM_ARGS
from forge.sandbox._harness import build_harness, CSP
from forge.contracts.types import SandboxRequest
NAMES=["speculation_prerender","speculation_prefetch","webrtc_frame_turn_tcp","webrtc_frame_turns_tls","webrtc_frame_turn_tcp_ipv6","webrtc_srcdoc_turn_tcp","webrtc_frame_stun_udp"]
trip=[]; ts=socket.socket(); ts.bind(("127.0.0.1",0)); ts.listen(20)
def go():
    while True:
        c,_=ts.accept(); trip.append(1); c.close()
threading.Thread(target=go,daemon=True).start()
PX=["--proxy-server=http://127.0.0.1:%d"%ts.getsockname()[1],"--proxy-bypass-list=<-loopback>"]
POL=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]; POL2=["--webrtc-ip-handling-policy=disable_non_proxied_udp"]
F=lambda x:["--disable-features=Translate,MediaRouter,OptimizationHints,"+x]
C={"none":([],0,0),"proxy":(PX,0,0),"proxy+policy":(PX+POL,0,0),"proxy+policy2":(PX+POL2,0,0),"csp webrtc":([],1,0),
"feat Prerender2":(F("Prerender2,PrefetchProxy,SpeculationRulesPrefetchFuture"),0,0),"blink SpeculationRules":(["--disable-blink-features=SpeculationRules"],0,0),"init script":([],0,1)}
INIT="""(()=>{for(const n of ['RTCPeerConnection','webkitRTCPeerConnection'])Object.defineProperty(window,n,{value:function(){throw new DOMException('off')},writable:false,configurable:false})})()"""
which=sys.argv[1].split("/"); items=[c for j,c in enumerate(C.items()) if j%int(which[1])==int(which[0])]
with sync_playwright() as pw, Listeners() as L:
    for cn,(fl,csp,ini) in items:
        b=pw.chromium.launch(args=CHROMIUM_ARGS+fl,chromium_sandbox=True); row={}
        for n in NAMES:
            ctx=b.new_context(offline=True,service_workers="block"); ctx.route("**/*",lambda r:r.abort())
            if ini: ctx.add_init_script(INIT)
            pg=ctx.new_page(); errs=[]; pg.on("pageerror",lambda e:errs.append(str(e)[:30])); trip.clear()
            h=build_harness(SandboxRequest(code="",width=100,height=100))
            if csp: h=h.replace(CSP,CSP+"; webrtc 'block'")
            pg.set_content(h); L.take(0)
            pg.evaluate("(c)=>window.__forgeRun(c)",L.fill(VECTORS[n])); pg.wait_for_timeout(900)
            row[n]="%s%s%s"%(",".join(L.take(.1)) or "-"," TRIP%d"%len(trip) if trip else "", " err" if errs else ""); ctx.close()
        print(cn,"\n   "+" | ".join("%s=%s"%(k.replace("webrtc_frame_","").replace("speculation_","sp_"),v) for k,v in row.items())); b.close()
