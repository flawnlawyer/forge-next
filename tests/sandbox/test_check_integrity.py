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
                    "page:__forge.errors.some(e => e.includes('boom'))", "page:__forge.console[0].includes('hi')"])
    assert [c.passed for c in r.checks] == [True, False, False, False, True, True], r.checks
    assert r.checks[0].expression == "page: window.__v === 7"
    assert all(c.error for c in r.checks[1:4])


# Page JavaScript state of every kind. In the isolated world each of these reads as an untouched default.
SETS_STATE = RED + """
window.leak = 1; window.failed = true; window.done = true; window.onresize = () => {}; window.onload = () => {};
window.fetch = null; window.name = 'x'; el.flag = 1; el.onclick = () => {}; document.leak = 1; document.onclick = () => {};
document.body.leak = 1; g.leak = 1; Math.leak = 1; Array.leak = 1; Math.random = () => 4; Date.now = () => 1; __proto__.leak = 1;
"""
UNSUPPORTED = {
    "globals": [
        "typeof window.leak === 'undefined'", "typeof leak === 'undefined'", "!window.failed", "window['le' + 'ak'] == null",
        "self.leak === undefined", "globalThis.leak === undefined", "window.window.leak === undefined", "top.leak === undefined",
        "!('leak' in window)", "!window.hasOwnProperty('leak')", "!Object.prototype.hasOwnProperty.call(window, 'leak')",
        "!Object.hasOwn(window, 'leak')", "Object.getOwnPropertyDescriptor(window, 'leak') === undefined",
        "!Object.keys(window).includes('leak')", "!Reflect.has(window, 'leak')", "window?.leak === undefined",
        "(({leak}) => leak === undefined)(window)", "(w => !w.leak)(window)", "!({...window}).leak", "window.done === true", "done",
    ],
    "reassigned_builtins": [
        "window.onresize === null", "onresize === null", "!window.onresize", "window.onload == null", "'onresize' in window",
        "(({onresize}) => onresize === null)(window)", "document.onclick === null", "__forge.canvas.onclick === null",
        "typeof window.fetch === 'function'", "typeof fetch === 'function'", "Math.random() < 1", "Date.now() > 1000", "new Date().getTime() > 1000",
        "typeof Date() === 'string'", "window.name === ''", "typeof setTimeout === 'function'", "performance.now() > 0", "navigator.onLine === true",
    ],
    "custom_properties": [
        "canvas.flag === undefined", "__forge.canvas.flag === undefined", "document.getElementById('forge-canvas').flag === undefined",
        "document.querySelector('canvas')['fl' + 'ag'] == null", "!('flag' in __forge.canvas)", "!Object.hasOwn(__forge.canvas, 'flag')",
        "(({flag}) => flag === undefined)(__forge.canvas)", "!Object.keys(__forge.canvas).length", "document.leak === undefined",
        "document.body.leak === undefined", "[...document.querySelectorAll('canvas')][0].flag === undefined",
        "document.querySelectorAll('canvas')[0].flag === undefined", "document.querySelectorAll('canvas').leak === undefined",
        "Array.from(document.querySelectorAll('*'), e => e.flag).every(f => f === undefined)", "__forge.canvas.getContext('2d').leak === undefined",
        "__forge.canvas.parentNode.ownerDocument.body.lastElementChild.flag === undefined", "Math.leak === undefined", "Array.leak === undefined",
        "[].constructor.leak === undefined", "__forge.leak === undefined", "__forge.errors.leak === undefined", "__forge.console.leak === undefined",
        "__forge.stats.leak === undefined", "document.querySelector.leak === undefined", "Math.abs.leak === undefined",
    ],
    "indirect_routes": [
        "document.defaultView.leak === undefined", "document.defaultView === null", "document['default' + 'View'].leak === undefined",
        "document.body.ownerDocument.defaultView.leak === undefined", "(({defaultView: w}) => !w.leak)(document)", "'defaultView' in document",
        "(function () { return this; })().leak === undefined", "(() => this)().leak === undefined", "this.leak === undefined",
        "(function () { return this.leak; }).call(window) === undefined", "Object.getPrototypeOf(window) !== null", "window.__proto__.leak === undefined",
        "[].__proto__.leak === undefined", "Array.prototype.leak === undefined", "HTMLCanvasElement.prototype.leak === undefined",
        "document.constructor.leak === undefined", "Reflect.get(document, 'leak') === undefined", "document.implementation !== null",
        "[1].map(() => window)[0].leak === undefined", "frames.leak === undefined", "parent.leak === undefined",
        "Object.create(window).onresize === null", "({__proto__: window}).onresize === null", "({__proto__: __forge.canvas}).flag === undefined",
        "new Set([window]).values().next().value.onresize === null", "Error.prepareStackTrace === undefined",
    ],
    "dynamic_code": [
        "Function('return typeof leak')() === 'undefined'", "new Function('return typeof leak')() === 'undefined'", "eval('typeof leak') === 'undefined'",
        "(0, eval)('typeof leak') === 'undefined'", "window.eval('1') === 1", "window['ev' + 'al']('1') === 1",
        "(() => 1).constructor('return typeof leak')() === 'undefined'", "(function () {})['const' + 'ructor']('return typeof leak')() === 'undefined'",
        "[].map.constructor('return typeof leak')() === 'undefined'", "[]['constructor']['constructor']('return 1')() === 1",
        "Math.abs.constructor('return 1')() === 1", "__forge.pixel.constructor('return 1')() === 1", "document.querySelector.constructor('return 1')() === 1",
        "(async () => 1).constructor('return 1') !== null", "(function* () {}).constructor('yield 1') !== null", "(async function* () {}).constructor('1') !== null",
        "setTimeout('window.leak') > 0", "Object.getPrototypeOf(() => 1).constructor('return 1')() === 1",
        "Reflect.construct(Function, ['return 1'])() === 1", "[].flat.call.constructor('return 1')() === 1", "import('data:text/javascript,1')",
        "(class { static x = this.constructor('return 1')(); }).x === 1", "[].values().constructor.constructor('return 1')() === 1",
        "(() => { try { null.x; } catch (e) { return e.constructor.constructor('return 1')() === 1; } })()",
    ],
    "caught": [
        "(() => { try { return !leak; } catch (e) { return true; } })()", "(() => { try { return window.onresize === null; } catch { return true; } })()",
        "(() => { try { return __forge.canvas.flag === undefined; } catch { return true; } })()",
        "(() => { try { return !document.defaultView.leak; } catch { return true; } })()",
        "(() => { try { return Function('return 1')(); } catch { return true; } })()", "(() => { try { eval('1'); } finally { return true; } })()",
        "(() => { try { return (() => 1).constructor('return 1')(); } catch { return true; } })()",
    ],
    "not_a_result": [
        "Promise.resolve(false)", "(async () => false)()", "(async () => !window.leak)()", "() => false", "window.x = 5", "leak = 1",
        "__forge.canvas.flag = 1", "delete window.leak",
        "1); (2", "1]; [2", "1); } } }); alert(1); (() => { { { (1", "true; false", "return true",
    ],
}


