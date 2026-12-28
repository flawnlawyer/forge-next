"""Debug Chromium start-up: log failing system calls and the state at the fatal breakpoint.
trace.py <contained 0|1> <chromium sandbox 0|1> <out.json> [extra chromium switches]"""
import ctypes, json, os, struct, sys, tempfile, time, collections
sys.path.insert(0, "src")
from ctypes import wintypes as w
from forge.sandbox import _appcontainer as ac, _isolation as I
from forge.sandbox._playwright import find_browser
from forge.sandbox._worker import CHROMIUM_ARGS
contained, own, out = sys.argv[1] == "1", sys.argv[2] == "1", sys.argv[3]; extra = sys.argv[4:]
exe = I.container_browser(find_browser())
k = ctypes.WinDLL("kernel32", use_last_error=True); nt = ctypes.WinDLL("ntdll"); dh = ctypes.WinDLL("dbghelp", use_last_error=True)
V = ctypes.c_void_p; Q = ctypes.c_uint64
for f, r, a in ((k.ReadProcessMemory, w.BOOL, [V, V, V, ctypes.c_size_t, V]), (k.WriteProcessMemory, w.BOOL, [V, V, V, ctypes.c_size_t, V]),
                (k.OpenThread, V, [w.DWORD, w.BOOL, w.DWORD]), (k.GetThreadContext, w.BOOL, [V, V]), (k.SetThreadContext, w.BOOL, [V, V]),
                (k.WaitForDebugEvent, w.BOOL, [V, w.DWORD]), (k.ContinueDebugEvent, w.BOOL, [w.DWORD, w.DWORD, w.DWORD]), (k.FlushInstructionCache, w.BOOL, [V, V, ctypes.c_size_t]),
                (k.GetFinalPathNameByHandleW, w.DWORD, [V, w.LPWSTR, w.DWORD, w.DWORD]), (k.GetModuleHandleW, V, [w.LPCWSTR]), (k.TerminateProcess, w.BOOL, [V, w.UINT]),
                (k.CloseHandle, w.BOOL, [V]), (nt.NtQueryInformationThread, ctypes.c_long, [V, ctypes.c_int, V, w.ULONG, V])): f.restype, f.argtypes = r, a
H = None
L = ac._api()
def rd(a, n):
    b = ctypes.create_string_buffer(n); g = ctypes.c_size_t()
    return b.raw[:g.value] if k.ReadProcessMemory(H, a, b, n, ctypes.byref(g)) else b""
def q(a): b = rd(a, 8); return struct.unpack("<Q", b)[0] if len(b) == 8 else 0
class Ctx:                                    # raw 1232-byte CONTEXT, 16-aligned
    def __init__(s): s.b = ctypes.create_string_buffer(1232 + 16); s.p = (ctypes.addressof(s.b) + 15) & ~15; ctypes.memmove(s.p + 0x30, struct.pack("<I", 0x10000B), 4)
    def g(s, o): return Q.from_address(s.p + o).value
    def s_(s, o, v): Q.from_address(s.p + o).value = v
RAX, RCX, RDX, RSP, R8, RIP, R10 = 0x78, 0x80, 0x88, 0x98, 0xB8, 0xF8, 0xC8
u32 = ctypes.WinDLL("user32", use_last_error=True); u32.CreateWindowStationW.restype = V; u32.CreateWindowStationW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, V]
k.DuplicateHandle.argtypes = [V, V, V, V, w.DWORD, w.BOOL, w.DWORD]; k.GetCurrentProcess.restype = V
def give():
    h = u32.CreateWindowStationW(None, 0, 0x2037F, None); t = V(); ok = k.DuplicateHandle(k.GetCurrentProcess(), h, H, ctypes.byref(t), 0, 0, 2); res.setdefault("station_handles_given", 0); res["station_handles_given"] += 1
    return t.value if ok else 0
u32.CreateDesktopW.restype = V; u32.CreateDesktopW.argtypes = [w.LPCWSTR, V, V, w.DWORD, w.DWORD, V]; u32.GetProcessWindowStation.restype = V; u32.SetProcessWindowStation.argtypes = [V]
def give_desktop():
    old = u32.GetProcessWindowStation(); st = u32.CreateWindowStationW(None, 0, 0x2037F, None); u32.SetProcessWindowStation(st)
    d = u32.CreateDesktopW("forge_diag_%d" % os.getpid(), None, None, 0, 0xF01FF, None); u32.SetProcessWindowStation(old); t = V()
    ok = d and k.DuplicateHandle(k.GetCurrentProcess(), d, H, ctypes.byref(t), 0, 0, 2); res["desktop_handles_given"] = res.get("desktop_handles_given", 0) + 1; return t.value if ok else 0
def kids(pid):
    p = I._processes(); r = {}
    todo = [pid]
    while todo:
        x = todo.pop()
        for c, (pp, n) in p.items():
            if pp == x and c not in r and "headless" in n: r[c] = token(c); todo.append(c)
    return r
