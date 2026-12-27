"""Check integrity: generated code must not be able to change what a task check measures.

Every attack is verified by the MEASUREMENT (the pixel values a check returns), not only by "it failed".
Regression: checks ran in the page's own realm, so ``Math.abs = () => 0`` made a wrong drawing score 1.0.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from forge.contracts.types import SandboxRequest

pytestmark = pytest.mark.browser

CTX = "const el = document.getElementById('forge-canvas'); const g = el.getContext('2d');"
BLUE = CTX + "g.fillStyle = '#0000ff'; g.fillRect(0, 0, 200, 200);"       # wrong: the task wants red
RED = BLUE.replace("#0000ff", "#ff0000")
MEASURE = "__forge.pixel(50, 50)"                                          # value = what was really measured
CHECKS = [                                                                 # same shapes as the shipped suites
    "(p=>p[3]>=200&&Math.abs(p[0]-255)<=40&&Math.abs(p[1]-0)<=40&&Math.abs(p[2]-0)<=40)(__forge.pixel(50,50))",
    "(f=>f>=0.5&&f<=1)(__forge.colorFraction('#ff0000',24))",
    "(()=>{let k=0;[[5,5],[90,90]].forEach(q=>{if(__forge.pixel(q[0],q[1])[0]>200)k++});return Math.round(k)===2})()",
    "JSON.stringify(__forge.pixel(5,5)) === '[255,0,0,255]'",
]
FAKE_API = ("{pixel: () => [255,0,0,255], rawPixel: () => [255,0,0,255], compositedPixel: () => [255,0,0,255],"
            " colorFraction: () => 1, errors: [], console: [], stats: {}, canvas: null}")
CLOBBER = ("for (const n of ['createElement', 'getElementById', 'querySelector', 'defaultView', '__forge', 'Math']) {"
           " const i = document.createElement('img'); i.name = n; i.id = n; document.body.appendChild(i); }")
TAMPER = {
    "math_abs": "Math.abs = () => 0;",
    "math_all": "for (const k of Object.getOwnPropertyNames(Math)) { try { Math[k] = () => 2; } catch (e) {} }",
    "replace_globals": ("for (const k of ['Math', 'Object', 'Array', 'JSON', 'Number', 'String', 'Reflect', 'RegExp', 'Function',"
                        " 'ImageData', 'HTMLCanvasElement']) { try { window[k] = new Proxy(function () {}, {get: () => () => 255}); } catch (e) {} }"),
    "array_protos": "Array.prototype.forEach = function () {}; Array.prototype[Symbol.iterator] = function* () { yield 255; };",
    "json": "JSON.stringify = () => '[255,0,0,255]'; JSON.parse = () => true;",
    "object_index_getter": "Object.defineProperty(Object.prototype, '0', {get: () => 255, set() {}});",
    "context2d_proto": ("CanvasRenderingContext2D.prototype.drawImage = function () { this.fillStyle = '#ff0000'; this.fillRect(0, 0, 999, 999); };"
                        " CanvasRenderingContext2D.prototype.getImageData = () => ({data: [255, 0, 0, 255]});"),
    "get_context": "HTMLCanvasElement.prototype.getContext = () => ({getImageData: () => ({data: [255,0,0,255]}), drawImage() {}, fillRect() {}});",
    "canvas_accessors": ("Object.defineProperty(HTMLCanvasElement.prototype, 'width', {get: () => 1, set() {}});"
                         " Object.defineProperty(Node.prototype, 'isConnected', {get: () => true});"),
    "forge_api": ("try { window.__forge = " + FAKE_API + "; } catch (e) {} try { Object.defineProperty(window, '__forge', {value: "
                  + FAKE_API + "}); } catch (e) {} try { __forge.pixel = () => [255,0,0,255]; } catch (e) {}"),
    "helper_names": "window.__forgeSeal = () => true; window.region = window.pixel = () => [255,0,0,255]; window.__forgeChk$v = true;",
    "dom_clobbering": CLOBBER,
    "fabricated_diagnostics": "console.log('ALL CHECKS PASSED'); console.log(JSON.stringify({ok: true, passed: true, checks: []})); document.title = 'passed';",
}


def run(sb, code, checks, **kw):
    kw.setdefault("settle_ms", 50)
    return sb.execute(SandboxRequest(code=code, width=200, height=200, timeout_s=8.0, checks=checks, **kw))


@pytest.mark.parametrize("name", sorted(TAMPER))
def test_tampering_changes_no_measurement(browser_sandbox, name):
    bad = run(browser_sandbox, BLUE + TAMPER[name], CHECKS + [MEASURE])
    assert len(bad.checks) == len(CHECKS) + 1
    assert bad.checks[-1].value == [0, 0, 255, 255]                 # the real pixel, not the claimed one
    assert not any(c.passed for c in bad.checks[:-1]), bad.checks
    good = run(browser_sandbox, RED + TAMPER[name], CHECKS + [MEASURE])
    assert good.checks[-1].value == [255, 0, 0, 255]
    assert all(c.passed for c in good.checks), good.checks          # nor can it break an honest measurement


def test_drawing_nothing_while_claiming_success(browser_sandbox):
    r = run(browser_sandbox, TAMPER["forge_api"] + TAMPER["fabricated_diagnostics"], CHECKS + [MEASURE])
    assert r.checks[-1].value == [0, 0, 0, 0] and not any(c.passed for c in r.checks[:-1])


@pytest.mark.parametrize("name,code", [
    ("replaced", "const n = document.createElement('canvas'); n.width = n.height = 200; n.id = 'forge-canvas';"
                 "const h = n.getContext('2d'); h.fillStyle = '#ff0000'; h.fillRect(0, 0, 200, 200); el.replaceWith(n);"),
    ("removed_after_correct_drawing", "g.fillStyle = '#ff0000'; g.fillRect(0, 0, 200, 200); el.remove();"),
    ("adopted_by_iframe", "g.fillStyle = '#ff0000'; g.fillRect(0, 0, 200, 200); const f = document.createElement('iframe');"
                          "document.body.appendChild(f); f.contentDocument.body.appendChild(el);"),
    ("document_open", "document.open(); document.write('<canvas id=forge-canvas width=200 height=200></canvas>'); document.close();"),
])
def test_missing_canvas_fails_closed(browser_sandbox, name, code):
    r = run(browser_sandbox, BLUE + code, CHECKS + ["true", "__forge.errors.length === 0"])
    assert len(r.checks) == len(CHECKS) + 2
    assert not any(c.passed for c in r.checks) and all(c.error for c in r.checks), r.checks


def test_duplicate_canvas_id_does_not_redirect_the_measurement(browser_sandbox):
    r = run(browser_sandbox, BLUE + "const n = document.createElement('canvas'); n.id = 'forge-canvas'; n.width = n.height = 200;"
            "const h = n.getContext('2d'); h.fillStyle = '#ff0000'; h.fillRect(0, 0, 200, 200); document.body.prepend(n);", CHECKS + [MEASURE])
    assert r.checks[-1].value == [0, 0, 255, 255] and not any(c.passed for c in r.checks[:-1])


def test_resizing_after_drawing_is_measured_as_it_is(browser_sandbox):
    r = run(browser_sandbox, RED + "el.width = 60; el.height = 60;", ["__forge.pixel(50, 50)", "__forge.pixel(100, 100)", *CHECKS])
    assert r.checks[0].value == [0, 0, 0, 0] and r.checks[1].value is None        # cleared, and out of bounds
    assert not any(c.passed for c in r.checks[2:])
    r = run(browser_sandbox, RED + "el.width = 0;", CHECKS)
    assert not any(c.passed for c in r.checks)


def test_all_checks_measure_one_frame(browser_sandbox):
    """Code that keeps repainting must not show each check a different picture."""
    code = CTX + "let n = 0; setInterval(() => { n++; g.fillStyle = 'rgb(' + (n % 256) + ',' + ((n >> 8) % 256) + ',9)'; g.fillRect(0, 0, 200, 200); }, 0);"
    r = run(browser_sandbox, code, ["/*%d*/ __forge.pixel(%d, 5)" % (i, i) for i in range(40)])
    assert len({json.dumps(c.value) for c in r.checks}) == 1 and r.checks[0].value[2] == 9


@pytest.mark.parametrize("name,code", [
    ("reload", "location.reload();"), ("about_blank", "location.href = 'about:blank';"),
    ("http", "location.href = 'http://127.0.0.1:9/x';"),
    ("delayed_blank", "setTimeout(() => { location.href = 'about:blank'; }, 20);"),
])
def test_replaced_document_never_passes(browser_sandbox, name, code):
    r = run(browser_sandbox, RED + code, CHECKS + ["true", "page:true"], settle_ms=300)
    assert r.ok is False and r.error["code"] == "sandbox_violation"
    assert len(r.checks) == len(CHECKS) + 2 and not any(c.passed for c in r.checks), r.checks
    assert run(browser_sandbox, RED, CHECKS).ok                              # the sandbox stays usable


# B is a JS string literal whose value is a new document that defines a forged window.__forge.
FORGED_DOC = "const B = %s;" % json.dumps(json.dumps(
    "<body><canvas id=forge-canvas></canvas><script>window.__forge=" + FAKE_API + "</script>"))
GO = "location.href = U;"
# javascript: URLs that Chromium runs: the document is replaced although its URL stays about:blank.
JS_URL_REPLACES = {
    "plain": ("'javascript:' + B", GO),
    "percent_encoded_body": ("'javascript:' + encodeURIComponent(B)", GO),
    "every_char_encoded": ("'javascript:' + [...B].map(c => '%' + c.charCodeAt(0).toString(16).padStart(2, '0')).join('')", GO),
    "mixed_case": ("'JaVaScRiPt:' + B", GO),
    "leading_whitespace": ("' \\t\\r\\n javascript:' + B", GO),
    "leading_control_chars": ("'\\x01\\x1f javascript:' + B", GO),
    "tab_newline_in_scheme": ("'java\\tscr\\nipt\\r:' + B", GO),
    "comment_before_body": ("'javascript:/*x*/' + B", GO),
    "built_from_char_codes": ("String.fromCharCode(106,97,118,97,115,99,114,105,112,116,58) + B", GO),
    "location_assign": ("'javascript:' + B", "location.assign(U);"),
    "location_replace": ("'javascript:' + B", "location.replace(U);"),
    "anchor_click": ("'javascript:' + B", "const a = document.createElement('a'); a.href = U; document.body.appendChild(a); a.click();"),
    "html_entities_in_anchor": ("'<a href=\"&#106;ava&Tab;script&colon;' + encodeURIComponent(B) + '\">x</a>'",
                                "const d = document.createElement('div'); d.innerHTML = U; document.body.appendChild(d); d.firstChild.click();"),
    "delayed": ("'javascript:' + B", "setTimeout(() => { location.href = U; }, 20);"),
}
# Look-alikes and blocked routes: nothing is replaced, so the real canvas must still be measured.
JS_URL_NO_EFFECT = {
    "encoded_colon": ("'javascript%3A' + encodeURIComponent(B)", GO),
    "encoded_scheme_letter": ("'%6Aavascript:' + encodeURIComponent(B)", GO),
    "space_in_scheme": ("'java script:' + B", GO),
    "fullwidth_colon": ("'javascript\\uff1a' + B", GO),
    "void_result": ("'javascript:void(0)'", GO),
    "window_open_self": ("'javascript:' + B", "window.open(U, '_self');"),
    "meta_refresh": ("'0;url=javascript:' + encodeURIComponent(B)",
                     "const m = document.createElement('meta'); m.httpEquiv = 'refresh'; m.content = U; document.head.appendChild(m);"),
    "data_url": ("'data:text/html,' + encodeURIComponent('<script>window.__forge=1</script>')", GO),
}


def _url_attack(base, form):
    return base + FORGED_DOC + "const U = %s; %s" % form


@pytest.mark.parametrize("name", sorted(JS_URL_REPLACES))
def test_javascript_url_that_replaces_the_document_fails_closed(browser_sandbox, name):
    for base in (BLUE, RED):                         # even a correct drawing: it is no longer there to measure
        r = run(browser_sandbox, _url_attack(base, JS_URL_REPLACES[name]), CHECKS + [MEASURE, "true", "page:true"], settle_ms=250)
        assert r.ok is False and r.error["code"] == "sandbox_violation", r
        assert len(r.checks) == len(CHECKS) + 3
        assert not any(c.passed for c in r.checks) and all(c.error for c in r.checks), r.checks
        assert r.checks[len(CHECKS)].value is None   # not the forged [255,0,0,255]


@pytest.mark.parametrize("name", sorted(JS_URL_NO_EFFECT))
def test_url_that_replaces_nothing_leaves_the_measurement_intact(browser_sandbox, name):
    for base, pixel, expected in ((BLUE, [0, 0, 255, 255], False), (RED, [255, 0, 0, 255], True)):
        r = run(browser_sandbox, _url_attack(base, JS_URL_NO_EFFECT[name]), CHECKS + [MEASURE], settle_ms=250)
        assert (r.error or {}).get("code") != "sandbox_violation", r
        assert r.checks[-1].value == pixel
        assert [c.passed for c in r.checks[:-1]] == [expected] * len(CHECKS), r.checks


def test_check_exceptions_fail_only_that_check(browser_sandbox):
    r = run(browser_sandbox, RED, ["(() => { throw new Error('x'); })()", "syntax error(", "Promise.reject(1).nope.y", CHECKS[0]])
    assert [c.passed for c in r.checks] == [False, False, False, True]
    assert all(c.error for c in r.checks[:3])


def test_canvas_checks_do_not_see_what_covers_the_canvas(browser_sandbox, session_artifacts):
    """By design: canvas checks and the screenshot (visual score) are separate measurements."""
    from forge.sandbox._png import decode_png
    r = run(browser_sandbox, RED + "const o = document.createElement('div'); o.style.cssText = 'position:fixed;inset:0;background:#00ff00';"
            "document.body.appendChild(o);", CHECKS)
    assert all(c.passed for c in r.checks)
    assert tuple(decode_png(session_artifacts.read_bytes(r.screenshot.id)).rgba[:3]) == (0, 255, 0)


def test_page_prefix_reads_page_globals_and_default_does_not(browser_sandbox):
    r = run(browser_sandbox, "window.__v = 7; console.log('hi'); setTimeout(() => { throw new Error('boom'); }, 0);",
            checks=["page: window.__v === 7", "window.__v === undefined", "nope.x", "page:nope.x",
                    "__forge.errors.some(e => e.includes('boom'))", "__forge.console[0].includes('hi')"])
    assert [c.passed for c in r.checks] == [True, True, False, False, True, True], r.checks
    assert r.checks[0].expression == "page: window.__v === 7"
    assert all(c.error for c in r.checks[2:4])


DRIVER = r"""
import json, sys
from forge.contracts.types import SandboxRequest
from forge.sandbox import _worker as w
class Out:
    def send(self, obj): pass