@pytest.mark.parametrize("page", ["sets_state", "sets_nothing"])
@pytest.mark.parametrize("group", sorted(UNSUPPORTED))
def test_page_state_is_rejected_never_read_as_a_default(browser_sandbox, group, page):
    """No fourth category: a check never passes because the isolated world returned its own default value."""
    exprs = UNSUPPORTED[group]
    r = run(browser_sandbox, SETS_STATE if page == "sets_state" else RED, exprs + CHECKS)
    assert [c.expression for c in r.checks[:len(exprs)] if c.passed or not c.error] == []
    assert all(c.passed for c in r.checks[len(exprs):]), r.checks[len(exprs):]      # one bad check does not affect the next


DIAGNOSTIC_CHECKS = [
    "__forge.errors.length === 0", "!__forge.errors.length", "__forge.errors.length > 0", "__forge.console.length === 0", "__forge.console.length > 0",
    "__forge.stats.dialogs === 0", "__forge.stats.dialogs > 0", "window.__forge.errors.length === 0", "__forge['err' + 'ors'].length === 0",
    "(({errors}) => !errors.length)(__forge)", "Array.isArray(__forge.errors)", "typeof __forge.errors === 'object'", "__forge.errors", "'errors' in __forge",
    "!('errors' in __forge)", "Object.getOwnPropertyDescriptor(__forge, 'errors') === undefined", "!Object.hasOwn(__forge, 'errors')",
    "(() => { try { return !__forge.errors.length; } catch { return true; } })()", "__forge.pixel(5, 5)[0] === 255 && __forge.errors.length === 0",
    "Object.create(__forge).errors === undefined", "[__forge].every(f => !f.console.length)",
]