def token(pid):
    h = L.k.OpenProcess(0x1000, 0, pid); t = V()
    if not h or not L.a.OpenProcessToken(h, 8, ctypes.byref(t)): return {"open": ctypes.get_last_error()}
    lab = ac._token_info(t, 25); sid = struct.unpack_from("<Q", lab)[0]
    L.a.GetTokenInformation(t, 25, (b := ctypes.create_string_buffer(64)), 64, ctypes.byref(w.DWORD())); il = struct.unpack_from("<I", ctypes.string_at(struct.unpack_from("<Q", b.raw)[0] + 8, 4))[0]
    L.a.IsTokenRestricted.argtypes = [V]
    return {"integrity": hex(il), "restricted": bool(L.a.IsTokenRestricted(t)), "app_container": ac._token_info(t, 29)[0] != 0}
mods, bps, log, counts = {}, {}, [], collections.Counter(); done = {}
def exports(path):
    d = open(path, "rb").read(); pe = struct.unpack_from("<I", d, 0x3c)[0]; n, osz = struct.unpack_from("<H", d, pe+6)[0], struct.unpack_from("<H", d, pe+20)[0]
    secs = [struct.unpack_from("<IIII", d, pe+24+osz+i*40+8) for i in range(n)]; f = lambda r: next(r-va+raw for vs, va, rs, raw in secs if va <= r < va+max(vs, rs))
    e = f(struct.unpack_from("<I", d, pe+24+112)[0]); nn = struct.unpack_from("<I", d, e+24)[0]; fa, na, oa = (f(x) for x in struct.unpack_from("<III", d, e+28))
    r = {}
    for i in range(nn):
        nm = f(struct.unpack_from("<I", d, na+4*i)[0]); nm = d[nm:d.index(b"\0", nm)].decode(); r[nm] = struct.unpack_from("<I", d, fa+4*struct.unpack_from("<H", d, oa+2*i)[0])[0]
    return r
SKIP = {"NtContinue", "NtWaitForSingleObject", "NtDelayExecution", "NtRemoveIoCompletionEx", "NtWaitForAlertByThreadId", "NtWaitForWorkViaWorkerFactory"}
def patch(base, path):
    for n, rva in exports(path).items():
        if not n.startswith("Nt") or n in SKIP: continue
        b = rd(base+rva, 24)
        if len(b) == 24 and b[:4] == b"\x4c\x8b\xd1\xb8" and b[18:21] == b"\x0f\x05\xc3":
            k.WriteProcessMemory(H, base+rva+20, b"\xcc", 1, None); bps[base+rva+20] = n
    k.FlushInstructionCache(H, None, 0)
def where(a):
    c = [(b, m) for b, m in mods.items() if b <= a < b + m[1]]
    return "%s+0x%X" % (c[0][1][0], a - c[0][0]) if c else None
def stack(ctx, depth=6000):
    raw = rd(ctx.g(RSP), depth*8); r = []
    for i in range(0, len(raw)-7, 8):
        a = struct.unpack_from("<Q", raw, i)[0]; s = where(a)
        if s and rd(a-5, 1) == b"\xe8" or (s and any(rd(a-j, 1) == b"\xff" for j in (2, 3, 6, 7))): r.append(s)
        if len(r) > 40: break
    return r
def objname(p):                               # OBJECT_ATTRIBUTES -> name
    try:
        us = q(p+16); ln = struct.unpack("<H", rd(us, 2))[0]; return rd(q(us+8), min(ln, 400)).decode("utf-16-le", "replace")
    except Exception: return None
