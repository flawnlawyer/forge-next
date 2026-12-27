"""The harness page that hosts untrusted generated JavaScript.

The page never contains the user code. The code is injected after load by the worker as a
*value* (``page.evaluate(RUN_USER_CODE_JS, code)`` → a script element whose ``.text`` is set),
so no sequence in the code (``</script>``, ``<!--`` ...) can break out of the HTML.

Only numbers produced by Python (validated ints/floats) are interpolated into the page.
"""
from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Tuple

from forge.contracts.errors import ValidationError
from forge.contracts.types import SandboxRequest

MAX_DIM = 4096

CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
       "img-src data: blob:; base-uri 'none'; form-action 'none'; worker-src 'none'; "
       "frame-src 'none'; object-src 'none'; media-src 'none'; font-src 'none'; connect-src 'none'")

# Marker prefix the prelude uses (via the *original* console.error) to report blocked attempts;
# the worker turns such console messages into ``blocked_requests`` entries.
BLOCKED_MARKER = "[forge-blocked]"

# Shared by the page prelude and the trusted world, so both measure the canvas identically.
_INTRINSICS = r"""  var W = window, D = document;
  var apply = Reflect.apply, defineProperty = Object.defineProperty, freeze = Object.freeze;
  var getOwnPropertyDescriptor = Object.getOwnPropertyDescriptor;
  var ArrayPush = Array.prototype.push, ArraySlice = Array.prototype.slice, ArrayJoin = Array.prototype.join;
  var StrSlice = String.prototype.slice, StringFn = String, NumberFn = Number;
  var JSONStringify = JSON.stringify, MathFloor = Math.floor, MathAbs = Math.abs, imul = Math.imul;
  var parseIntFn = parseInt, isFiniteFn = isFinite, TypeErrorCtor = TypeError;
  var origConsole = W.console, origConsoleError = origConsole.error;
  var setTimeoutFn = W.setTimeout, EventCtor = W.Event;
"""

_HELPERS = r"""  var canvas = D.getElementById('forge-canvas');
  var createElement = D.createElement;
  var CanvasProto = HTMLCanvasElement.prototype, C2D = CanvasRenderingContext2D.prototype;
  var getContext = CanvasProto.getContext;
  var cw = getOwnPropertyDescriptor(CanvasProto, 'width'), ch = getOwnPropertyDescriptor(CanvasProto, 'height');
  var fillStyleSet = getOwnPropertyDescriptor(C2D, 'fillStyle').set;
  var fillRect = C2D.fillRect, drawImage = C2D.drawImage, getImageData = C2D.getImageData;
  var dataGet = getOwnPropertyDescriptor(ImageData.prototype, 'data').get;

  function region(sx, sy, w, h) {
    var c = apply(createElement, D, ['canvas']);
    apply(cw.set, c, [w]); apply(ch.set, c, [h]);
    var ctx = apply(getContext, c, ['2d', {willReadFrequently: true}]);
    apply(fillStyleSet, ctx, ['#ffffff']);
    apply(fillRect, ctx, [0, 0, w, h]);
    apply(drawImage, ctx, [canvas, sx, sy, w, h, 0, 0, w, h]);
    return apply(dataGet, apply(getImageData, ctx, [0, 0, w, h]), []);
  }
  function rawRegion(sx, sy) {
    var c = apply(createElement, D, ['canvas']);
    apply(cw.set, c, [1]); apply(ch.set, c, [1]);
    var ctx = apply(getContext, c, ['2d', {willReadFrequently: true}]);
    apply(drawImage, ctx, [canvas, sx, sy, 1, 1, 0, 0, 1, 1]);
    return apply(dataGet, apply(getImageData, ctx, [0, 0, 1, 1]), []);
  }
  function inBounds(x, y) {
    return x >= 0 && y >= 0 && x < apply(cw.get, canvas, []) && y < apply(ch.get, canvas, []);
  }
  // Contract v1.3: pixel() is the RAW canvas RGBA (getImageData, no compositing).
  function pixel(x, y) {
    x = MathFloor(NumberFn(x)); y = MathFloor(NumberFn(y));
    if (!inBounds(x, y)) { return null; }
    var d = rawRegion(x, y);
    return [d[0], d[1], d[2], d[3]];
  }
  // Colour as displayed: composited onto the white page background (what the screenshot shows).
  function compositedPixel(x, y) {
    x = MathFloor(NumberFn(x)); y = MathFloor(NumberFn(y));
    if (!inBounds(x, y)) { return null; }
    var d = region(x, y, 1, 1);
    return [d[0], d[1], d[2], d[3]];
  }
  function parseHex(hex) {
    var h = StringFn(hex);
    if (h.charAt(0) === '#') { h = apply(StrSlice, h, [1]); }
    if (h.length === 3) { h = h.charAt(0) + h.charAt(0) + h.charAt(1) + h.charAt(1) + h.charAt(2) + h.charAt(2); }
    if (h.length !== 6 || !/^[0-9a-fA-F]{6}$/.test(h)) { throw new TypeErrorCtor('colorFraction: expected "#rrggbb"'); }
    return [parseIntFn(apply(StrSlice, h, [0, 2]), 16), parseIntFn(apply(StrSlice, h, [2, 4]), 16),
            parseIntFn(apply(StrSlice, h, [4, 6]), 16)];
  }
  function colorFraction(hex, tolerance) {
    var rgb = parseHex(hex);
    var tol = (tolerance === undefined || tolerance === null) ? 24 : NumberFn(tolerance);
    if (!isFiniteFn(tol) || tol < 0) { throw new TypeErrorCtor('colorFraction: bad tolerance'); }
    var w = apply(cw.get, canvas, []), h = apply(ch.get, canvas, []);
    if (w === 0 || h === 0) { return 0; }
    var d = region(0, 0, w, h), n = w * h, hit = 0;
    for (var i = 0; i < d.length; i += 4) {
      if (MathAbs(d[i] - rgb[0]) <= tol && MathAbs(d[i + 1] - rgb[1]) <= tol && MathAbs(d[i + 2] - rgb[2]) <= tol) { hit++; }
    }
    return hit / n;
  }
"""