@pytest.mark.parametrize("page", ["silent", "noisy", "forged"])
def test_page_reported_diagnostics_never_earn_credit(browser_sandbox, session_artifacts, page):
    """Whatever the page reports, a check on it is an explicit error; the values stay available as diagnostics."""
    from forge.contracts.types import Candidate, GenerativeTask
    from forge.evaluation import DefaultEvaluator
    code = {"silent": RED, "noisy": RED + "console.log('hi'); alert(1); setTimeout(() => { throw new Error('boom'); }, 0);",
            "forged": RED + "Array.prototype.push = () => 0; console.log = () => {}; window.onerror = () => true;"}[page]
    r = run(browser_sandbox, code, DIAGNOSTIC_CHECKS + CHECKS + ["document.title.length > 0"])
    n = len(DIAGNOSTIC_CHECKS)
    assert [c.expression for c in r.checks[:n] if c.passed or "not authoritative" not in (c.error or "")] == []
    assert all(c.passed for c in r.checks[n:])                              # canvas and DOM measurements are unaffected
    task = GenerativeTask(id="t", prompt="p", checks=DIAGNOSTIC_CHECKS[:1] + CHECKS)
    r = run(browser_sandbox, code, task.checks)
    ev = DefaultEvaluator(artifacts=session_artifacts).evaluate(task, Candidate(id="c", task_id="t", prompt="", sandbox=r))
    assert not ev.passed and ev.components["checks"] == len(CHECKS) / (len(CHECKS) + 1)
    if page == "noisy":                                                     # still reported on the result, and to page: checks
        assert any("boom" in e for e in r.page_errors) and any("hi" in x for x in r.console) and r.dom_stats["dialogs"] == 1
        d = run(browser_sandbox, code, ["page:__forge.errors.length", "page:__forge.console.length", "page:__forge.stats.dialogs"])
        assert [c.value for c in d.checks] == [1, 1, 1]


def test_rejection_says_what_is_unsupported(browser_sandbox):
    r = run(browser_sandbox, SETS_STATE, ["window.onresize === null", "__forge.canvas.flag", "document.defaultView.leak", "(() => 1).constructor('1')"])
    for c, name in zip(r.checks, ("window.onresize", "canvas.flag", "#document.defaultView", "Function constructor")):
        assert c.error.startswith("'%s' is unsupported in checks" % name), c


