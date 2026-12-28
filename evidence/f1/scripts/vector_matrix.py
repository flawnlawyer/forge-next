"""Network vectors against one source tree: vector_matrix.py <src root> <out.json> <shard i/n>"""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import sys, os, json, tempfile, time
src,out,shard=sys.argv[1:4]; i,n=map(int,shard.split("/")); flags=sys.argv[4:]
sys.path.insert(0,src); sys.path.insert(0,str(ROOT / "tests/security"))
from net_vectors import VECTORS, DRAW, Listeners
import forge.artifacts as A
from forge.sandbox import PlaywrightSandbox
from forge.contracts.config import SandboxConfig
from forge.contracts.types import SandboxRequest
res={}
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d, Listeners() as L, PlaywrightSandbox(SandboxConfig(),artifacts=A.FileArtifactStore(d)) as sb:
    for k,(name,code) in enumerate(VECTORS.items()):
        if k%n!=i: continue
        r=sb.execute(SandboxRequest(code=DRAW+L.fill(code),width=100,height=100,timeout_s=6,settle_ms=1200,checks=["__forge.pixel(5,5)[0]===255"]))
        res[name]=dict(hits=L.take(),ok=r.ok,check=[c.passed for c in r.checks],blocked=[b[:110] for b in r.blocked_requests[:3]],errors=[e[:120] for e in r.page_errors[:2]],error=(r.error or {}).get("message"),net=(r.resource_usage.limits_applied or {}).get("network"))
json.dump(res,open(out,"w"),indent=1)