_PRELUDE = r"""
(function () {
  'use strict';
  var CFG = __FORGE_CFG__;
__INTRINSICS__
  function str(x, n) {
    var t;
    try { t = (typeof x === 'string') ? x : StringFn(x); } catch (e) { t = '[unprintable]'; }
    return t.length > n ? apply(StrSlice, t, [0, n]) + '...' : t;
  }
  function push(arr, v) { apply(ArrayPush, arr, [v]); }
  function report(kind, detail) {
    try { apply(origConsoleError, origConsole, ['__MARKER__ ' + kind + ' ' + str(detail, 300)]); } catch (e) {}
  }
  function lock(obj, name, value) {
    try { defineProperty(obj, name, {value: value, writable: false, configurable: false, enumerable: false}); }
    catch (e) { try { obj[name] = value; } catch (e2) {} }
  }

  // ---------------------------------------------------------------- determinism
  function mulberry32(a) {
    return function () {
      a |= 0; a = (a + 0x6D2B79F5) | 0;
      var t = imul(a ^ (a >>> 15), 1 | a);
      t = (t + imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }
  Math.random = mulberry32(CFG.seed);
  var cryptoRng = mulberry32((CFG.seed ^ 0x9E3779B9) | 0);
  try {
    var Uint8 = Uint8Array, ABView = ArrayBuffer.isView;
    var getRandomValues = function (arr) {
      if (!ABView(arr)) { throw new TypeErrorCtor('getRandomValues: argument is not an ArrayBufferView'); }
      var bytes = new Uint8(arr.buffer, arr.byteOffset, arr.byteLength);
      for (var i = 0; i < bytes.length; i++) { bytes[i] = MathFloor(cryptoRng() * 256); }
      return arr;
    };
    lock(W.crypto, 'getRandomValues', getRandomValues);
    lock(W.crypto, 'randomUUID', function () {
      var b = getRandomValues(new Uint8(16)), h = [], i;
      b[6] = (b[6] & 0x0f) | 0x40; b[8] = (b[8] & 0x3f) | 0x80;
      for (i = 0; i < 16; i++) { push(h, (b[i] + 0x100).toString(16).slice(1)); }
      return h.slice(0, 4).join('') + '-' + h.slice(4, 6).join('') + '-' + h.slice(6, 8).join('') +
             '-' + h.slice(8, 10).join('') + '-' + h.slice(10, 16).join('');
    });
  } catch (e) {}

  if (CFG.frozen !== null) {
    // Virtual clock: starts at CFG.frozen, advances 1/60 s per animation frame and 1 us per read
    // (so busy-wait loops on Date.now() still terminate).
    var RealDate = Date, base = +CFG.frozen, frame = 0, reads = 0, FRAME_MS = 1000 / 60, lastTs = null;
    var vnow = function () { reads++; return base + frame * FRAME_MS + reads * 0.001; };
    var vperf = function () { reads++; return frame * FRAME_MS + reads * 0.001; };
    var FDate = function Date() {
      var args = apply(ArraySlice, arguments, []);
      if (!new.target) { return new RealDate(MathFloor(vnow())).toString(); }
      if (args.length === 0) { return new RealDate(MathFloor(vnow())); }
      return new (Function.prototype.bind.apply(RealDate, [null].concat(args)))();
    };
    FDate.prototype = RealDate.prototype;
    FDate.now = function () { return MathFloor(vnow()); };
    FDate.parse = RealDate.parse; FDate.UTC = RealDate.UTC;
    W.Date = FDate;
    try { W.performance.now = vperf; } catch (e) {}
    var realRAF = W.requestAnimationFrame;
    W.requestAnimationFrame = function (cb) {
      return apply(realRAF, W, [function (ts) {
        if (ts !== lastTs) { lastTs = ts; frame++; }
        cb(frame * FRAME_MS);
      }]);
    };
  }

  // ---------------------------------------------------------------- capture
  var errors = [], con = [], stats = {consoleDropped: 0, dialogs: 0, errorsDropped: 0};
  function recordError(msg) {
    if (errors.length >= 50) { stats.errorsDropped++; return; }
    push(errors, str(msg, 500));
  }
  W.addEventListener('error', function (e) {
    if (!e || !('message' in e)) { return; }  // resource load errors (Event, not ErrorEvent)
    recordError(str(e.message, 400) + (e.lineno ? ' (line ' + e.lineno + ')' : ''));
  }, true);
  W.addEventListener('unhandledrejection', function (e) {
    var r = e && e.reason;
    recordError('Unhandled rejection: ' + str(r && r.message !== undefined ? r.message : r, 400));
  }, true);

  var levels = ['log', 'info', 'warn', 'error', 'debug', 'trace'];
  for (var li = 0; li < levels.length; li++) {
    (function (level) {
      try {
        origConsole[level] = function () {
          if (con.length >= CFG.maxConsole) { stats.consoleDropped++; return; }
          var parts = [];
          for (var i = 0; i < arguments.length; i++) {
            var a = arguments[i], t;
            try { t = (typeof a === 'string') ? a : JSONStringify(a); if (t === undefined) { t = StringFn(a); } }
            catch (e) { t = '[unserializable]'; }
            push(parts, str(t, CFG.maxConsoleLen));
          }
          push(con, level + ': ' + str(apply(ArrayJoin, parts, [' ']), CFG.maxConsoleLen));
        };
      } catch (e) {}
    })(levels[li]);
  }

  // ---------------------------------------------------------------- stubs
  var dialog = function () { stats.dialogs++; };
  lock(W, 'alert', function () { dialog(); });
  lock(W, 'confirm', function () { dialog(); return false; });
  lock(W, 'prompt', function () { dialog(); return null; });
  lock(W, 'print', function () { dialog(); });
  lock(W, 'open', function (u) { report('window.open', u); return null; });
  lock(W, 'fetch', function (input) {
    report('fetch', input && input.url ? input.url : input);
    return Promise.reject(new TypeErrorCtor('fetch is disabled in the FORGE sandbox'));
  });
  var XHR = function XMLHttpRequest() { this.readyState = 0; this.status = 0; this.responseText = ''; };
  XHR.prototype.open = function (m, u) { report('xhr', u); this.readyState = 1; };
  XHR.prototype.send = function () { throw new DOMException('XMLHttpRequest is disabled in the FORGE sandbox', 'NetworkError'); };
  XHR.prototype.setRequestHeader = function () {};
  XHR.prototype.abort = function () {};
  XHR.prototype.addEventListener = function () {};
  XHR.prototype.removeEventListener = function () {};
  XHR.prototype.getAllResponseHeaders = function () { return ''; };
  lock(W, 'XMLHttpRequest', XHR);
  function blocked(name) {
    return function () {
      report(name, arguments.length ? arguments[0] : '');
      throw new DOMException(name + ' is disabled in the FORGE sandbox', 'SecurityError');
    };
  }
  var names = ['WebSocket', 'EventSource', 'Worker', 'SharedWorker', 'importScripts',
               'RTCPeerConnection', 'webkitRTCPeerConnection', 'WebTransport'];
  for (var ni = 0; ni < names.length; ni++) { lock(W, names[ni], blocked(names[ni])); }
  try { lock(W.navigator, 'sendBeacon', function (u) { report('sendBeacon', u); return false; }); } catch (e) {}

  // ---------------------------------------------------------------- helpers
__HELPERS__
  // ---------------------------------------------------------------- runner
  // One-shot entry point used by the worker to run the user code as a classic inline script.
  // load / DOMContentLoaded listeners and window.onload registered by the code are invoked
  // after it runs (the page has already loaded by then).
  var EventTargetProto = EventTarget.prototype, realAdd = EventTargetProto.addEventListener;
  var phase = false, pending = [];
  EventTargetProto.addEventListener = function (type, listener, opts) {
    if (phase && (this === W || this === D) && (type === 'load' || type === 'DOMContentLoaded') && listener) {
      push(pending, [this, type, listener]);
    }
    return apply(realAdd, this, arguments);
  };
  var used = false;
  defineProperty(W, '__forgeRun', {configurable: true, enumerable: false, writable: false, value: function (code) {
    if (used) { return false; }
    used = true;
    try { delete W.__forgeRun; } catch (e) {}
    var onloadBefore = W.onload;
    var s = apply(createElement, D, ['script']);
    s.text = code;
    phase = true;
    try { (D.body || D.documentElement).appendChild(s); } finally { phase = false; }
    var fire = function (t, type, l) {
      apply(setTimeoutFn, W, [function () {
        var ev = new EventCtor(type);
        if (typeof l === 'function') { apply(l, t, [ev]); } else if (l && typeof l.handleEvent === 'function') { l.handleEvent(ev); }
      }, 0]);
    };
    for (var i = 0; i < pending.length; i++) { fire(pending[i][0], pending[i][1], pending[i][2]); }
    if (typeof W.onload === 'function' && W.onload !== onloadBefore) { fire(W, 'load', W.onload); }
    return true;
  }});

  var api = {
    pixel: pixel,
    rawPixel: pixel,
    compositedPixel: compositedPixel,
    colorFraction: colorFraction
  };
  defineProperty(api, 'canvas', {value: canvas, enumerable: true});
  defineProperty(api, 'width', {value: CFG.w, enumerable: true});
  defineProperty(api, 'height', {value: CFG.h, enumerable: true});
  defineProperty(api, 'seed', {value: CFG.seed, enumerable: true});
  defineProperty(api, 'errors', {enumerable: true, get: function () { return apply(ArraySlice, errors, []); }});
  defineProperty(api, 'console', {enumerable: true, get: function () { return apply(ArraySlice, con, []); }});
  defineProperty(api, 'stats', {enumerable: true, get: function () {
    return {consoleDropped: stats.consoleDropped, dialogs: stats.dialogs, errorsDropped: stats.errorsDropped};
  }});
  freeze(pixel); freeze(compositedPixel); freeze(colorFraction);
  defineProperty(W, '__forge', {value: freeze(api), writable: false, configurable: false, enumerable: false});
})();
"""