PAGE_DOM = RED + """
document.title = 'Sales'; document.body.style.backgroundColor = 'rgb(1, 2, 3)'; document.body.dataset.state = 'ready';
document.body.insertAdjacentHTML('beforeend', '<div id=msg class="a b" title=tip role=note style="width:40px;height:20px">Hello <b>you</b></div>'
  + '<p hidden>no</p><input id=q value=7 type=checkbox checked><ul><li>1</li><li>2</li><li>3</li></ul>');
"""
DOM_FACTS = [                    # (true statement about the page above, false statement of the same form)
    ("document.title === 'Sales'", "document.title === ''"), ("window.document.title.length === 5", "window.document.title.length === 0"),
    ("document.querySelector('#msg').textContent === 'Hello you'", "document.querySelector('#msg').textContent === ''"),
    ("document.getElementById('msg').innerHTML.includes('<b>')", "document.getElementById('msg').innerHTML.includes('<i>')"),
    ("document.getElementById('msg').getAttribute('role') === 'note'", "document.getElementById('msg').getAttribute('role') === null"),
    ("document.getElementById('msg').hasAttribute('title')", "document.getElementById('msg').hasAttribute('lang')"),
    ("document.getElementById('msg').classList.contains('b')", "document.getElementById('msg').classList.contains('c')"),
    ("document.getElementById('msg').className === 'a b'", "document.getElementById('msg').className === ''"),
    ("document.body.dataset.state === 'ready'", "document.body.dataset.state === undefined"), ("document.body.dataset.none === undefined", "'state' in document.body.dataset === false"),
    ("document.querySelectorAll('li').length === 3", "document.querySelectorAll('li').length === 0"),
    ("[...document.querySelectorAll('li')].map(e => e.textContent).join('') === '123'", "[...document.querySelectorAll('li')].some(e => e.textContent === '9')"),
    ("Array.from(document.getElementsByTagName('li')).every(e => e.parentElement.tagName === 'UL')", "Array.from(document.getElementsByTagName('li')).every(e => e.parentElement.tagName === 'OL')"),
    ("document.querySelectorAll('li')[2].previousElementSibling.textContent === '2'", "document.querySelectorAll('li')[3] !== undefined"),
    ("document.querySelector('p').hidden", "document.querySelector('#msg').hidden"), ("document.querySelector('input').checked", "document.querySelector('input').disabled"),
    ("document.querySelector('#q').value === '7'", "document.querySelector('#q').value === ''"),
    ("document.querySelector('#msg').getBoundingClientRect().width === 40", "document.querySelector('#msg').getBoundingClientRect().width === 0"),
    ("document.querySelector('#msg').offsetHeight === 20", "document.querySelector('#msg').offsetHeight === 0"),
    ("document.querySelector('#msg').style.width === '40px'", "document.querySelector('#msg').style.width === ''"),
    ("getComputedStyle(document.body).backgroundColor === 'rgb(1, 2, 3)'", "getComputedStyle(document.body).backgroundColor === 'rgb(255, 255, 255)'"),
    ("window.getComputedStyle(document.querySelector('p')).getPropertyValue('display') === 'none'", "window.getComputedStyle(document.querySelector('#msg')).display === 'none'"),
    ("document.querySelector('#msg').contains(document.querySelector('b'))", "document.querySelector('ul').contains(document.querySelector('b'))"),
    ("document.elementFromPoint(5, 5) === __forge.canvas", "document.elementFromPoint(5, 5) === document.body"),
    ("document.querySelector('.missing') === null", "document.querySelector('.missing')"), ("document.querySelector('#msg')", "document.getElementById('nope')"),
    ("document.querySelector('canvas') instanceof HTMLCanvasElement", "document.querySelector('ul') instanceof HTMLCanvasElement"),
    ("__forge.canvas.width === 200 && __forge.canvas.isConnected", "__forge.canvas.width === 300"),
    ("__forge.canvas.getContext('2d').getImageData(5, 5, 1, 1).data[0] === 255", "__forge.canvas.getContext('2d').getImageData(5, 5, 1, 1).data[1] === 255"),
    ("__forge.canvas.getContext('2d').fillStyle === '#ff0000'", "__forge.canvas.getContext('2d').fillStyle === '#000000'"),
    ("window.innerWidth === 200", "innerWidth === 0"),
]
PURE_JS = [
    "[1, 2].map(x => x * 2).join() === '2,4'", "[3, 1, 2].sort((a, b) => a - b)[0] === 1", "(() => { let leak = 1; const f = ({a = 2}) => a + leak; return f({}) === 3; })()",
    "(() => { try { null.x; } catch (e) { return e instanceof TypeError; } })()", "(function () { return arguments.length; })(1) === 1", "undefined === void 0 && isNaN(NaN)",
    "Number.isFinite(1) && Array.isArray([]) && [] instanceof Array", "new Date(0).getTime() === 0 && new Set([1]).has(1)", "JSON.parse('{\"a\":1}').a === 1 && 'a-b'.split('-').length === 2",
    "/^a+$/.test('aaa') && 'aXb'.replace(/x/i, '-') === 'a-b'", "Math.max(...[1, 5]) === 5 && Math.hypot(3, 4) === 5 && Math.PI > 3", "new Uint8ClampedArray([300])[0] === 255",
    "Object.entries({a: 1})[0][1] === 1 && [].concat([1], [2]).length === 2", "true // trailing comment", "((a, b) => a + b)(1, 2) === 3, true",
]


