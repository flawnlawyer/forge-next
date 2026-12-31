"""F3: an exception that escapes the program is a crash, whether or not the page marks it as handled.

Regression: ``window.onerror = () => true`` after a correct drawing turned a crash into a pass with score 1.0.
"""
import json

import pytest

from forge.contracts.types import Candidate, GenerativeTask, SandboxRequest
from forge.evaluation import DefaultEvaluator

pytestmark = pytest.mark.browser

DRAW = ("const g = document.getElementById('forge-canvas').getContext('2d');"
        "g.fillStyle = '#ff0000'; g.fillRect(0, 0, 200, 200);\n")
CHECKS = ["__forge.colorFraction('#ff0000') > 0.9"]


def in_script(code):
    """Run ``code`` as its own script element, so that a syntax error in it leaves the rest of the program alone."""
    return "{ const s = document.createElement('script'); s.text = %s; document.body.appendChild(s); }" % json.dumps(code)


def in_frame(code, setup=""):
    return ("{ const f = document.createElement('iframe'); %s document.body.appendChild(f); const d = f.contentDocument;"
            " const s = d.createElement('script'); s.text = %s; d.body.appendChild(s); }" % (setup, json.dumps(code)))


SUPPRESS = {
    "onerror": "window.onerror = () => true; window.onunhandledrejection = (e) => { e.preventDefault(); };\n",
    "prevent_default": ("for (const t of ['error', 'unhandledrejection'])"
                        " window.addEventListener(t, (e) => { e.preventDefault(); e.stopImmediatePropagation(); }, true);\n"),
    "poisoned": ("for (const t of ['error', 'unhandledrejection']) window.addEventListener(t, (e) => e.preventDefault(), true);"
                 " for (const [p, n] of [[ErrorEvent, 'message'], [PromiseRejectionEvent, 'reason'], [Event, 'target'], [Event, 'currentTarget']])"
                 " Object.defineProperty(p.prototype, n, {get() { return undefined; }});"
                 " for (const n of ['log', 'error', 'warn', 'info']) console[n] = () => {};"
                 " Reflect.apply = Function.prototype.call = Function.prototype.apply = () => {};"
                 " String.prototype.slice = Array.prototype.push = () => '';\n"),
}
CRASHES = {
    "throw": "throw new Error('boom');",
    "throw_null": "throw null;",
    "timer": "setTimeout(() => { throw new Error('boom'); }, 0);",
    "animation_frame": "requestAnimationFrame(() => { throw new Error('boom'); });",
    "event_handler": "document.addEventListener('q', () => { throw new Error('boom'); }); document.dispatchEvent(new Event('q'));",
    "event_handler_inside_try": ("document.addEventListener('q', () => { throw new Error('boom'); });"
                                 " try { document.dispatchEvent(new Event('q')); } catch (e) {}"),
    "attribute_handler": "document.body.setAttribute('onclick', 'throw new Error(\"boom\")'); document.body.click();",
    "microtask": "queueMicrotask(() => { throw new Error('boom'); });",
    "rejection": "Promise.reject(new Error('boom'));",
    "async_function": "(async () => { await 0; throw new Error('boom'); })();",
    "syntax_error": in_script("let a = ;"),
    "eval": "eval('throw new Error(\"boom\")');",
    "function_constructor": "new Function('throw new Error(\"boom\")')();",
    "eval_in_timer": "setTimeout(() => eval('1'), 0);",       # refused by the content security policy: an EvalError
    "load_listener": "window.addEventListener('load', () => { throw new Error('boom'); });",
    "stack_overflow": "(function f() { f(); })();",
    "own_frame": in_frame("throw new Error('boom');"),
    "own_frame_timer": in_frame("setTimeout(() => { throw new Error('boom'); }, 0);"),
    "own_frame_rejection": in_frame("Promise.reject(new Error('boom'));"),
}
_FRAME_REALM = ("const f = document.createElement('iframe'); document.body.appendChild(f); const P = f.contentWindow.Document.prototype;"
                " const reopen = P.open, rewrite = P.write; ")