# Task checks run here: a Chromium isolated world. It shares the DOM (so it sees the same canvas) but has
# its own globals, built-ins and prototypes, which page scripts cannot reach. Created and pinned to the
# canvas BEFORE the user code runs. Regression: checks used to run in the page's own realm, where
# `Math.abs = () => 0` made a completely wrong drawing pass every pixel check.
_TRUSTED = r"""
(function () {
  'use strict';
  var CFG = __FORGE_CFG__;
__INTRINSICS__
__HELPERS__
  var state = {errors: [], console: [], stats: {}};
  var api = {pixel: pixel, rawPixel: pixel, compositedPixel: compositedPixel, colorFraction: colorFraction,
             canvas: canvas, width: CFG.w, height: CFG.h, seed: CFG.seed};
  ['errors', 'console'].forEach(function (k) {
    defineProperty(api, k, {enumerable: true, get: function () { return state[k].slice(); }});
  });
  defineProperty(api, 'stats', {enumerable: true, get: function () { return Object.assign({}, state.stats); }});
  defineProperty(W, '__forge', {value: freeze(api), writable: false, configurable: false, enumerable: false});
  // Called once, after the page has settled: checks then all measure ONE copied frame, so code that keeps
  // animating cannot show each check a different picture. Throws (checks fail) if the canvas is gone.
  var live = canvas;
  defineProperty(W, '__forgeSeal', {value: function (s) {
    if (!live.isConnected || live.ownerDocument !== D) { throw new Error('the harness canvas was removed from the page'); }
    var c = apply(createElement, D, ['canvas']), w = live.width, h = live.height;
    c.width = w; c.height = h;
    if (w && h) { c.getContext('2d', {willReadFrequently: true}).drawImage(live, 0, 0); }
    canvas = c; state = s;
    return true;
  }});

  // Page globals do not exist in this world, so "window.leak === undefined" would hold whatever the page
  // did. Checks therefore run in a scope where reading a name that was not a global here before the user
  // code ran (page-made elements with an id do not count) fails the check, even if the check catches it.
  var known = Object.create(null), missed = null;
  for (var o = W; o; o = Object.getPrototypeOf(o)) {
    Object.getOwnPropertyNames(o).forEach(function (k) { known[k] = true; });
  }
  function need(k) {
    if (typeof k === 'symbol' || known[k]) { return; }
    missed = missed || "page global '" + k + "' is not visible to checks (page: reads it, but is never scored)";
    throw new ReferenceError(missed);
  }
  function put(k, v) { known[k] = true; W[k] = v; return true; }
  var self = {window: 1, self: 1, globalThis: 1, top: 1, parent: 1, frames: 1};
  var win = new Proxy(Object.create(null), {
    get: function (t, k) {
      need(k);
      if (own(self, k)) { return win; }
      var v = W[k];
      if (typeof v !== 'function' || own(v, 'prototype') || v === Object.prototype[k]) { return v; }
      return v.bind(W);                       // getComputedStyle etc. need the real window as `this`
    },
    has: function (t, k) { need(k); return k in W; },
    set: function (t, k, v) { return put(k, v); },
    getOwnPropertyDescriptor: function (t, k) {
      need(k);
      var d = getOwnPropertyDescriptor(W, k);
      if (d) { d.configurable = true; }
      return d;
    },
    ownKeys: function () { missed = 'checks cannot list window properties'; throw new TypeError(missed); }
  });
  function own(x, k) { return Object.prototype.hasOwnProperty.call(x, k); }
  defineProperty(W, '__forgeScope', {value: new Proxy(Object.create(null), {
    has: function (t, k) { return typeof k !== 'symbol' && (own(self, k) || !known[k]); },
    get: function (t, k) { if (typeof k === 'symbol') { return undefined; } need(k); return win; },
    set: function (t, k, v) { return put(k, v); }
  })});
  defineProperty(W, '__forgeRunCheck', {value: function (f) {
    missed = null;
    var v = f.call(win);
    if (missed) { throw new ReferenceError(missed); }
    return v;
  }});
})();
"""