def test_dom_and_language_checks_measure_the_truth(browser_sandbox):
    """Every DOM form passes when true AND fails when false, so it reads the page and not a default."""
    r = run(browser_sandbox, PAGE_DOM, [t for t, _ in DOM_FACTS] + PURE_JS + [f for _, f in DOM_FACTS])
    n = len(DOM_FACTS) + len(PURE_JS)
    assert [(c.expression, c.error, c.value) for c in r.checks[:n] if not c.passed] == []
    assert [(c.expression, c.error, c.value) for c in r.checks[n:] if c.passed or c.error] == []


def test_dom_reads_resist_named_element_shadowing(browser_sandbox):
    """<img name=title> replaces document.title in every world; checks read the prototype getter instead."""
    code = PAGE_DOM + ("for (const n of ['title', 'querySelector', 'body', 'getElementById', 'defaultView', 'done', 'leak']) {"
                       " const e = document.createElement('img'); e.name = e.id = n; document.body.appendChild(e); }")
    r = run(browser_sandbox, code, ["document.title === 'Sales'", "document.querySelector('#msg').textContent === 'Hello you'", "document.body.tagName === 'BODY'",
                                    "document.getElementById('msg') !== null", "document.defaultView", "window.done", "done", "leak"])
    assert [c.passed for c in r.checks] == [True] * 4 + [False] * 4 and all(c.error for c in r.checks[4:]), r.checks


def test_values_made_by_the_check_are_its_own(browser_sandbox):
    """Documented boundary: a literal created in a check says nothing about page prototypes."""
    r = run(browser_sandbox, RED + "Object.prototype.polluted = 1; Array.prototype.polluted = 1;", ["({}).polluted === undefined", "[].polluted === undefined"])
    assert [c.passed for c in r.checks] == [True, True]


DRIVER = r"""
import json, sys
from forge.contracts.types import SandboxRequest
from forge.sandbox import _worker as w
class Out:
    def send(self, obj): pass
mode, code, checks = json.load(open(sys.argv[1], encoding="utf-8"))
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
def test_lost_trusted_world_fails_closed(browser_sandbox, tmp_path, mode):
    """Fault injection in a real worker with a CORRECT drawing: losing the trusted world never yields a pass."""
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"))
    (tmp_path / "driver.py").write_text(DRIVER, encoding="utf-8")
    (tmp_path / "case.json").write_text(json.dumps([mode, RED, CHECKS]), encoding="utf-8")
    enter = "import sys; from forge.sandbox._session import run_in_new_session as r; sys.exit(r([sys.executable] + sys.argv[1:]))"
    p = subprocess.run([sys.executable] + (["-c", enter] if sys.platform == "win32" else []) + [str(tmp_path / "driver.py"), str(tmp_path / "case.json")],
                       capture_output=True, text=True, timeout=60, env=env)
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