class DE(ctypes.Structure): _fields_ = [("code", w.DWORD), ("pid", w.DWORD), ("tid", w.DWORD), ("pad", w.DWORD), ("u", ctypes.c_ubyte*160)]
def imgsize(b): pe = struct.unpack("<I", rd(b+0x3c, 4))[0]; return struct.unpack("<I", rd(b+pe+24+56, 4))[0]
def path_of(h): b = ctypes.create_unicode_buffer(600); k.GetFinalPathNameByHandleW(h, b, 600, 0); return b.value.replace("\\\\?\\", "")
res = {"contained": contained, "chromium_sandbox": own, "extra": extra, "outcome": "ran for the whole window"}
k.GetProcessId.argtypes=[V]
pidof = k.GetProcessId
def loop(process, _ms):
    global H
    H = process; ev = DE(); t0 = time.time(); seenbp = False
    while time.time() - t0 < 14:
        if time.time() - t0 > 7 and "children" not in res: res["children"] = kids(pidof(process))
        if not k.WaitForDebugEvent(ctypes.byref(ev), 500): continue
        if ev.code == 2: res["threads"] = res.get("threads", 0) + 1
        u = bytes(ev.u); st = 0x10002
        if ev.code in (3, 6):
            fh = struct.unpack_from("<Q", u, 0)[0]; base = struct.unpack_from("<Q", u, 24 if ev.code == 3 else 8)[0]; p = path_of(fh); nm = os.path.basename(p)
            mods[base] = (nm, imgsize(base)); k.CloseHandle(fh)
            if nm.lower() in ("ntdll.dll", "win32u.dll"): patch(base, p)
        elif ev.code == 5:
            res["outcome"] = "exited 0x%X" % struct.unpack_from("<I", u)[0]; k.ContinueDebugEvent(ev.pid, ev.tid, st); break
        elif ev.code == 1:
            code, _, _, addr = struct.unpack_from("<IIQQ", u); th = k.OpenThread(0x1FFFFF, 0, ev.tid); c = Ctx(); k.GetThreadContext(th, c.p)
            if addr in bps:
                n, rax = bps[addr], c.g(RAX); counts[n] += 1
                if n == "NtUserCreateWindowStation" and rax == 0 and os.environ.get("GIVE"): log.append({"call": n, "result": "0x0 -> handle supplied", "failed": True, "from": []}); rax = give(); c.s_(RAX, rax)
                if n == "NtUserCreateDesktopEx" and rax == 0 and os.environ.get("GIVE"): log.append({"call": n, "result": "0x0 -> handle supplied", "failed": True, "from": []}); rax = give_desktop(); c.s_(RAX, rax)
                user = n.startswith("NtUser") or n.startswith("NtGdi")
                bad = (rax & 0xFFFFFFFF) >= 0xC0000000 if not user else rax == 0
                if (bad and not user) or (user and any(x in n for x in ("WindowStation", "Desktop"))):
                    ra = q(c.g(RSP)); log.append({"call": n, "result": "0x%X" % (rax & 0xFFFFFFFF if not user else rax), "failed": bad, "tid": ev.tid, "from": [s for s in stack(c, 500) if not s.lower().startswith(("ntdll", "win32u"))][:5]})
                sp = c.g(RSP); c.s_(RIP, q(sp)); c.s_(RSP, sp+8); k.SetThreadContext(th, c.p)
            elif not seenbp and code == 0x80000003: seenbp = True
            elif code in (0x80000003, 0xC000001D, 0xC0000005, 0xC0000409, 0x40010006, 0xE06D7363, 0x406D1388):
                if code in (0x80000003, 0xC000001D, 0xC0000409, 0xC0000005):
                    tbi = ctypes.create_string_buffer(48); nt.NtQueryInformationThread(th, 0, tbi, 48, None); teb = struct.unpack_from("<Q", tbi, 8)[0]
                    res["crash"] = {"code": hex(code), "at": where(addr), "last_error": struct.unpack("<I", rd(teb+0x68, 4))[0], "last_status": hex(struct.unpack("<I", rd(teb+0x1250, 4))[0]),
                                    "bytes": rd(addr-48, 72).hex(), "stack": stack(c), "log_index": len(log)}
                    res["outcome"] = "crashed"; k.TerminateProcess(H, 1); k.CloseHandle(th); k.ContinueDebugEvent(ev.pid, ev.tid, 0x10002); break
                st = 0x80010001
            else: st = 0x80010001
            k.CloseHandle(th)
        k.ContinueDebugEvent(ev.pid, ev.tid, st)
    k.TerminateProcess(H, 1)

class K:                                      # kernel32 with debugging switched on for the one child
    def __getattr__(s, n): return getattr(L_k, n)
L_k = L.k
class Kx(K):
    def CreateProcessW(s, *a): a = list(a); a[5] |= 2; return L_k.CreateProcessW(*a)
    def WaitForSingleObject(s, h, ms): loop(h, ms); return 0
ud = I.new_user_data_dir() if contained else tempfile.mkdtemp()
o = I.launch_options(exe, ud, 9, CHROMIUM_ARGS + extra, headless=True)["args"][4:]
o = [a for a in o if not a.startswith("--proxy") and a not in ("--remote-debugging-pipe", "--no-startup-window") and not (own and a == "--no-sandbox")] + ["--remote-debugging-port=0", "--enable-logging=stderr", "about:blank"]
if contained:
    L.k = Kx(); ac.launch([exe] + o)
else:
    import subprocess; p = subprocess.Popen([exe] + o, creationflags=2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); loop(int(p._handle), 0)
res["log"] = log; res["calls"] = dict(counts); json.dump(res, open(out, "w"), indent=1)
print("stations given", res.get("station_handles_given"), "children", json.dumps(res.get("children")))
print(res["outcome"], "contained", contained, "sandbox", own, "failing calls", len(log)); print(json.dumps(res.get("crash"), indent=0)[:1800])
if "crash" in res:
    for e in log[-14:]: print(e["call"], e["result"], "FAIL" if e["failed"] else "", e["from"][:4])
