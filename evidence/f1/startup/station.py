import ctypes, sys; from ctypes import wintypes as w
sys.path.insert(0, "src")
from forge.sandbox import _appcontainer as ac
u = ctypes.WinDLL("user32", use_last_error=True); a = ctypes.WinDLL("advapi32", use_last_error=True); k=ctypes.WinDLL("kernel32"); V = ctypes.c_void_p
class SA(ctypes.Structure): _fields_ = [("n", w.DWORD), ("sd", V), ("i", w.BOOL)]
u.CreateWindowStationW.restype = V; u.CreateWindowStationW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, V]
u.GetUserObjectInformationW.argtypes = [V, ctypes.c_int, V, w.DWORD, V]
a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [w.LPCWSTR, w.DWORD, V, V]
def luid():
    L = ac._api(); t = V(); k.GetCurrentProcess.restype = V; L.a.OpenProcessToken(k.GetCurrentProcess(), 8, ctypes.byref(t)); return ac._token_info(t, 10)[8:16].hex()
def names():
    r = []; P = ctypes.WINFUNCTYPE(w.BOOL, w.LPWSTR, V); u.EnumWindowStationsW(P(lambda n, _: r.append(n) or True), 0); return r
def private(rights="0x2010B", label="LW"):
    before = names(); me = ac  # container: READ_CONTROL|ENUMERATE|CREATEDESKTOP|READATTR|ENUMDESKTOPS
    import subprocess
    sddl = "D:P(A;;GA;;;SY)(A;;GA;;;%s)(A;;%s;;;%s)S:(ML;;NW;;;%s)" % (user(), rights, ac.profile_sid(), label)
    sd = V(); assert a.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None), ctypes.get_last_error()
    sa = SA(ctypes.sizeof(SA), sd, 0); h = u.CreateWindowStationW(None, 0, 0xF037F, ctypes.byref(sa)); err = ctypes.get_last_error()
    b = ctypes.create_unicode_buffer(200); u.GetUserObjectInformationW(h, 2, b, 400, None)
    print("station", b.value, "existed before" if b.value in before else "new", "err", err if not h else 0); assert b.value not in before; return h
def user():
    L = ac._api(); t = V(); k.GetCurrentProcess.restype = V; L.a.OpenProcessToken(k.GetCurrentProcess(), 8, ctypes.byref(t))
    n = w.DWORD(); L.a.GetTokenInformation(t, 1, None, 0, ctypes.byref(n)); b = ctypes.create_string_buffer(n.value); L.a.GetTokenInformation(t, 1, b, n, ctypes.byref(n)); return ac._sid_text(V.from_buffer(b).value)
