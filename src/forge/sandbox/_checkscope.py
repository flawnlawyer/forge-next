"""What a trusted task check can reach: JavaScript installed in the isolated world.

A check must mean one of: an observable DOM/rendered property, or a call to a supported API. The isolated
world has its own copy of every other JavaScript value, so reading page state there would silently return
that copy's default (``window.onresize === null``). Therefore the scope is deny-by-default:

* a name resolves only if it is in ``G`` below; anything else is an "unsupported in checks" error;
* DOM objects are handed out only as proxies with a fixed list of readable properties (state held by the
  DOM itself, read through prototype getters captured before the user code ran);
* code cannot be built at run time: ``eval``/``Function`` are not in scope and the function constructors
  reachable from function values throw;
* an unsupported access fails the check even if the check catches the exception.
"""

SCOPE_JS = r"""
  var missed = null, raw = new WeakMap(), proxies = new WeakMap(), G = Object.create(null);
  function own(x, k) { return Object.prototype.hasOwnProperty.call(x, k); }
  function set(names) { var s = Object.create(null); names.split(' ').forEach(function (n) { s[n] = true; }); return s; }
  function deny(what, why) {
    missed = missed || "'" + what + "' is unsupported in checks: " + (why || 'page JavaScript state is not visible here');
    throw new TypeError(missed);
  }
  function denied(what) { return function () { deny(what); }; }
  function guard(label, real, target, traps) {
    var h = {};
    ['set', 'defineProperty', 'deleteProperty', 'ownKeys', 'getOwnPropertyDescriptor', 'getPrototypeOf', 'setPrototypeOf',
     'isExtensible', 'preventExtensions', 'apply', 'construct', 'has', 'get'].forEach(function (t) {
      h[t] = traps[t] || function (_, k) { deny(label + (typeof k === 'string' ? '.' + k : ' (' + t + ')')); };
    });
    var p = new Proxy(target, h);
    raw.set(p, real); proxies.set(real, p);
    return p;
  }
  function unwrap(v) { return (typeof v === 'object' || typeof v === 'function') && v !== null && raw.get(v) || v; }

  // ---- plain data (rects, metrics, lists of nodes): reading a member that is not there is an error
  function data(label, obj) {
    return new Proxy(obj, {get: function (t, k) {
      if (typeof k === 'symbol' || k === 'toJSON' || k in t || /^(0|[1-9][0-9]*)$/.test(k)) { return t[k]; }
      deny(label + '.' + k);
    }});
  }
  function numbers(label, real) {
    var o = {};
    for (var k in real) { if (typeof real[k] === 'number' || typeof real[k] === 'boolean') { o[k] = real[k]; } }
    return data(label, o);
  }

  // ---- DOM
  var NODE = set('nodeType nodeName nodeValue textContent isConnected childNodes firstChild lastChild parentNode parentElement ' +
    'nextSibling previousSibling ownerDocument contains hasChildNodes ' +
    'tagName localName id className classList getAttribute hasAttribute getAttributeNames matches closest querySelector ' +
    'querySelectorAll getElementsByTagName getElementsByClassName children childElementCount firstElementChild lastElementChild ' +
    'nextElementSibling previousElementSibling innerHTML outerHTML innerText outerText getBoundingClientRect clientWidth ' +
    'clientHeight clientLeft clientTop offsetWidth offsetHeight offsetLeft offsetTop offsetParent scrollWidth scrollHeight ' +
    'scrollLeft scrollTop hidden title lang dir dataset style tabIndex shadowRoot ' +
    'value checked disabled selected type name href src alt width height naturalWidth naturalHeight complete placeholder ' +
    'options selectedIndex text rows cells ' +
    'body head documentElement getElementById characterSet readyState URL contentType compatMode forms links images scripts ' +
    'elementFromPoint elementsFromPoint activeElement getContext toDataURL getBBox getTotalLength data length');
  var CTX = set('canvas getImageData isPointInPath isPointInStroke measureText getLineDash getTransform fillStyle strokeStyle ' +
    'lineWidth lineCap lineJoin miterLimit lineDashOffset font textAlign textBaseline direction globalAlpha ' +
    'globalCompositeOperation shadowColor shadowBlur shadowOffsetX shadowOffsetY filter imageSmoothingEnabled');
  var TOKENS = set('contains item length value');
  var CSS = set('getPropertyValue getPropertyPriority cssText length');
  // prototype lookup: named elements (<img name=title>) shadow document/form members, custom properties do not count
  function member(real, k) {
    for (var o = Object.getPrototypeOf(real); o; o = Object.getPrototypeOf(o)) {
      var d = getOwnPropertyDescriptor(o, k);
      if (d) { return d; }
    }
    return null;
  }
  function wrap(v) {
    if (v === null || (typeof v !== 'object' && typeof v !== 'function')) { return v; }
    if (proxies.has(v)) { return proxies.get(v); }
    if (v instanceof Node) { return dom(v.nodeName.toLowerCase(), v, NODE); }
    if (v instanceof CanvasRenderingContext2D) { return dom('context', v, CTX); }
    if (v instanceof DOMTokenList) { return dom('classList', v, TOKENS); }
    if (v instanceof CSSStyleDeclaration) { return style(v); }
    if (v instanceof DOMStringMap) { return dataset(v); }
    if (v instanceof NodeList || v instanceof HTMLCollection) { return data('list', Array.from(v, wrap)); }
    if (v instanceof ImageData) { return data('imageData', {data: v.data, width: v.width, height: v.height}); }
    if (v instanceof DOMRectReadOnly || v instanceof TextMetrics || v instanceof DOMMatrixReadOnly) { return numbers('value', v); }
    if (Array.isArray(v)) { return data('list', v.map(wrap)); }
    return guard('this object', v, Object.create(null), {});
  }
  function dom(label, real, allowed) {
    var methods = Object.create(null);
    function find(k) { return allowed[k] ? member(real, k) : null; }
    return guard(label, real, Object.create(null), {
      get: function (t, k) {
        if (typeof k === 'symbol') { return undefined; }
        var d = find(k);
        if (!d) { deny(label + '.' + k); }
        if (d.get) { return wrap(apply(d.get, real, [])); }
        if (typeof d.value !== 'function') { return d.value; }
        return methods[k] = methods[k] || callable(label + '.' + k, function (args) { return wrap(apply(d.value, real, args.map(unwrap))); });
      },
      has: function (t, k) { if (typeof k === 'symbol') { return false; } if (!allowed[k]) { deny(label + '.' + k); } return !!find(k); }
    });
  }
  function style(real) {
    return guard('style', real, Object.create(null), {get: function (t, k) {
      if (typeof k === 'symbol') { return undefined; }
      if (CSS[k]) {
        var d = member(real, k);
        return d.get ? apply(d.get, real, []) : callable('style.' + k, function (a) { return apply(d.value, real, a); });
      }
      var v = k in real ? real[k] : undefined;
      if (typeof v !== 'string') { deny('style.' + k); }
      return v;
    }});
  }
  function dataset(real) {          // every name is DOM state here: data-* attributes, absent ones included
    function at(k) { var d = typeof k === 'string' ? getOwnPropertyDescriptor(real, k) : undefined; return d && d.value; }
    return guard('dataset', real, Object.create(null), {get: function (t, k) { return at(k); }, has: function (t, k) { return at(k) !== undefined; }});
  }
  function callable(label, f) {
    return guard(label, f, function () {}, {
      apply: function (t, self, args) { return f(args); },
      get: function (t, k) { if (typeof k === 'symbol') { return undefined; } deny(label + '.' + k); }
    });
  }

  // ---- language built-ins: the check's own trusted copies. Statics that differ from the page are denied.
  var DENY = {Object: set('getPrototypeOf setPrototypeOf'), Math: set('random'), Date: set('now')};
  function builtin(name, real) {
    var fn = typeof real === 'function', ctor = fn && own(real, 'prototype'), cache = Object.create(null);
    function here(self) { return raw.get(self) || self; }
    var p = guard(name, real, fn ? function () {} : Object.create(null), {
      get: function (t, k) {
        if (k === Symbol.hasInstance && ctor) { return function (v) { return unwrap(v) instanceof real; }; }
        if (typeof k === 'symbol') { return real[k]; }
        var extra = fn && (k === 'call' || k === 'apply' || k === 'bind');
        if (k === 'prototype' || (DENY[name] && DENY[name][k]) || !(own(real, k) || extra)) { deny(name + '.' + k); }
        var v = real[k];
        if (typeof v !== 'function' || extra) { return v; }
        return cache[k] = cache[k] || builtin(name + '.' + k, v);
      },
      has: function (t, k) { if (typeof k === 'string' && !own(real, k)) { deny(name + '.' + k); } return k in real; },
      apply: function (t, self, args) {
        if (real === Date) { deny('Date()'); }                              // current time is page-controlled
        return apply(real, here(self), args);
      },
      construct: function (t, args, target) {
        if (real === Date && !args.length) { deny('new Date()'); }
        return Reflect.construct(real, args, target === p ? real : target);
      }
    });
    if (ctor && real.prototype.constructor === real) {                       // [].constructor etc.
      defineProperty(real.prototype, 'constructor', {value: p, writable: false, configurable: false});
    }
    return p;
  }
  ('Object Array String Number Boolean Symbol BigInt Math JSON Date RegExp Map Set Promise Error TypeError RangeError ' +
   'SyntaxError ReferenceError Int8Array Uint8Array Uint8ClampedArray Int16Array Uint16Array Int32Array Uint32Array ' +
   'Float32Array Float64Array ArrayBuffer DataView parseInt parseFloat isNaN isFinite encodeURIComponent decodeURIComponent')
    .split(' ').forEach(function (n) { G[n] = builtin(n, W[n]); });
  G.undefined = undefined; G.NaN = NaN; G.Infinity = Infinity;
  [function () {}, async function () {}, function* () {}, async function* () {}].forEach(function (f) {
    defineProperty(Object.getPrototypeOf(f), 'constructor', {get: denied('Function constructor'), set: undefined, configurable: false});
  });
  ['__proto__', '__lookupGetter__', '__lookupSetter__', '__defineGetter__', '__defineSetter__'].forEach(function (k) {
    defineProperty(Object.prototype, k, {get: denied(k), set: denied(k), configurable: false});
  });

  // ---- window: only geometry the browser holds, computed style, and interfaces for instanceof
  ('Node Element Document HTMLElement HTMLCanvasElement HTMLDivElement HTMLImageElement HTMLInputElement SVGElement ' +
   'CanvasRenderingContext2D').split(' ').forEach(function (n) {
    var real = W[n];
    G[n] = guard(n, real, function () {}, {get: function (t, k) {
      if (k === Symbol.hasInstance) { return function (v) { return unwrap(v) instanceof real; }; }
      if (typeof k === 'symbol') { return undefined; }
      deny(n + '.' + k);
    }});
  });
  G.document = wrap(D);
  var computed = W.getComputedStyle;
  G.getComputedStyle = callable('getComputedStyle', function (a) { return style(apply(computed, W, a.map(unwrap))); });
  var GEOMETRY = Object.create(null);
  'innerWidth innerHeight devicePixelRatio scrollX scrollY'.split(' ').forEach(function (n) {
    GEOMETRY[n] = getOwnPropertyDescriptor(W, n).get;
  });
  function lookup(prefix, k) {
    if (own(GEOMETRY, k)) { return apply(GEOMETRY[k], W, []); }
    if (!own(G, k)) { deny(prefix + k); }
    return G[k];
  }
  var win = guard('window', W, Object.create(null), {
    get: function (t, k) { return typeof k === 'symbol' ? undefined : lookup('window.', k); },
    has: function (t, k) { if (typeof k !== 'symbol') { lookup('window.', k); } return typeof k !== 'symbol'; }
  });
  G.window = G.self = G.globalThis = win;

  // ---- __forge as checks see it
  var view = {};
  ['pixel', 'rawPixel', 'compositedPixel', 'colorFraction'].forEach(function (k) { view[k] = builtin('__forge.' + k, api[k]); });
  ['width', 'height', 'seed'].forEach(function (k) { view[k] = api[k]; });
  view.canvas = wrap(canvas);
  var REPORTED = set('errors console stats');      // written by the page: diagnostics, never evidence of correctness
  function ask(k) {
    if (typeof k === 'string' && REPORTED[k]) {
      deny('__forge.' + k, 'it is reported by the page, so it is not authoritative (page:__forge.' + k + ' shows it, unscored)');
    }
  }
  G.__forge = new Proxy(data('__forge', freeze(view)), {
    get: function (t, k) { ask(k); return t[k]; },
    has: function (t, k) { ask(k); return k in view; },
    getOwnPropertyDescriptor: function (t, k) { ask(k); return getOwnPropertyDescriptor(view, k); }
  });

  defineProperty(W, '__forgeScope', {value: new Proxy(Object.create(null), {
    has: function (t, k) { return typeof k !== 'symbol'; },
    get: function (t, k) { return typeof k === 'symbol' ? undefined : lookup('', k); },
    set: function (t, k) { deny(k + ' = ...'); }
  })});
  defineProperty(W, '__forgeRunCheck', {value: function (f) {
    missed = null;
    var v = f();
    if (missed) { throw new TypeError(missed); }
    if (typeof v === 'function') { throw new TypeError('check returned a function, not a result'); }
    if (v !== null && typeof v === 'object') {
      var r = raw.get(v);
      if (r) { return r instanceof Node ? '[' + r.nodeName + ']' : '[object]'; }
      if (v instanceof Promise) { throw new TypeError('check returned a Promise; asynchronous checks are unsupported'); }
    }
    return v;
  }});
"""
