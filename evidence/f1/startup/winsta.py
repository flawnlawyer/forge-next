import ctypes; from ctypes import wintypes as w
u=ctypes.WinDLL("user32",use_last_error=True); a=ctypes.WinDLL("advapi32",use_last_error=True); V=ctypes.c_void_p
u.OpenWindowStationW.restype=V; u.OpenWindowStationW.argtypes=[w.LPCWSTR,w.BOOL,w.DWORD]
a.GetSecurityInfo.argtypes=[V,ctypes.c_int,w.DWORD]+[V]*5; a.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes=[V,w.DWORD,w.DWORD,V,V]
def show(n):
    h=u.OpenWindowStationW(n,0,0x20000); 
    if not h: return "open failed %d"%ctypes.get_last_error()
    sd=V(); a.GetSecurityInfo(h,7,0x14,None,None,None,None,ctypes.byref(sd)); s=w.LPWSTR(); a.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd,1,0x14,ctypes.byref(s),None); return s.value
names=[]; P=ctypes.WINFUNCTYPE(w.BOOL,w.LPWSTR,V); u.EnumWindowStationsW(P(lambda n,_:names.append(n) or True),0)
for n in names: print(n,"|",show(n))
