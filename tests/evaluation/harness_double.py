"""TEST DOUBLE of A4's sandbox harness page (docs/INTERFACES.md "Harness page contract").

Used only to prove that the built-in suites' reference solutions satisfy their checks in a
real Chromium. It implements the same helper contract:

  * ``<canvas id="forge-canvas" width=W height=H>``; body margin 0, background #ffffff
  * ``window.__forge.canvas``, ``window.__forge.errors``
  * ``window.__forge.pixel(x, y) -> [r, g, b, a]`` (raw canvas pixel; out of range -> zeros)
  * ``window.__forge.colorFraction('#rrggbb', tol=24) -> 0..1``: fraction of canvas pixels
    whose colour composited over white is within ``tol`` on every channel
  * ``Math.random`` seeded with mulberry32(seed)

It is NOT a security sandbox: it only ever runs the hand-written references in this repo.
"""
from __future__ import annotations

HARNESS_TEMPLATE = """<!doctype html>
<html><head><meta charset="utf-8">
<style>html,body{margin:0;padding:0;background:#ffffff}canvas{display:block}</style>
</head><body>
<canvas id="forge-canvas" width="%(w)d" height="%(h)d"></canvas>
<script>
(function(){
  var s = %(seed)d >>> 0;
  Math.random = function(){
    s = (s + 0x6D2B79F5) >>> 0; var t = s;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  var canvas = document.getElementById('forge-canvas');
  var errors = [];
  window.addEventListener('error', function(e){ errors.push(String(e.message)); });
  function ctx(){ return canvas.getContext('2d'); }
  window.__forge = {
    canvas: canvas, errors: errors,
    pixel: function(x, y){
      x = Math.floor(x); y = Math.floor(y);
      if (x < 0 || y < 0 || x >= canvas.width || y >= canvas.height) return [0,0,0,0];
      var c = ctx(); if (!c) return [0,0,0,0];
      var d = c.getImageData(x, y, 1, 1).data;
      return [d[0], d[1], d[2], d[3]];
    },
    colorFraction: function(hex, tol){
      if (tol === undefined) tol = 24;
      var r = parseInt(hex.substr(1,2),16), g = parseInt(hex.substr(3,2),16), b = parseInt(hex.substr(5,2),16);
      var c = ctx(); if (!c) return 0;
      var d = c.getImageData(0, 0, canvas.width, canvas.height).data, n = 0;
      for (var i = 0; i < d.length; i += 4) {
        var a = d[i+3], inv = 255 * (255 - a);
        var pr = Math.floor((d[i]*a + inv + 127) / 255), pg = Math.floor((d[i+1]*a + inv + 127) / 255),
            pb = Math.floor((d[i+2]*a + inv + 127) / 255);
        if (Math.abs(pr-r) <= tol && Math.abs(pg-g) <= tol && Math.abs(pb-b) <= tol) n++;
      }
      return n / (canvas.width * canvas.height);
    }
  };
})();
</script>
<script>
%(code)s
</script>
</body></html>
"""

CHECK_RUNNER = """(exprs) => exprs.map((e) => {
  try { const v = (0, eval)(e); return {passed: !!v, value: (typeof v === 'number' || typeof v === 'boolean') ? v : String(v), error: null}; }
  catch (err) { return {passed: false, value: null, error: String(err && err.message || err)}; }
})"""


def build_page(code: str, width: int, height: int, seed: int = 0) -> str:
    if "</script" in code.lower():
        raise ValueError("reference code must not contain </script")
    return HARNESS_TEMPLATE % {"w": width, "h": height, "seed": seed, "code": code}
