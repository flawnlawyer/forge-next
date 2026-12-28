"""Chromium name resolution from its own network log; no container, no proxy, so the rule is measured alone.
name_resolution.py <temp log> <out.json>"""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import sys,os,json,collections,uuid; sys.path[:0]=[str(ROOT / "src")]
from playwright.sync_api import sync_playwright
from forge.sandbox._worker import CHROMIUM_ARGS
from forge.sandbox._isolation import NO_NAMES
out={}
with sync_playwright() as pw:
    for lab,x in (("without rule",[]),("with rule",["--host-resolver-rules="+NO_NAMES])):
        f=sys.argv[1]; b=pw.chromium.launch(args=CHROMIUM_ARGS+x+["--log-net-log="+f]); pg=b.new_page(); u=uuid.uuid4().hex[:8]
        errs={}
        for kind,js in {"navigation":None,"dns-prefetch":"l=>{const e=document.createElement('link');e.rel='dns-prefetch';e.href='http://'+l+'/';document.head.appendChild(e)}",
          "webrtc":"l=>{const p=new RTCPeerConnection({iceServers:[{urls:'stun:'+l}]});p.createDataChannel('x');p.createOffer().then(o=>p.setLocalDescription(o))}"}.items():
            h="%s-%s.example.com"%(kind,u)
            if js: pg=b.new_page(); pg.set_content("<p>"); pg.evaluate(js,h); pg.wait_for_timeout(1500)
            else:
                try: pg.goto("http://"+h+"/",timeout=5000)
                except Exception as e: errs[kind]=str(e).split("\n")[0][11:60]
        b.close(); d=json.load(open(f)); T={v:k for k,v in d["constants"]["logEventTypes"].items()}
        asked=collections.defaultdict(set); src={}
        for e in d["events"]:
            t=T[e["type"]]; p=json.dumps(e.get("params",{}))
            for k in ("navigation","dns-prefetch","webrtc"):
                if k+"-"+u in p and ("RESOLVER" in t or "DNS" in t): asked[k].add(t)
        tot=collections.Counter(T[e["type"]] for e in d["events"] if any(w in T[e["type"]] for w in("RESOLVER_SYSTEM_TASK","DNS_TASK","DNS_TRANSACTION","MANAGER_JOB")))
        out[lab]={"lookups":dict(tot),"events by name":{k:sorted(v) for k,v in asked.items()},"errors":errs}; print(lab,out[lab])
json.dump(out,open(sys.argv[2],"w"),indent=1); os.remove(sys.argv[1])
