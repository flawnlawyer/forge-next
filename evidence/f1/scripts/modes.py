"""Concurrency, fresh browsers, other browser channels: modes.py concurrent|fresh|msedge|chrome|headed"""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import sys,tempfile,time,json,threading; sys.path[:0]=[str(ROOT / "src"),str(ROOT / "tests/security")]
import forge.artifacts as A
from net_vectors import *
from forge.sandbox import PlaywrightSandbox
from forge.contracts.config import SandboxConfig
from forge.contracts.types import SandboxRequest
from forge.contracts.errors import ForgeError
V=["speculation_prerender","webrtc_frame_turn_tcp","webrtc_frame_turn_tcp_ipv6","fetch_frame"]
def go(sb,L,names,out):
    for n in names:
        try:
            r=sb.execute(SandboxRequest(code=DRAW+L.fill(VECTORS[n]),width=100,height=100,settle_ms=600,checks=["__forge.pixel(5,5)[0]===255"]))
            net=r.resource_usage.limits_applied["network"]; out.append((n,r.ok,r.checks[0].passed,net["isolation"],net["attempts"]))
        except ForgeError as e: out.append((n,"RAISED",e.message[:200],str(e.details)[:300])); return
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d, Listeners() as L:
    st=A.FileArtifactStore(d); mode=sys.argv[1]
    if mode=="concurrent":
        sbs=[PlaywrightSandbox(SandboxConfig(),artifacts=st) for _ in range(3)]; outs=[[] for _ in sbs]
        ts=[threading.Thread(target=go,args=(s,L,V*2,o)) for s,o in zip(sbs,outs)]; [t.start() for t in ts]; [t.join(60) for t in ts]
        flat=[x for o in outs for x in o]; print("concurrent: 3 sandboxes",len(flat),"requests; ok",sum(x[1] is True for x in flat),"enforced",sum(x[3]=="enforced" for x in flat),"blocked",sum(x[4]=="blocked" for x in flat if len(x)>4),"hits",L.take())
        print([x for x in flat if x[1] is not True][:3])
        [s.close() for s in sbs]
    else:
        cfg={"msedge":SandboxConfig(browser_channel="msedge"),"chrome":SandboxConfig(browser_channel="chrome"),"headed":SandboxConfig(headless=False),"fresh":SandboxConfig(reuse_browser=False)}[mode]
        with PlaywrightSandbox(cfg,artifacts=st) as sb:
            o=[]; t=time.time(); go(sb,L,V,o); print(mode,round(time.time()-t,1),"s",sb.worker_info.get("browser_version"),o,"hits",L.take())
