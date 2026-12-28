"""Run a python script in a new logon session of the SAME user (CreateProcessWithLogonW, network-credentials-only)."""
import ctypes, sys, os, subprocess
from ctypes import wintypes as w
a = ctypes.WinDLL("advapi32", use_last_error=True); k = ctypes.WinDLL("kernel32", use_last_error=True); V = ctypes.c_void_p
class SI(ctypes.Structure): _fields_ = [("cb", w.DWORD), ("r", V), ("desk", V), ("title", V)] + [(x, w.DWORD) for x in "x y xs ys xc yc fa flags".split()] + [("show", w.WORD), ("c2", w.WORD), ("l2", V), ("i", V), ("o", V), ("e", V)]
class PI(ctypes.Structure): _fields_ = [("p", V), ("t", V), ("pid", w.DWORD), ("tid", w.DWORD)]
a.CreateProcessWithLogonW.argtypes = [w.LPCWSTR]*3 + [w.DWORD, w.LPCWSTR, w.LPWSTR, w.DWORD, V, w.LPCWSTR, V, V]
def run(argv, out, timeout=60):
    import msvcrt
    f = open(out, "wb"); n = open(os.devnull, "rb"); h = [msvcrt.get_osfhandle(x.fileno()) for x in (n, f)]
    for x in h: k.SetHandleInformation(V(x), 1, 1)
    si = SI(); si.cb = ctypes.sizeof(si); si.flags = 0x100; si.i, si.o, si.e = h[0], h[1], h[1]; pi = PI()
    env = ctypes.create_unicode_buffer("\0".join("%s=%s" % x for x in sorted(os.environ.items())) + "\0\0")
    if not a.CreateProcessWithLogonW("forge-sandbox", ".", "unused", 2, None, ctypes.create_unicode_buffer(subprocess.list2cmdline(argv)), 0x08000400, env, os.getcwd(), ctypes.byref(si), ctypes.byref(pi)): raise ctypes.WinError(ctypes.get_last_error())
    k.WaitForSingleObject.argtypes = [V, w.DWORD]; r = k.WaitForSingleObject(pi.p, timeout*1000)
    if r: k.TerminateProcess.argtypes = [V, w.UINT]; k.TerminateProcess(pi.p, 1); print("timed out")
if __name__ == "__main__": run([sys.executable] + sys.argv[2:], sys.argv[1]); print(open(sys.argv[1], errors="replace").read()[:6000])
