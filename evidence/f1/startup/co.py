import sys, os, json, time, struct, ctypes; sys.path[:0] = ["src", "tests/security", os.path.dirname(os.path.abspath(__file__))]
import station; from forge.sandbox import _isolation as I, _appcontainer as ac; from forge.sandbox._playwright import find_browser; from forge.sandbox._worker import CHROMIUM_ARGS
from playwright.sync_api import sync_playwright
print("luid", station.luid()); h = station.private(*sys.argv[1:3]) if len(sys.argv) > 1 else station.private(); V = ctypes.c_void_p; L = ac._api()
def tok(pid):
    p = L.k.OpenProcess(0x1000, 0, pid); t = V()
    if not p or not L.a.OpenProcessToken(p, 8, ctypes.byref(t)): return "denied %d" % ctypes.get_last_error()
    b = ctypes.create_string_buffer(64); n = ctypes.c_uint32(); L.a.GetTokenInformation(t, 25, b, 64, ctypes.byref(n)); s = struct.unpack_from("<Q", b.raw)[0]; il = struct.unpack("<I", ctypes.string_at(s+8, 4))[0]
    L.a.IsTokenRestricted.argtypes = [V]; return dict(il=hex(il), restricted=bool(L.a.IsTokenRestricted(t)), ac=ac._token_info(t, 29)[0] != 0, caps=ac._token_info(t, 30)[0])
exe = I.container_browser(find_browser())
with sync_playwright() as pw:
    o = I.launch_options(exe, I.new_user_data_dir(), 9, CHROMIUM_ARGS + ["--enable-logging=stderr"], headless=True); o["args"].remove("--no-sandbox")
    t = time.time()
    try: b = pw.chromium.launch(timeout=15000, **o)
    except Exception as e: print("LAUNCH FAILED", str(e)[-1800:]); sys.exit()
    print("launched %.2f" % (time.time()-t)); 
    try:
        pg = b.new_page(viewport={"width": 100, "height": 100}); print("eval", pg.evaluate("1+1")); print("shot", len(pg.screenshot(timeout=8000)))
    except Exception as e: print("PAGE", str(e)[:300])
    ps = I._processes(); todo = [os.getpid()]
    while todo:
        x = todo.pop()
        for c, (pp, n) in ps.items():
            if pp == x and c != x: todo.append(c); "headless" in n and print("  ", c, tok(c))
    b.close()
