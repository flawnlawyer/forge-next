"""Can a single outgoing UDP packet leave the container, even if no answer comes back? udp_one_way.py <out.json>

A native program sends ONE raw DNS question for a new random name to a public resolver and does not wait for an answer. Two seconds later the
observer, outside the container, asks the same resolver. A remaining lifetime clearly below the full one means that the question arrived.
Public resolvers have several caches, so the control tells how often an arrived packet is noticed."""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import json, os, socket, struct, subprocess, sys, time, uuid; from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, str(ROOT / "src")); from forge.sandbox import _appcontainer as ac
ps = os.path.join(os.environ["SystemRoot"], r"System32\WindowsPowerShell\v1.0\powershell.exe")
def query(name): return struct.pack(">HHHHHH", 0x1234, 0x100, 1, 0, 0, 0) + b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0\0\1\0\1"
def ttl(name, server):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(3)
    try:
        s.sendto(query(name), (server, 53)); d = s.recv(1500); n = struct.unpack(">H", d[6:8])[0]
        return struct.unpack(">I", d[len(query(name)) + 6:len(query(name)) + 10])[0] if n else None
    except OSError: return None
    finally: s.close()
def one(a):
    where, pre, server, k = a; name = "%s.192-0-2-7.sslip.io" % uuid.uuid4().hex[:12]
    cmd = "$b=[Convert]::FromBase64String('%s');$u=New-Object Net.Sockets.UdpClient;try{'sent '+$u.Send($b,$b.Length,'%s',53)}catch{'error '+$_.Exception.InnerException.NativeErrorCode}" % (__import__("base64").b64encode(query(name)).decode(), server)
    r = subprocess.run(pre + [ps, "-NoProfile", "-c", cmd], capture_output=True, text=True, timeout=40).stdout.strip(); time.sleep(4)
    return {"where": where, "server": server, "program_says": r, "ttl": [ttl(name, server) for _ in range(6)]}
C = [sys.executable, "-I", ac.__file__, "--launch", "forge.sandbox.1.probe"]
fresh = {s: max(x for x in (ttl("%s.192-0-2-7.sslip.io" % uuid.uuid4().hex[:12], s) for _ in range(5)) if x) for s in ("1.1.1.1", "8.8.8.8")}
with ThreadPoolExecutor(4) as ex: R = list(ex.map(one, [(w, p, s, k) for k in range(6) for w, p in (("control", []), ("container", C)) for s in fresh]))
S = {}
for r in R:
    r["arrived"] = any(t is not None and t <= fresh[r["server"]] - 3 for t in r["ttl"]); x = S.setdefault(r["where"] + " " + r["server"], [0, 0, set()]); x[0] += r["arrived"]; x[1] += 1; x[2].add(r["program_says"])
S = {k: "%d of %d noticed; program: %s" % (a, b, sorted(c)) for k, (a, b, c) in S.items()}
json.dump({"full_ttl": fresh, "summary": S, "rows": R}, open(sys.argv[1], "w"), indent=1); print(fresh, json.dumps(S, indent=1))