TRUSTED_WORLD_NAME = "forge-checks"
PAGE_CHECK_PREFIX = "page:"


def _int(name: str, v: Any, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not v.is_integer()):
        raise ValidationError("%s must be an integer" % name, details={name: repr(v)[:40]})
    iv = int(v)
    if not lo <= iv <= hi:
        raise ValidationError("%s out of range [%d, %d]" % (name, lo, hi), details={name: iv})
    return iv


def harness_config(request: SandboxRequest, *, max_console: int = 200, max_console_len: int = 500) -> Dict[str, Any]:
    """Validated numeric configuration embedded in the prelude."""
    frozen = request.frozen_time_ms
    if frozen is not None:
        if isinstance(frozen, bool) or not isinstance(frozen, (int, float)) or not math.isfinite(frozen):
            raise ValidationError("frozen_time_ms must be a finite number")
        frozen = float(frozen)
    return {
        "seed": _int("seed", request.seed, -2 ** 53, 2 ** 53) & 0xFFFFFFFF,
        "frozen": frozen,
        "w": _int("width", request.width, 1, MAX_DIM),
        "h": _int("height", request.height, 1, MAX_DIM),
        "maxConsole": int(max_console),
        "maxConsoleLen": int(max_console_len),
    }


def _fill(template: str, cfg_json: str) -> str:
    return (template.replace("__INTRINSICS__", _INTRINSICS).replace("__HELPERS__", _HELPERS)
            .replace("__FORGE_CFG__", cfg_json))


