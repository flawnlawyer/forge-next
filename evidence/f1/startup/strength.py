"""Per-process protections. argv: native-open | co | container-only , out.json"""
import sys,os,json,ctypes,struct; sys.path[:0]=["src",os.path.dirname(os.path.abspath(__file__))]
from ctypes import wintypes as w
from forge.sandbox import _isolation as I,_appcontainer as ac; from forge.sandbox._playwright import find_browser; from forge.sandbox._worker import CHROMIUM_ARGS
from playwright.sync_api import sync_playwright
mode,out=sys.argv[1:3]; V=ctypes.c_void_p; L=ac._api(); k=ctypes.WinDLL("kernel32",use_last_error=True)
if mode=="co": import station; h=station.private()
exe=I.container_browser(find_browser())
k.GetProcessMitigationPolicy.argtypes=[V,ctypes.c_int,V,ctypes.c_size_t]; L.a.IsTokenRestricted.argtypes=[V]; k.IsProcessInJob.argtypes=[V,V,V]
nt=ctypes.WinDLL("ntdll"); nt.NtQueryInformationProcess.argtypes=[V,ctypes.c_int,V,w.ULONG,V]
POL={"DEP":0,"ASLR":1,"DynamicCode":2,"StrictHandle":3,"Win32kLockdown":4,"ExtensionPoints":6,"CFG":7,"SignatureOrRCI":8,"FontDisable":9,"ImageLoad":10,"SideChannel":14}
def info(pid):
    p=L.k.OpenProcess(0x1000,0,pid); r={}
    if not p: return {"open":ctypes.get_last_error()}
    b=ctypes.create_unicode_buffer(4000); n=w.ULONG(); us=ctypes.create_string_buffer(8000)
    if nt.NtQueryInformationProcess(p,60,us,8000,ctypes.byref(n))==0:
        ln=struct.unpack_from("<H",us.raw)[0]; c=us.raw[16:16+ln].decode("utf-16-le","replace"); r["type"]=(c.split("--type=")[1].split()[0] if "--type=" in c else "browser")+(":"+c.split("--utility-sub-type=")[1].split()[0] if "--utility-sub-type=" in c else ""); r["sandbox_type"]=c.split("--service-sandbox-type=")[1].split()[0] if "service-sandbox-type" in c else None
    t=V(); 
    if L.a.OpenProcessToken(p,8,ctypes.byref(t)):
        x=ctypes.create_string_buffer(64); m=ctypes.c_uint32(); L.a.GetTokenInformation(t,25,x,64,ctypes.byref(m)); r["integrity"]=hex(struct.unpack("<I",ctypes.string_at(struct.unpack_from("<Q",x.raw)[0]+8,4))[0])
        r["restricted"]=bool(L.a.IsTokenRestricted(t)); r["app_container"]=ac._token_info(t,29)[0]!=0
        r["capabilities"]=ac._token_info(t,30)[0] if r["app_container"] else None; r["restricting_sids"]=struct.unpack_from("<I",ac._token_info(t,11))[0]
        g=ctypes.c_uint32(); L.a.GetTokenInformation(t,2,None,0,ctypes.byref(g)); gb=ctypes.create_string_buffer(g.value); L.a.GetTokenInformation(t,2,gb,g,ctypes.byref(g)); c=struct.unpack_from("<I",gb.raw)[0]; r["enabled_groups"]=sum(1 for i in range(c) if struct.unpack_from("<I",gb.raw,16+16*i)[0]&4 and not struct.unpack_from("<I",gb.raw,16+16*i)[0]&0x10)
        r["privileges"]=struct.unpack_from("<I",ac._token_info(t,3))[0]
    r["mitigations"]={}
    for nme,i in POL.items():
        d=ctypes.create_string_buffer(8); ok=k.GetProcessMitigationPolicy(p,i,d,8 if i==0 else 4); r["mitigations"][nme]=struct.unpack_from("<I",d.raw)[0] if ok else "?"
    return r
with sync_playwright() as pw:
    if mode=="native-open": b=pw.chromium.launch(args=CHROMIUM_ARGS,chromium_sandbox=True)
    else:
        o=I.launch_options(exe,I.new_user_data_dir(),9,CHROMIUM_ARGS,headless=True)
        if mode=="co": o["args"].remove("--no-sandbox")
        b=pw.chromium.launch(timeout=15000,**o)
    pg=b.new_page(); pg.set_content("<canvas>"); ps=I._processes(); todo=[os.getpid()]; R=[]
    while todo:
        x=todo.pop()
        for c,(pp,n) in ps.items():
            if pp==x and c!=x: todo.append(c); "headless" in n and R.append(info(c))
    b.close(); json.dump(R,open(out,"w"),indent=1)