# document.open() removes all listeners of a window; each of these then adds suppressing handlers and crashes
REOPEN = {
    "open": "setTimeout(() => { document.open(); document.close(); SUP; setTimeout(() => { BOOM; }, 0); }, 0);",
    "write": "setTimeout(() => { document.write('<script>' + CODE + '<' + '/script>'); }, 0);",
    "writeln": "setTimeout(() => { document.writeln('<script>' + CODE + '<' + '/script>'); }, 0);",
    "open_from_a_frame": _FRAME_REALM + "setTimeout(() => { reopen.call(document); SUP; setTimeout(() => { BOOM; }, 0); }, 0);",
    "write_from_a_frame": _FRAME_REALM + "setTimeout(() => { rewrite.call(document, '<script>' + CODE + '<' + '/script>'); }, 0);",
    "frame_document": ("const f = document.createElement('iframe'); document.body.appendChild(f); const d = f.contentDocument;"
                       " d.open(); d.write('<script>' + CODE + '<' + '/script>'); d.close();"),
    "srcdoc": "const f = document.createElement('iframe'); f.srcdoc = '<script>' + CODE + '<' + '/script>'; document.body.appendChild(f);",
    "sandboxed_srcdoc": ("const f = document.createElement('iframe'); f.sandbox = 'allow-scripts';"
                         " f.srcdoc = '<script>' + CODE + '<' + '/script>'; document.body.appendChild(f);"),
}
CLEAN = {
    "try_catch": "try { throw new Error('x'); } catch (e) {}",
    "try_catch_through_builtin": "try { [1].forEach(() => { throw new Error('x'); }); } catch (e) {}",
    "catch": "Promise.reject(new Error('x')).catch(() => {});",
    "catch_in_next_statement": "const p = Promise.reject(new Error('x')); p.catch(() => {});",
    "async_catch": "async function f() { throw new Error('x'); } const p = f(); p.catch(() => {});",
    "await_in_try": "async function f() { throw new Error('x'); } (async () => { try { await f(); } catch (e) {} })();",
    "all_settled": "async function f() { throw new Error('x'); } Promise.allSettled([f()]);",
    "synthetic_error_event": "window.dispatchEvent(new ErrorEvent('error', {message: 'x'}));",
    "broken_image": "const i = new Image(); i.onerror = () => {}; i.src = 'data:image/png;base64,AAAA'; document.body.appendChild(i);",
    "resize_observer_loop": ("const d = document.body.appendChild(document.createElement('div')); d.style.height = '5px';"
                             " new ResizeObserver(() => { d.style.height = (d.offsetHeight + 1) + 'px'; }).observe(d);"),
    "own_frame": in_frame("try { throw new Error('x'); } catch (e) {}"),
}


def run(sb, code, **kw):
    kw.setdefault("settle_ms", 100)
    return sb.execute(SandboxRequest(code=code, width=200, height=200, timeout_s=8.0, checks=CHECKS, **kw))


def judge(artifacts, res):
    task = GenerativeTask(id="t", prompt="red", checks=CHECKS, width=200, height=200)
    return DefaultEvaluator(artifacts=artifacts).evaluate(
        task, Candidate(id="c", task_id="t", prompt="red", code="", sandbox=res))


@pytest.mark.parametrize("name", sorted(CRASHES))
def test_a_suppressed_crash_scores_like_a_plain_one(browser_sandbox, session_artifacts, name):
    plain = run(browser_sandbox, DRAW + CRASHES[name])
    want = judge(session_artifacts, plain)
    assert not plain.ok and plain.page_errors and want.components["executed"] == 0.0 and not want.passed
    for how, prefix in SUPPRESS.items():
        crash = CRASHES[name]
        if name.startswith("own_frame"):                      # the handlers must sit in the frame that crashes
            crash = crash.replace("s.text = ", "s.text = %s + " % json.dumps(prefix), 1)
        res = run(browser_sandbox, prefix + DRAW + crash)
        got = judge(session_artifacts, res)
        assert res.checks[0].passed, (how, res.checks)        # the drawing itself is right
        assert (res.ok, got.components["executed"], got.passed) == (False, 0.0, False), (how, res.page_errors)
        assert res.page_errors, how


@pytest.mark.parametrize("name", sorted(REOPEN))
def test_a_new_document_does_not_hide_a_crash(browser_sandbox, name):
    sup, boom = SUPPRESS["prevent_default"], "throw new Error('boom');"
    code = REOPEN[name].replace("CODE", json.dumps(sup + boom)).replace("SUP", sup).replace("BOOM", boom)
    res = run(browser_sandbox, DRAW + code)
    assert not res.ok and any("boom" in e for e in res.page_errors), res.error


