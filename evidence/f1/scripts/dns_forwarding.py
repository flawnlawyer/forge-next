"""Does Windows forward a DNS lookup made inside the container? dns_forwarding.py <out.json>

Observer: DnsQuery with DNS_QUERY_NO_WIRE_QUERY answers only from the resolver cache. Names are random and new, under a public
wildcard domain (sslip.io), so a cached answer means that the lookup left the computer. Control: the same program outside."""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import ctypes, json, os, subprocess, sys, uuid; sys.path.insert(0, str(ROOT / "src"))
from forge.sandbox import _appcontainer as ac
s32 = os.path.join(os.environ["SystemRoot"], "System32"); ps = s32 + "\\WindowsPowerShell\\v1.0\\powershell.exe"
D = ctypes.WinDLL("dnsapi"); D.DnsQuery_W.argtypes = [ctypes.c_wchar_p, ctypes.c_uint16, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
def cache(n): p = ctypes.c_void_p(); return D.DnsQuery_W(n, 1, 0x10, None, ctypes.byref(p), None)      # 0 = answer in cache
P = {"curl (getaddrinfo)": lambda n: [s32 + "\\curl.exe", "-sS", "-m", "5", "-o", "NUL", "http://%s/" % n],
     "ping": lambda n: [s32 + "\\ping.exe", "-n", "1", "-w", "200", n],
     "DnsQuery (Resolve-DnsName)": lambda n: [ps, "-NoProfile", "-c", "try{(Resolve-DnsName %s -Type A -EA Stop).IPAddress}catch{'native '+$_.Exception.NativeErrorCode+' '+$_.Exception.Message}" % n],
     "nslookup (own UDP)": lambda n: [s32 + "\\nslookup.exe", "-timeout=2", "-retry=1", n]}
from concurrent.futures import ThreadPoolExecutor
def one(a):
    lab, pre, prog, k = a; n = "%s.192-0-2-7.sslip.io" % uuid.uuid4().hex[:12]; before = cache(n)
    try: r = subprocess.run(pre + P[prog](n), capture_output=True, text=True, timeout=40); t = (r.stdout + r.stderr).strip().replace(n, "<name>")[-220:]; code = r.returncode
    except subprocess.TimeoutExpired: t, code = "timeout", None
    return {"where": lab, "program": prog, "run": k, "cache_before": before, "exit": code, "output": t, "got_address": "192.0.2.7" in t, "cache_after": cache(n)}
C = [sys.executable, "-I", ac.__file__, "--launch", "forge.sandbox.1.probe"]
jobs = [(l, p, g, k) for l, p in (("control", []), ("container", C)) for g in P for k in range(3)]
with ThreadPoolExecutor(4) as ex: R = list(ex.map(one, jobs))
json.dump(R, open(sys.argv[1], "w"), indent=1)
for l in ("control", "container"):
    for g in P: x = [r for r in R if r["where"] == l and r["program"] == g]; print(l, "|", g, "| before", [r["cache_before"] for r in x], "after", [r["cache_after"] for r in x], "address", [r["got_address"] for r in x], "|", x[0]["exit"], x[0]["output"][-130:].replace("\n", " "))
