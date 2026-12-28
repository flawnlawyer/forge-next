"""Cold start and warm request times of one source tree: overhead.py <src root> <out.json>"""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import sys,tempfile,time,json,hashlib; src,out=sys.argv[1:3]; sys.path.insert(0,src)
import forge.artifacts as A
from forge.sandbox import PlaywrightSandbox
from forge.sandbox._measure import DRAW
from forge.contracts.config import SandboxConfig
from forge.contracts.types import SandboxRequest
R={"cold":[],"warm":[],"cpu":[],"peak":[],"png":[]}
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
    st=A.FileArtifactStore(d)
    for _ in range(2):
        with PlaywrightSandbox(SandboxConfig(),artifacts=st) as sb:
            R["cold"].append(sb.warm())
            for i in range(13):
                t=time.perf_counter(); r=sb.execute(SandboxRequest(code=DRAW,settle_ms=0,seed=i,checks=["__forge.colorFraction('#ffffff') < 1"])); dt=time.perf_counter()-t
                assert r.ok,r.error
                if i>=1: R["warm"].append(dt); R["cpu"].append(r.resource_usage.cpu_s); R["png"].append(r.screenshot.id)
            R["peak"].append(r.resource_usage.peak_memory_bytes)
json.dump(R,open(out,"w"))