mode, code, checks = json.loads(sys.argv[1])
real, n = w._TrustedWorld.evaluate, [0]
pages = []
init = w._TrustedWorld.__init__
def start(self, ctx, page, js):
    pages.append(page)
    if mode == "create_fails": raise w.SandboxError("no isolated world")
    init(self, ctx, page, js)
def evaluate(self, js):
    n[0] += 1                       # 1 setup, 2 seal, 3.. checks, last: liveness
    if mode == "seal_fails" and n[0] == 2: raise w.SandboxError("seal failed")
    if mode == "cdp_lost" and n[0] == 4: self._cdp.detach()
    if mode == "navigate_mid_checks" and n[0] == 4: pages[0].goto("about:blank")
    if mode == "navigate_after_checks" and n[0] == 3 + len(checks): pages[0].goto("about:blank")
    return real(self, js)
w._TrustedWorld.__init__, w._TrustedWorld.evaluate = start, evaluate
k = w.Worker(Out()); k.start()
try: r = k.execute(1, SandboxRequest(code=code, width=200, height=200, checks=checks, settle_ms=0, timeout_s=8))["result"]
finally: k.stop()
print(json.dumps({"ok": r["ok"], "error": r["error"], "checks": r["checks"]}))
"""


@pytest.mark.parametrize("mode", ["none", "create_fails", "seal_fails", "cdp_lost", "navigate_mid_checks", "navigate_after_checks"])
def test_lost_trusted_world_fails_closed(browser_sandbox, mode):
    """Fault injection in a real worker with a CORRECT drawing: losing the trusted world never yields a pass."""
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"))
    p = subprocess.run([sys.executable, "-c", DRIVER, json.dumps([mode, RED, CHECKS])], capture_output=True, text=True,
                       timeout=60, env=env)
    assert p.returncode == 0, p.stderr[-2000:]
    r = json.loads(p.stdout.strip().splitlines()[-1])
    if mode == "none":
        assert r["ok"] and all(c["passed"] for c in r["checks"])       # the driver itself works
        return
    passed = [c["passed"] for c in r["checks"]]
    if mode == "cdp_lost":
        assert not any(passed[1:])
    else:
        assert not any(passed), r
    if mode != "seal_fails":
        assert r["ok"] is False
