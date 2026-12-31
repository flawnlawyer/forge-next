"""Sandbox worker process: ``python -m forge.sandbox._worker [--once] [--channel X] [--headed]``.

Speaks JSON lines (ASCII) on stdin/stdout:

  host → worker  {"op": "execute", "id": N, "request": {...SandboxRequest...}}
                 {"op": "ping", "id": N} | {"op": "shutdown"}
  worker → host  {"event": "ready", "pid": ..., "launch_s": ..., "browser_version": ..., "chromium_sandbox": bool,
                  "network": {...}}                                 (isolation, verified before any request)
                 {"event": "blocked", "id": N, "url": "..."}          (streamed while a request runs)
                 {"id": N, "result": {...}, "screenshot_b64": "..."} | {"id": N, "error": {...}}
                 {"event": "fatal", "error": {...}}                   (startup failure)

Runs the generated code only inside Chromium (never in Python). The worker itself is placed in
a process-limited job by the host; all Chromium processes inherit it.
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import shutil
import sys
import time
from typing import Any, Dict, List, Optional

from forge.contracts.errors import SandboxError, SandboxTimeout, SandboxUnavailable, SandboxViolation, ValidationError
from forge.contracts.types import SandboxRequest
from forge.sandbox import _fibers, _isolation, _session
from forge.sandbox._timeout import check_timeout
from forge.sandbox._harness import (BLOCKED_MARKER, CRASH_MARKER, READ_STATE_JS, RUN_USER_CODE_JS, SEAL_JS, TRUSTED_WORLD_NAME,
                                    build_harness, build_trusted_world, check_js, crash_guard_js, seed_js, split_check)

CHROMIUM_ARGS = [
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--no-first-run",
    "--disable-dev-shm-usage",
    "--mute-audio",
    "--js-flags=--max-old-space-size=256",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-domain-reliability",
    "--disable-client-side-phishing-detection",
    "--force-color-profile=srgb",
    "--no-default-browser-check",
    "--disable-features=Translate,MediaRouter,OptimizationHints",
]

MAX_CONSOLE = 200
MAX_CONSOLE_LEN = 500
MAX_ERRORS = 50
MAX_BLOCKED = 200
MAX_CHECK_VALUE_CHARS = 2000


def _trunc(s: Any, n: int) -> str:
    t = s if isinstance(s, str) else str(s)
    return t if len(t) <= n else t[:n] + "..."


def _json_safe(v: Any, depth: int = 0) -> Any:
    if v is None or isinstance(v, (bool, int, str)):
        return v if not isinstance(v, str) else _trunc(v, MAX_CHECK_VALUE_CHARS)
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if depth > 4:
        return _trunc(repr(v), 200)
    if isinstance(v, list):
        return [_json_safe(x, depth + 1) for x in v[:64]]
    if isinstance(v, dict):
        return {str(k)[:100]: _json_safe(x, depth + 1) for k, x in list(v.items())[:64]}
    return _trunc(repr(v), 200)


def _suppressed(escaped: List[str], page_errors: List[str]) -> List[str]:
    """Reports of the crash guard without a matching ``pageerror``: the page marked these exceptions as handled."""
    seen = list(page_errors)
    out = []
    for text in escaped:
        match = next((e for e in seen if e.split("\n")[0][:300] in text), None)
        if match is None:
            out.append(_trunc(text.split("\n")[0], 400) + " (marked as handled by the page)")
        else:
            seen.remove(match)
    return out


class _Out:
    """Protocol writer on a private dup of the original stdout (fd 1 is redirected to stderr)."""

    def __init__(self) -> None:
        fd = os.dup(1)
        self._fh = os.fdopen(fd, "wb", buffering=0)
        os.dup2(2, 1)
        sys.stdout = sys.stderr

    def send(self, obj: Dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n"
        self._fh.write(line.encode("ascii"))


class _TrustedWorld:
    """Isolated JavaScript world of the harness page: same DOM, separate globals and prototypes.

    Bound by ``uniqueContextId``: if the document is replaced, evaluation raises instead of reaching some
    other context that happens to get the same numeric id. There is no fallback to the page's world.
    """

    def __init__(self, ctx: Any, page: Any, setup_js: str) -> None:
        self._cdp = ctx.new_cdp_session(page)
        unique: Dict[Any, Any] = {}
        self._cdp.on("Runtime.executionContextCreated",
                     lambda ev: unique.update({ev["context"]["id"]: ev["context"].get("uniqueId")}))
        self._cdp.send("Runtime.enable")
        frame = self._cdp.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
        context_id = self._cdp.send("Page.createIsolatedWorld", {
            "frameId": frame, "worldName": TRUSTED_WORLD_NAME})["executionContextId"]
        self._cdp.send("Runtime.disable")        # only the id was needed; do not stream page events here
        self._world = unique.get(context_id)
        if not self._world:
            raise SandboxError("cannot identify the isolated world for checks")
        self.evaluate(setup_js)

    def evaluate(self, js: str) -> Any:
        return self._send(js, uniqueContextId=self._world)

    def evaluate_in_page(self, js: str) -> Any:
        """Evaluate in the generated code's realm; the result is UNTRUSTED data.

        Unlike ``page.evaluate`` this serialises natively, so replaced page built-ins cannot break it.
        """
        return self._send(js, userGesture=True)

    def _send(self, js: str, **kw: Any) -> Any:
        res = self._cdp.send("Runtime.evaluate", dict(kw, expression=js, returnByValue=True))
        exc = res.get("exceptionDetails")
        if exc:
            text = (exc.get("exception") or {}).get("description") or exc.get("text") or "evaluation failed"
            raise SandboxError(_trunc(str(text).split("\n")[0], 300))
        return (res.get("result") or {}).get("value")


class Worker:
    def __init__(self, out: _Out, *, channel: str = "", headless: bool = True, fresh_browser: bool = False) -> None:
        self.out = out
        self.channel = channel
        self.headless = headless
        self.fresh_browser = fresh_browser
        self.pw = None
        self.browser = None
        self.chromium_sandbox = False
        self.browser_version = ""
        self.exe = ""
        self.tripwire: Any = None
        self.station: Any = None                 # window station of the private logon session, open as long as we live
        self.user_data_dir = ""
        self.program_started = False
        self.network: Dict[str, Any] = {"isolation": "unavailable", "mechanism": _isolation.MECHANISM}

    # ------------------------------------------------------------ lifecycle
    def start(self) -> float:
        t0 = time.monotonic()
        _fibers.install_if_needed()
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            if isinstance(exc, ModuleNotFoundError) and (exc.name or "").split(".")[0] == "playwright":
                raise SandboxUnavailable("playwright is not installed (pip install forge-next[browser])") from exc
            # Installed, but Windows refused one of its files (Smart App Control, a policy) or a part of it is missing.
            raise SandboxUnavailable("playwright is installed but cannot be loaded: %s" % exc) from exc
        self.pw = sync_playwright().start()
        self._launch()
        return time.monotonic() - t0

    def _launch(self) -> None:
        """Start Chromium inside the network-less container and prove it before any request. No open fallback."""
        if not _isolation.platform_supported():
            raise _isolation.refused()
        _isolation.require_tested_browser(self.channel, self.headless)
        from forge.sandbox._playwright import find_browser
        try:
            if not self.exe:
                found = find_browser(self.channel, headless=self.headless)
                if not found:
                    raise SandboxUnavailable("no Chromium executable found")
                self.exe = _isolation.container_browser(found)
            if _isolation.NEEDS_SESSION and self.station is None:
                self.station = _session.create_window_station()
            if self.tripwire is None:
                self.tripwire = _isolation.Tripwire()
            self._discard_profile()
            self.user_data_dir = _isolation.new_user_data_dir()
        except OSError as exc:
            raise _isolation.unavailable("cannot set up the container", error=_trunc(exc, 300)) from exc
        opts = _isolation.launch_options(self.exe, self.user_data_dir, self.tripwire.port, CHROMIUM_ARGS,
                                         headless=self.headless)
        try:
            self.browser = self.pw.chromium.launch(headless=self.headless, timeout=60000, handle_sigint=False,
                                                   handle_sigterm=False, handle_sighup=False, **opts)
        except Exception as exc:  # playwright Error
            raise SandboxUnavailable(
                "cannot launch Chromium in the network-less container (known to work: the bundled headless Chromium)",
                details={"errors": [_trunc(exc, 300)], "network": self.network}) from exc
        self.browser_version = self.browser.version
        try:
            self._probe()
        except BaseException:
            self._close_browser()
            raise

    def _probe(self) -> None:
        """Trusted page tries to connect to a live listener, without interception. It must not arrive."""
        from playwright.sync_api import Error as PWError
        before = self.tripwire.hits
        ctx = self.browser.new_context()
        try:
            page = ctx.new_page()
            page.goto("http://127.0.0.1:%d/" % self.tripwire.port, timeout=_isolation.PROBE_MS,
                      wait_until="commit")
        except PWError:
            pass
        try:
            if self.tripwire.hits != before:
                raise _isolation.enforcement_failed("the browser reached a local listener")
            n = _isolation.verify_browser(self.exe, need_renderer=True)     # the page still has its renderer
        finally:
            ctx.close()
        self.chromium_sandbox = True              # verified above on the renderer's token
        self.network = {"isolation": "enforced", "mechanism": _isolation.MECHANISM, "capabilities": 0, "probe": "blocked",
                        "processes_verified": n, "verified": "at_start",
                        "container": _isolation.own_identity()}

    def _verify_after(self, hits_before: int) -> Dict[str, Any]:
        """Isolation status of the request that just ran."""
        if self.tripwire.hits != hits_before:
            return dict(self.network, isolation="failed", escaped=True, reason="traffic reached the tripwire")
        try:
            return dict(self.network, processes_verified=_isolation.verify_browser(self.exe), verified="after_request")
        except (SandboxUnavailable, OSError, MemoryError) as exc:
            return dict(self.network, isolation="failed", escaped=False, reason=_trunc(exc, 200) or type(exc).__name__)

    def _close_browser(self) -> None:
        try:
            if self.browser is not None:
                self.browser.close()
        except Exception:
            pass
        self.browser = None

    def _discard_profile(self) -> None:
        if self.user_data_dir:
            shutil.rmtree(self.user_data_dir, ignore_errors=True)
            self.user_data_dir = ""

    def ensure_browser(self) -> None:
        if self.browser is None or not self.browser.is_connected():
            self.browser = None
            self._launch()

    def stop(self) -> None:
        self._close_browser()
        try:
            if self.pw is not None:
                self.pw.stop()
        except Exception:
            pass
        self.pw = None
        self._discard_profile()
        if self.tripwire is not None:
            self.tripwire.close()
        try:
            _isolation.remove_container()
        except OSError:
            pass                                    # the next worker removes it

    # ------------------------------------------------------------ request
    def execute(self, req_id: Any, req: SandboxRequest) -> Dict[str, Any]:
        from playwright.sync_api import Error as PWError
        from playwright.sync_api import TimeoutError as PWTimeout

        self.program_started = False            # every error says whether the generated program had begun by then
        t0 = time.monotonic()
        timeout_s = float(req.timeout_s)
        deadline = t0 + timeout_s
        harness = build_harness(req)  # validates width/height/seed

        def remaining_ms(reserve: float = 0.0) -> float:
            return max(1.0, (deadline - time.monotonic() - reserve) * 1000.0)

        if self.fresh_browser:
            self._close_browser()
        self.ensure_browser()
        hits_before = self.tripwire.hits

        blocked: List[str] = []
        console: List[str] = []
        page_errors: List[str] = []
        escaped: List[str] = []                  # from the crash guard: also exceptions the page marked as handled
        state = {"console_dropped": 0, "crashed": False, "navigated": [], "popups": 0, "dialogs": 0,
                 "harness_loaded": False}

        def add_blocked(entry: str) -> None:
            if len(blocked) < MAX_BLOCKED:
                entry = _trunc(entry, 500)
                blocked.append(entry)
                try:
                    self.out.send({"event": "blocked", "id": req_id, "url": entry})
                except Exception:
                    pass

        def on_route(route) -> None:
            try:
                add_blocked(route.request.url)
            finally:
                try:
                    route.abort("blockedbyclient")
                except Exception:
                    pass

        def on_console(msg) -> None:
            try:
                text = msg.text
            except Exception:
                return
            if text.startswith(BLOCKED_MARKER):
                add_blocked("api:" + text[len(BLOCKED_MARKER):].strip())
                return
            if text.startswith(CRASH_MARKER):
                if len(escaped) < MAX_ERRORS:
                    escaped.append(text[len(CRASH_MARKER):].strip())
                return
            if "Content Security Policy" in text:
                add_blocked("csp:" + text)
            if len(console) >= MAX_CONSOLE:
                state["console_dropped"] += 1
                return
            console.append(_trunc("%s: %s" % (msg.type, text), MAX_CONSOLE_LEN))

        def on_pageerror(err) -> None:
            if len(page_errors) < MAX_ERRORS:
                page_errors.append(_trunc(getattr(err, "message", None) or err, 500))

        def on_dialog(dialog) -> None:
            state["dialogs"] += 1
            try:
                dialog.dismiss()
            except Exception:
                pass

        def on_crash(_page) -> None:
            state["crashed"] = True

        result: Dict[str, Any] = {"ok": False, "timed_out": False, "error": None, "checks": [],
                                  "dom_stats": {}}
        shot_b64: Optional[str] = None
        ctx = None
        try:
            ctx = self.browser.new_context(
                viewport={"width": int(req.width), "height": int(req.height)}, device_scale_factor=1,
                offline=True, accept_downloads=False, service_workers="block", java_script_enabled=True,
                permissions=[], bypass_csp=False, color_scheme="light", reduced_motion="reduce",
                locale="en-US", timezone_id="UTC")
            ctx.set_default_timeout(remaining_ms())
            ctx.route("**/*", on_route)
            if hasattr(ctx, "route_web_socket"):
                def on_ws(ws) -> Any:
                    add_blocked("websocket:" + ws.url)
                    # Playwright calls this on its event loop, where the blocking ws.close() would wait for itself for ever.
                    # It awaits a coroutine that is returned. Without one the socket still connects to nothing.
                    impl = getattr(ws, "_impl_obj", None)
                    return impl.close(code=1008, reason="blocked by the FORGE sandbox") if impl is not None else None
                try:
                    ctx.route_web_socket("**/*", on_ws)
                except Exception:
                    pass
            ctx.add_init_script(_isolation.FRAME_GUARD_JS.replace("__MARKER__", BLOCKED_MARKER))
            ctx.add_init_script(crash_guard_js(frames_only=True))
            ctx.add_init_script(seed_js(req, frames_only=True))
            page = ctx.new_page()
            # speculative loading never passes request interception, so its rules are reported from here
            preload = ctx.new_cdp_session(page)
            preload.on("Preload.ruleSetUpdated",
                       lambda ev: [add_blocked("speculation:" + u) for u in _isolation.speculation_urls(ev)])
            preload.send("Preload.enable")

            def on_popup(p) -> None:
                if p is page:
                    return
                state["popups"] += 1
                add_blocked("popup:" + _trunc(p.url, 300))
                try:
                    p.close()
                except Exception:
                    pass

            ctx.on("page", on_popup)
            page.on("console", on_console)
            page.on("pageerror", on_pageerror)
            page.on("dialog", on_dialog)
            page.on("crash", on_crash)
            page.on("filechooser", lambda fc: None)

            def on_nav(frame) -> None:
                # same-document changes (hash, pushState) keep the about:blank URL; ignore them
                if frame == page.main_frame and state["harness_loaded"] and not frame.url.startswith("about:blank"):
                    state["navigated"].append(_trunc(frame.url, 300))
                    add_blocked("navigation:" + _trunc(frame.url, 300))

            page.on("framenavigated", on_nav)

            page.set_content(harness, wait_until="load", timeout=remaining_ms())
            state["harness_loaded"] = True
            # created before the user code runs, so nothing in the page can influence it
            trusted = _TrustedWorld(ctx, page, build_trusted_world(req))
            self.program_started = True
            ran = trusted.evaluate_in_page("(%s)(%s)" % (RUN_USER_CODE_JS, json.dumps(req.code)))
            if ran is not True:
                raise SandboxError("harness runner unavailable")
            settle = max(0.0, min(float(req.settle_ms), remaining_ms(reserve=min(1.5, timeout_s * 0.3))))
            if settle > 0:
                page.wait_for_timeout(settle)

            seal_error = ""
            if not state["navigated"]:
                try:
                    st = trusted.evaluate_in_page("(%s)()" % READ_STATE_JS)
                    if not isinstance(st, dict):
                        raise SandboxError("harness state is not an object")
                except (PWError, SandboxError):
                    if state["crashed"]:
                        raise
                    st = None
                    # __forge is non-configurable: if it is gone, the harness document was replaced
                    state["navigated"].append("harness lost")
                if isinstance(st, dict):
                    inpage = st.get("console")
                    if isinstance(inpage, list):
                        for line in inpage[:MAX_CONSOLE]:
                            if len(console) >= MAX_CONSOLE:
                                state["console_dropped"] += 1
                            else:
                                console.append(_trunc(line, MAX_CONSOLE_LEN))
                    stats = st.get("stats") if isinstance(st.get("stats"), dict) else {}
                    dropped = stats.get("consoleDropped")
                    if isinstance(dropped, int) and dropped > 0:
                        state["console_dropped"] += dropped
                    if isinstance(stats.get("dialogs"), int):
                        state["dialogs"] += stats["dialogs"]
                    for k_src, k_dst in (("elements", "element_count"), ("canvases", "canvas_count")):
                        if isinstance(st.get(k_src), int):
                            result["dom_stats"][k_dst] = st[k_src]
                    errs = st.get("errors")
                    if isinstance(errs, list):
                        result["dom_stats"]["inpage_errors"] = [_trunc(e, 300) for e in errs[:10]]
                    try:
                        trusted.evaluate(SEAL_JS)
                    except SandboxError as exc:      # canvas gone or unreadable: no measurement, no pass
                        seal_error = _trunc(exc, 300)
                    except PWError:                  # the world died with its document
                        if state["crashed"]:
                            raise
                        state["navigated"].append("harness lost")
            if not state["navigated"]:
                for expr in list(req.checks):
                    js, in_page = split_check(str(expr))
                    try:
                        if seal_error and not in_page:
                            raise SandboxError(seal_error)
                        r = page.evaluate(check_js(js, in_page=True)) if in_page else trusted.evaluate(check_js(js))
                        if not isinstance(r, dict):
                            r = {"ok": False, "error": "check returned a non-object"}
                    except (PWError, SandboxError) as exc:
                        r = {"ok": False, "error": _trunc(exc, 300)}
                        if state["crashed"]:
                            raise
                    result["checks"].append({
                        "expression": str(expr), "passed": bool(r.get("ok") and r.get("passed")),
                        "value": _json_safe(r.get("value")), "error": None if r.get("ok") else _trunc(r.get("error"), 500)})
            else:
                for expr in list(req.checks):
                    result["checks"].append({"expression": str(expr), "passed": False, "value": None,
                                             "error": "harness navigated away"})

            if req.capture_screenshot:
                png = page.screenshot(type="png", timeout=remaining_ms(), animations="disabled", caret="hide",
                                      clip={"x": 0, "y": 0, "width": int(req.width), "height": int(req.height)})
                shot_b64 = base64.b64encode(png).decode("ascii")

            if not state["navigated"]:
                try:
                    trusted.evaluate("true")
                except (PWError, SandboxError):      # document replaced during the checks or the screenshot
                    if state["crashed"]:
                        raise
                    state["navigated"].append("harness lost")
            if state["navigated"]:                   # never keep a pass measured around a navigation
                for c in result["checks"]:
                    c.update(passed=False, error=c["error"] or "harness navigated away")
            if state["navigated"]:
                result["error"] = SandboxViolation("generated code navigated the harness page away",
                                                   details={"urls": state["navigated"][:5]}).to_dict()
            result["ok"] = not page_errors and not escaped and not state["navigated"]
        except PWTimeout as exc:
            result["timed_out"] = True
            result["error"] = SandboxTimeout("sandbox request exceeded %.1fs" % timeout_s,
                                             details={"where": _trunc(exc, 200)}).to_dict()
        except PWError as exc:
            if state["crashed"] or "crash" in str(exc).lower():
                result["error"] = SandboxError("page crashed (likely out of memory)",
                                               details={"detail": _trunc(exc, 300)}).to_dict()
            elif "Timeout" in str(exc):
                result["timed_out"] = True
                result["error"] = SandboxTimeout("sandbox request exceeded %.1fs" % timeout_s).to_dict()
            else:
                result["error"] = SandboxError("browser error", details={"detail": _trunc(exc, 300)}).to_dict()
        except SandboxError as exc:
            result["error"] = exc.to_dict()
        finally:
            network = self._verify_after(hits_before)       # while the page's processes still exist
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:
                    pass
        if network["isolation"] == "enforced" and self.tripwire.hits != hits_before:
            network = self._verify_after(hits_before)
        if network["isolation"] != "enforced":              # nothing measured in an open browser counts
            self._close_browser()                           # the next request starts, and proves, a new one
            result["error"] = SandboxError("network isolation enforcement failed", details={
                "network": network, "program_failed": state["crashed"] or result["error"] is not None}).to_dict()
            for c in result["checks"]:
                c.update(passed=False, error="network isolation enforcement failed")
            shot_b64 = None
        if state["crashed"] and result["error"] is None:
            result["error"] = SandboxError("page crashed (likely out of memory)").to_dict()
        if result["error"] is not None:
            result["ok"] = False
            result["error"]["details"]["program_started"] = self.program_started
        result["dom_stats"].update({"console_dropped": state["console_dropped"], "dialogs": state["dialogs"],
                                    "popups": state["popups"], "crashed": state["crashed"],
                                    "chromium_sandbox": self.chromium_sandbox})
        if state["popups"]:         # window.open is a stub, so the program went around it; what fails in there is not reported
            page_errors.append("the program opened another window, where exceptions cannot be seen")
            result["ok"] = False
        hidden = _suppressed(escaped, page_errors)
        if hidden:
            result["dom_stats"]["suppressed_errors"] = len(hidden)
            page_errors = (page_errors + hidden)[:MAX_ERRORS]
        result["duration_s"] = round(time.monotonic() - t0, 4)
        result["console"] = console
        result["page_errors"] = page_errors
        result["blocked_requests"] = blocked
        result["network"] = network
        resp: Dict[str, Any] = {"id": req_id, "result": result}
        if shot_b64 is not None:
            resp["screenshot_b64"] = shot_b64
        return resp


def _parse_request(obj: Dict[str, Any]) -> SandboxRequest:
    raw = obj.get("request")
    if not isinstance(raw, dict):
        raise ValidationError("request must be an object")
    req = SandboxRequest.from_dict(raw)
    if not isinstance(req.code, str):
        raise ValidationError("code must be a string")
    if not isinstance(req.checks, list) or not all(isinstance(c, str) for c in req.checks):
        raise ValidationError("checks must be a list of strings")
    check_timeout(req.timeout_s)
    s = req.settle_ms
    if isinstance(s, bool) or not isinstance(s, (int, float)) or not (0 <= s <= 600000):
        raise ValidationError("settle_ms must be in [0, 600000]")
    return req


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="forge.sandbox._worker")
    ap.add_argument("--once", action="store_true", help="serve one request then exit")
    ap.add_argument("--channel", default="")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--fresh-browser", action="store_true", help="new browser per request")
    ap.add_argument("--started-file", default="", help="created when a request starts; the host times it from there")
    args = ap.parse_args(argv)
    if _isolation.NEEDS_SESSION and not _session.entered():
        try:
            return _session.run_in_new_session([sys.executable, "-m", "forge.sandbox._worker"]
                                               + list(sys.argv[1:] if argv is None else argv))
        except OSError as exc:
            err = _isolation.unavailable("cannot start the worker in its own logon session", error=_trunc(exc, 300))
            _Out().send({"event": "fatal", "error": err.to_dict()})
            return 2
    out = _Out()
    stdin = sys.stdin.buffer
    worker = Worker(out, channel=args.channel, headless=not args.headed, fresh_browser=args.fresh_browser)
    try:
        launch_s = worker.start()
    except Exception as exc:
        err = exc.to_dict() if isinstance(exc, SandboxError) else SandboxUnavailable(_trunc(exc, 300)).to_dict()
        out.send({"event": "fatal", "error": err})
        worker.stop()
        return 2
    out.send({"event": "ready", "pid": os.getpid(), "launch_s": round(launch_s, 4),
              "browser_version": worker.browser_version, "chromium_sandbox": worker.chromium_sandbox,
              "network": worker.network})
    try:
        while True:
            line = stdin.readline()
            if not line:
                break
            try:
                obj = json.loads(line.decode("utf-8"))
                if not isinstance(obj, dict):
                    raise ValueError("not an object")
            except ValueError:
                out.send({"id": None, "error": ValidationError("malformed request line").to_dict()})
                continue
            op = obj.get("op")
            req_id = obj.get("id")
            if op == "shutdown":
                break
            if op == "ping":
                out.send({"id": req_id, "pong": True})
                continue
            if op != "execute":
                out.send({"id": req_id, "error": ValidationError("unknown op").to_dict()})
                continue
            try:
                req = _parse_request(obj)
                if args.started_file:
                    open(args.started_file, "x").close()
                resp = worker.execute(req_id, req)
            except ValidationError as exc:
                resp = {"id": req_id, "error": exc.to_dict()}
            except Exception as exc:  # defensive: report instead of dying silently
                err = exc if isinstance(exc, SandboxError) else SandboxError("worker failure: %s: %s" % (type(exc).__name__, _trunc(exc, 300)))
                err.details["program_started"] = worker.program_started
                resp = {"id": req_id, "error": err.to_dict()}
            out.send(resp)
            if args.once:
                break
    finally:
        worker.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
