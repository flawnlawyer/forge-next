"""S1, not F1: a blocked WebSocket hangs the worker: websocket_hang.py <src root> close|noclose"""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import sys,time,tempfile,faulthandler; src,mode=sys.argv[1:3]
sys.path[:0]=[src,str(ROOT / "tests/security")]
from net_vectors import *
from forge.sandbox._worker import Worker
from forge.contracts.types import SandboxRequest
class O:
    def send(s,o): pass
import playwright.sync_api as P
if mode=="noclose": P.WebSocketRoute.close=lambda self,**k:None
code={"delayed":"setTimeout(function(){"+WEBSOCKET+"},50);"}.get(mode,WEBSOCKET)
with Listeners() as L:
    w=Worker(O()); w.start(); faulthandler.dump_traceback_later(9,exit=True)
    t=time.time(); r=w.execute(1,SandboxRequest(code=DRAW+L.fill(code),width=100,height=100,timeout_s=5,settle_ms=400,checks=["1"]))["result"]
    print(mode,"finished in %.2f s"%(time.time()-t),r["ok"],r["error"],r["blocked_requests"],"hits",L.take()); faulthandler.cancel_dump_traceback_later(); w.stop()