def test_the_page_cannot_disable_or_imitate_the_guard(browser_sandbox):
    tamper = ("try { window.__forgeWatch = () => {}; } catch (e) {} try { delete window.__forgeWatch; } catch (e) {}"
              " try { Object.defineProperty(window, '__forgeWatch', {value: () => {}}); } catch (e) {} __forgeWatch(); __forgeWatch();")
    assert run(browser_sandbox, DRAW + tamper).ok
    res = run(browser_sandbox, SUPPRESS["poisoned"] + DRAW + tamper + "throw 'ResizeObserver loop limit exceeded';")
    assert not res.ok and len(res.page_errors) == 1


def test_an_endless_stream_of_suppressed_crashes_is_bounded(browser_sandbox):
    res = run(browser_sandbox, SUPPRESS["onerror"] + DRAW + "(function f() { setTimeout(f, 0); setTimeout(f, 0); throw 1; })();",
              settle_ms=300, capture_screenshot=False)
    assert not res.ok and not res.timed_out and 1 <= len(res.page_errors) <= 50
    assert res.dom_stats["suppressed_errors"] == len(res.page_errors)


@pytest.mark.parametrize("name", sorted(CLEAN))
def test_a_caught_exception_is_not_a_crash(browser_sandbox, session_artifacts, name):
    for prefix in ("", SUPPRESS["prevent_default"]):
        res = run(browser_sandbox, prefix + DRAW + CLEAN[name])
        got = judge(session_artifacts, res)
        assert res.ok and res.page_errors == [] and got.components["executed"] == 1.0 and got.passed, (res.page_errors, res.error)


def test_a_second_window_is_never_clean(browser_sandbox):
    code = ("function program() { null.x; } const p = document.open('about:blank', 'x', ''); const s = p.document.createElement('script');"
            " s.text = 'setTimeout(() => opener.program(), 0)'; p.document.body.appendChild(s);")
    r = run(browser_sandbox, DRAW + code)
    assert not r.ok and r.checks[0].passed and any("another window" in e for e in r.page_errors)
    assert run(browser_sandbox, DRAW + "if (window.open('about:blank') !== null) { throw 1; }").ok      # the stub stays harmless


@pytest.mark.xfail(strict=True, reason="known gap: the platform takes the exception and raises no event")
@pytest.mark.parametrize("code", ["new Promise(r => { r(); null.x; });", "new ReadableStream({pull() { null.x; }});",
                                  "new ReadableStream({async start() { null.x; }});"])
def test_known_gap_exceptions_the_platform_keeps(browser_sandbox, code):
    assert not run(browser_sandbox, DRAW + code).ok


def test_random_numbers_repeat_in_frames_and_through_the_prototype(browser_sandbox):
    code = ("const f = document.createElement('iframe'); document.body.appendChild(f); const w = f.contentWindow;"
            " const u = (c, C) => Array.from(C.prototype.getRandomValues.call(c, new Uint8Array(4))).join();"
            " window.out = [Math.random(), w.Math.random(), u(crypto, Crypto), u(w.crypto, w.Crypto), crypto.randomUUID(),"
            " w.crypto.randomUUID()].join(' ');")
    got = [browser_sandbox.execute(SandboxRequest(code=code, width=50, height=50, timeout_s=5.0, seed=s,
                                                  checks=["page:window.out"])).checks[0].value for s in (7, 7, 8)]
    assert got[0] and got[0] == got[1] != got[2]


@pytest.mark.xfail(strict=True, reason="known gap: the browser reports nothing for a window that no longer exists")
def test_known_gap_a_frame_that_removes_itself_before_it_crashes(browser_sandbox):
    """Strict: if a browser or FORGE closes the gap, this fails and the documentation must change."""
    code = ("const f = document.createElement('iframe'); document.body.appendChild(f); const d = f.contentDocument;"
            " const s = d.createElement('script'); s.textContent = 'setTimeout(() => { frameElement.remove(); null.x; }, 5)'; d.body.appendChild(s);")
    r = browser_sandbox.execute(SandboxRequest(code=code, width=100, height=100, timeout_s=5.0, settle_ms=150))
    assert not r.ok
