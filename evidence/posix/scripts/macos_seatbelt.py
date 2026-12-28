"""Can Chromium's native sandbox start inside a Seatbelt sandbox that denies the network? macos_seatbelt.py <out.json>

Each case starts the bundled headless Chromium directly and asks for the DOM that a script made: it is there only if a renderer ran.
``--no-sandbox`` appears only in a diagnostic case; FORGE never uses it."""
import json, pathlib, platform, socket, subprocess, sys, tempfile, threading
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "src"))
from forge.sandbox._playwright import _browser_version, find_browser

DENY = "(version 1)(allow default)(deny network*)"
REINIT = DENY + "(allow forbidden-sandbox-reinit)"
PAGE = "data:text/html,<body><script>document.body.append(6*7)</script>"
hits = []
server = socket.create_server(("127.0.0.1", 0))


def serve():
    while True:
        c, _ = server.accept()
        hits.append(1)
        c.recv(1000)
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        c.close()


threading.Thread(target=serve, daemon=True).start()
URL = "http://127.0.0.1:%d/" % server.getsockname()[1]


def run(cmd):
    hits.clear()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        code, out, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired as exc:
        code, out, err = "timeout", (exc.stdout or b"").decode("utf-8", "replace"), (exc.stderr or b"").decode("utf-8", "replace")
    lines = [x for x in err.splitlines() if x.strip()]
    keep = [x[:300] for x in lines if any(w in x.lower() for w in ("sandbox", "not permitted", "fatal", "seatbelt"))] or [x[:300] for x in lines]
    return {"exit": code, "connections": len(hits), "script_ran": "42" in out, "stderr": keep[:8]}


def seatbelt(profile, cmd):
    return ["/usr/bin/sandbox-exec", "-p", profile] + cmd


exe = find_browser()
curl = ["/usr/bin/curl", "-s", "-m", "3", "-o", "/dev/null", URL]
res = {"system": platform.platform(), "macos": platform.mac_ver()[0], "machine": platform.machine(), "python": platform.python_version(),
       "chromium": _browser_version(""), "program": pathlib.Path(exe).name, "cases": {}}
c = res["cases"]
c["curl, open (control)"] = run(curl)
c["curl, network denied"] = run(seatbelt(DENY, curl))
c["sandbox-exec inside sandbox-exec"] = run(seatbelt(DENY, seatbelt("(version 1)(allow default)", ["/bin/echo", "42"])))
c["same, re-initialisation allowed"] = run(seatbelt(REINIT, seatbelt("(version 1)(allow default)", ["/bin/echo", "42"])))
for name, profile, flags in (("open, native sandbox on (control)", None, []), ("network denied, native sandbox on", DENY, []),
                             ("network denied, re-initialisation allowed, native sandbox on", REINIT, []),
                             ("only 'allow default', native sandbox on", "(version 1)(allow default)", []),
                             ("network denied, native sandbox OFF (diagnostic)", DENY, ["--no-sandbox"])):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        cmd = [exe, "--headless", "--user-data-dir=" + d, "--use-mock-keychain", "--no-first-run", "--dump-dom", "--timeout=8000"] + flags + [PAGE]
        c["chromium, " + name] = run(seatbelt(profile, cmd) if profile else cmd)
print(json.dumps(res, indent=1))
pathlib.Path(sys.argv[1]).write_text(json.dumps(res, indent=1) + "\n", encoding="utf-8")