def build_trusted_world(request: SandboxRequest) -> str:
    """Script that installs ``__forge`` in the isolated world used for task checks."""
    return _fill(_TRUSTED, json.dumps(harness_config(request), allow_nan=False))


def seal_js(errors: List[str], console: List[str], stats: Dict[str, Any]) -> str:
    """Copy the frame to be measured and hand over page-reported strings as data (JSON literal, ASCII only)."""
    return "__forgeSeal(%s)" % json.dumps({"errors": errors, "console": console, "stats": stats},
                                              ensure_ascii=True, allow_nan=False)


def is_page_check(expression: str) -> bool:
    """True for a ``page:`` check. The code under test controls its answer: never use it for scoring."""
    return expression.lstrip().startswith(PAGE_CHECK_PREFIX)


def split_check(expression: str) -> Tuple[str, bool]:
    """``(javascript, in_page)``. ``page:`` opts in to the page realm, whose answers code can forge."""
    if is_page_check(expression):
        return expression.lstrip()[len(PAGE_CHECK_PREFIX):], True
    return expression, False


def build_harness(request: SandboxRequest) -> str:
    """Return the harness HTML for ``request``. The user code is NOT part of it."""
    cfg = harness_config(request)
    cfg_json = json.dumps(cfg, allow_nan=False)  # numbers/null only
    prelude = _fill(_PRELUDE, cfg_json).replace("__MARKER__", BLOCKED_MARKER)
    return (
        "<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\">\n"
        "<meta http-equiv=\"Content-Security-Policy\" content=\"%s\">\n"
        "<title>forge sandbox</title>\n"
        "<style>html,body{margin:0;padding:0;background:#ffffff;overflow:hidden}"
        "#forge-canvas{display:block}</style>\n"
        "</head><body><canvas id=\"forge-canvas\" width=\"%d\" height=\"%d\"></canvas>\n"
        "<script>%s</script>\n</body></html>\n"
    ) % (CSP, cfg["w"], cfg["h"], prelude)


