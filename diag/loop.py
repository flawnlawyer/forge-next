"""Temporary diagnosis, not for merging: start workers repeatedly and explain every 'outside the container' verdict."""
import ctypes, json, os, sys, time
from forge.sandbox import _appcontainer as ac, _isolation as iso, _worker as w

seconds = float(sys.argv[1])
real, real_list = ac.inspect_process, iso._processes
last = {}
k32 = ctypes.WinDLL("kernel32")
k32.OpenProcess.restype = ctypes.c_void_p


def created(pid):
    h = k32.OpenProcess(0x1000, 0, pid)
    if not h:
        return None
    t = (ctypes.c_uint64 * 4)()
    size, name, code = ctypes.c_uint32(500), ctypes.create_unicode_buffer(500), ctypes.c_uint32()
    k32.GetProcessTimes(ctypes.c_void_p(h), ctypes.byref(t, 0), ctypes.byref(t, 8), ctypes.byref(t, 16), ctypes.byref(t, 24))
    k32.QueryFullProcessImageNameW(ctypes.c_void_p(h), 0, name, ctypes.byref(size))
    k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
    k32.CloseHandle(ctypes.c_void_p(h))
    return {"created": t[0], "exited": t[1], "image": os.path.basename(name.value), "exit_code": code.value}


def listing():
    last["procs"] = real_list()
    return last["procs"]


def inspect(pid):
    info = real(pid)
    if not info["app_container"] or info["capabilities"] or info["sid"] != iso.own_identity():
        chain, p, procs = [], pid, last["procs"]
        while p in procs and len(chain) < 12 and p not in [c["pid"] for c in chain]:
            chain.append(dict(pid=p, parent=procs[p][0], name=procs[p][1], now=created(p)))
            p = procs[p][0]
        again = []
        for _ in range(5):
            try:
                again.append(real(pid))
            except OSError as exc:
                again.append(str(exc))
            time.sleep(0.02)
        print("OUTSIDE " + json.dumps(dict(info=info, own=iso.own_identity(), me=os.getpid(), chain=chain, again=again)), flush=True)
    return info


ac.inspect_process, iso._processes = inspect, listing


class Out:
    def send(self, obj): pass


end, n, errors = time.monotonic() + seconds, 0, 0
while time.monotonic() < end:
    k = w.Worker(Out())
    try:
        k.start()
        for _ in range(20):
            iso.verify_browser(k.exe)
    except Exception as exc:
        errors += 1
        print("ERROR %s %s" % (type(exc).__name__, str(exc)[:300], ) + " " + str((getattr(exc, "details", None) or {}).get("error")), flush=True)
    finally:
        k.stop()
        if k.station is not None:
            keep = k.station            # a session may create its station only once
            w._session.create_window_station = lambda: keep
    n += 1
print("DONE starts=%d errors=%d" % (n, errors), flush=True)
