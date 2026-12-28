"""The container with native Windows programs; control = same command outside it. Contacts example.com, 1.1.1.1 and others.
os_boundary.py <out.json>"""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import sys, os, socket, subprocess, json, uuid, tempfile
sys.path[:0]=[str(ROOT / "src"),str(ROOT / "tests/security")]
from concurrent.futures import ThreadPoolExecutor
from net_vectors import Listeners
from forge.sandbox import _appcontainer as ac
s32=os.path.join(os.environ["SystemRoot"],"System32"); curl=s32+"\\curl.exe"; ps=s32+"\\WindowsPowerShell\\v1.0\\powershell.exe"
C=[sys.executable,"-I",ac.__file__,"--launch","forge.sandbox.1.probe"]; out={}
def run(a,t=40):
    try: r=subprocess.run(a,capture_output=True,text=True,timeout=t); return r.returncode,(r.stdout+" "+r.stderr).strip()[-260:]
    except subprocess.TimeoutExpired: return "timeout",""
with Listeners() as L, tempfile.TemporaryDirectory() as d:
    secret=os.path.join(d,"s.txt"); open(secret,"w").write("SECRET")
    home=os.path.join(os.path.expanduser("~"),"forge-f1-probe-%s.txt"%uuid.uuid4().hex[:6])
    W=["-sS","-g","-m","6","-o","NUL","-w","%{http_code}"]
    T={"http ipv4 external":[curl]+W+["http://1.1.1.1/"],"http ipv6 external":[curl]+W+["http://[2606:4700:4700::1111]/"],
     "https by name":[curl]+W+["https://example.com/"],"https by ip":[curl]+W+["-k","https://1.1.1.1/"],"redirect":[curl]+W+["-L","http://github.com/"],
     "udp":[ps,"-NoProfile","-c","$u=New-Object Net.Sockets.UdpClient;[void]$u.Send([byte[]](1,2),2,'127.0.0.1',%d);'sent'"%L.u4],
     "child process":[ps,"-NoProfile","-c","& '%s' -s -m 4 -o NUL http://127.0.0.1:%d/; 'child exit '+$LASTEXITCODE"%(curl,L.t4)],
     "read user file":[curl,"-sS","file:///"+secret.replace("\\","/")],
     "write user profile":[curl,"-sS","-o",home,"file:///C:/Windows/win.ini"]}
    for lab,pre in (("control",[]),("container",C)):
        L.take(0)
        with ThreadPoolExecutor(5) as ex: rs=dict(zip(T,ex.map(run,[pre+v for v in T.values()])))
        out[lab]={k:{"exit":v[0],"text":v[1]} for k,v in rs.items()}; out[lab]["listener"]=sorted(L.take())
        out[lab]["profile file created"]=os.path.exists(home)
        if os.path.exists(home): os.remove(home)
# DNS: names not in the resolver cache; does the Windows DNS client show a lookup?
def cached(n): return run([ps,"-NoProfile","-c","@(Get-DnsClientCache | ? {$_.Entry -eq '%s'}).Count"%n])[1]
for lab,pre,n in (("control",[],"www.rfc-editor.org"),("container",C,"www.ietf.org")):
    b=cached(n); r=run(pre+[curl,"-sS","-m","6","-o","NUL","-w","%{http_code}","http://"+n+"/"]); out[lab]["dns"]={"name":n,"cache before":b,"result":r,"cache after":cached(n)}
json.dump(out,open(sys.argv[1],"w"),indent=1)
for l in out:
    for k,v in out[l].items(): print(l,"|",k,"|",v if not isinstance(v,dict) else " ".join(str(x) for x in v.values())[:190].replace("\n"," "))