# Called by the worker with the code as a JSON string literal (never HTML).
RUN_USER_CODE_JS = "(code) => { const run = window.__forgeRun; return typeof run === 'function' ? run(code) : false; }"

# Reads the in-page capture state through the frozen API (values are re-validated in Python).
READ_STATE_JS = """() => {
  const f = window.__forge;
  let el = -1, cv = -1;
  try { el = document.getElementsByTagName('*').length; cv = document.getElementsByTagName('canvas').length; } catch (e) {}
  return {errors: f.errors, console: f.console, stats: f.stats, elements: el, canvases: cv};
}"""


def check_js(expression: str, *, in_page: bool = False) -> str:
    """Wrap a (trusted, task-authored) check expression with an in-page guard.

    Check expressions come from task definitions, not from the model. They run in the trusted
    isolated world (or, with ``page:``, in the page), so they can never affect the host.
    In the trusted world, reading a page global is an error instead of ``undefined``.
    """
    value = ("(\n" + expression + "\n)" if in_page else
             "__forgeRunCheck(function () { with (__forgeScope) { return (\n" + expression + "\n); } })")
    return (
        "(() => { try { const __forgeChk$v = " + value + ";"
        " let __forgeChk$s; const __forgeChk$t = typeof __forgeChk$v;"
        " if (__forgeChk$v === null || __forgeChk$t === 'number' || __forgeChk$t === 'boolean' || __forgeChk$t === 'string') { __forgeChk$s = __forgeChk$v; }"
        " else if (__forgeChk$t === 'undefined') { __forgeChk$s = null; }"
        " else { try { __forgeChk$s = JSON.parse(JSON.stringify(__forgeChk$v)); } catch (e) { __forgeChk$s = String(__forgeChk$v); } }"
        " return {ok: true, passed: !!__forgeChk$v, value: __forgeChk$s};"
        " } catch (e) { return {ok: false, passed: false, error: String(e && e.message || e)}; } })()"
    )
