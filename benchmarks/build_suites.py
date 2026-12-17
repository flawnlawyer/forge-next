"""Generate the built-in benchmark suite JSON files (single source of truth).

    py -3.13 benchmarks/build_suites.py            # rewrite src/forge/evaluation/suites/*.json
    py -3.13 benchmarks/build_suites.py --check    # exit 1 if the JSON files are stale

Checks are JavaScript expressions evaluated in the sandbox harness page (see
docs/INTERFACES.md "Harness page contract"): ``__forge.pixel(x, y) -> [r,g,b,a]`` and
``__forge.colorFraction('#rrggbb', tol) -> 0..1``. Sample points are chosen away from shape
edges so anti-aliasing does not matter; fractions have explicit margins.

**Bump a suite's version whenever anything in it changes** (tests enforce that the version
and sha256 recorded in tests/evaluation/suite_hashes.json are updated together).
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "src" / "forge" / "evaluation" / "suites"


# ----------------------------------------------------------- check helpers
def _rgb(h):
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def col(x, y, h, tol=40):
    """Pixel (x, y) is opaque and within ``tol`` per channel of colour ``h``."""
    r, g, b = _rgb(h)
    return ("(p=>p[3]>=200&&Math.abs(p[0]-%d)<=%d&&Math.abs(p[1]-%d)<=%d&&Math.abs(p[2]-%d)<=%d)"
            "(__forge.pixel(%d,%d))" % (r, tol, g, tol, b, tol, x, y))


def bg(x, y):
    """Pixel is background: transparent, or near-white."""
    return ("(p=>p[3]<=40||(p[0]>=215&&p[1]>=215&&p[2]>=215))(__forge.pixel(%d,%d))" % (x, y))


def dark(x, y):
    return "(p=>p[3]>=128&&p[0]<100&&p[1]<100&&p[2]<100)(__forge.pixel(%d,%d))" % (x, y)


def dark_near(x, y, r=2):
    return ("(()=>{for(let y=%d;y<=%d;y++)for(let x=%d;x<=%d;x++){const p=__forge.pixel(x,y);"
            "if(p[3]>=128&&p[0]<100&&p[1]<100&&p[2]<100)return true}return false})()"
            % (y - r, y + r, x - r, x + r))


def dark_in_col(x, y0, y1):
    return ("(()=>{for(let y=%d;y<=%d;y++){const p=__forge.pixel(%d,y);"
            "if(p[3]>=128&&p[0]<100&&p[1]<100&&p[2]<100)return true}return false})()"
            % (y0, y1, x))


def frac(h, lo, hi, tol=24):
    return "(f=>f>=%s&&f<=%s)(__forge.colorFraction('%s',%d))" % (lo, hi, h, tol)


def chan(x, y, lo, hi, c=0):
    return "(p=>p[3]>=200&&p[%d]>=%d&&p[%d]<=%d)(__forge.pixel(%d,%d))" % (c, lo, c, hi, x, y)


def grey(x, y, tol=6):
    return ("(p=>Math.abs(p[0]-p[1])<=%d&&Math.abs(p[1]-p[2])<=%d)(__forge.pixel(%d,%d))"
            % (tol, tol, x, y))


def count_cells(h, n, cell, off, expected, tol=40):
    """Exactly ``expected`` of the n x n cells have colour ``h`` at (cell*i+off, cell*j+off)."""
    r, g, b = _rgb(h)
    return ("(()=>{let k=0;for(let j=0;j<%d;j++)for(let i=0;i<%d;i++){const p=__forge.pixel(i*%d+%d,j*%d+%d);"
            "if(p[3]>=200&&Math.abs(p[0]-%d)<=%d&&Math.abs(p[1]-%d)<=%d&&Math.abs(p[2]-%d)<=%d)k++}"
            "return k===%d})()" % (n, n, cell, off, cell, off, r, tol, g, tol, b, tol, expected))


def visual(colors=(), cov=0.01, distinct=2, non_blank=True):
    return {"non_blank": non_blank, "min_distinct_colors": distinct,
            "dominant_colors": list(colors), "min_color_coverage": cov}


PRE = "const c=document.getElementById('forge-canvas');const g=c.getContext('2d');"
WHITE = "g.fillStyle='#ffffff';g.fillRect(0,0,c.width,c.height);"


def intro(w=256, h=256):
    return ("Write JavaScript that draws on the existing canvas element with id \"forge-canvas\" "
            "(%dx%d pixels) using its 2D context. " % (w, h))


def T(id, difficulty, category, prompt, checks, vis, ref, w=256, h=256):
    task = {"id": id, "prompt": prompt, "category": category, "checks": checks, "visual": vis,
            "tags": ["difficulty:%d" % difficulty]}
    if (w, h) != (256, 256):
        task["width"], task["height"] = w, h
    return task, PRE + ref


# ----------------------------------------------------------- canvas-basic
def canvas_basic():
    out = []
    add = out.append

    add(T("solid-fill", 1, "fill",
          intro() + "Fill the entire canvas with the colour #1e90ff. Draw nothing else.",
          [col(2, 2, "#1e90ff", 10), col(128, 128, "#1e90ff", 10), col(253, 253, "#1e90ff", 10),
           col(253, 2, "#1e90ff", 10), frac("#1e90ff", 0.97, 1.0)],
          visual(["#1e90ff"], 0.5, 1, non_blank=False),
          "g.fillStyle='#1e90ff';g.fillRect(0,0,256,256);"))

    add(T("vertical-split", 1, "fill",
          intro() + "Fill the left half (x < 128) with #ff0000 and the right half (x >= 128) "
          "with #0000ff.",
          [col(10, 128, "#ff0000"), col(120, 10, "#ff0000"), col(136, 128, "#0000ff"),
           col(250, 250, "#0000ff"), frac("#ff0000", 0.45, 0.55), frac("#0000ff", 0.45, 0.55)],
          visual(["#ff0000", "#0000ff"], 0.3),
          "g.fillStyle='#ff0000';g.fillRect(0,0,128,256);g.fillStyle='#0000ff';g.fillRect(128,0,128,256);"))

    add(T("quadrants", 1, "fill",
          intro() + "Split the canvas into four 128x128 quadrants and fill them: top-left "
          "#ff0000, top-right #00ff00, bottom-left #0000ff, bottom-right #ffff00.",
          [col(64, 64, "#ff0000"), col(192, 64, "#00ff00"), col(64, 192, "#0000ff"),
           col(192, 192, "#ffff00"), frac("#ff0000", 0.22, 0.28), frac("#ffff00", 0.22, 0.28)],
          visual(["#ff0000", "#00ff00", "#0000ff", "#ffff00"], 0.15, 4),
          "g.fillStyle='#ff0000';g.fillRect(0,0,128,128);g.fillStyle='#00ff00';g.fillRect(128,0,128,128);"
          "g.fillStyle='#0000ff';g.fillRect(0,128,128,128);g.fillStyle='#ffff00';g.fillRect(128,128,128,128);"))

    add(T("flag-stripes", 1, "fill",
          intro(300, 180) + "Draw three horizontal stripes of equal height (60 px each), top to "
          "bottom: #000000, #dd0000, #ffce00. They must cover the whole canvas.",
          [col(150, 30, "#000000"), col(150, 90, "#dd0000"), col(150, 150, "#ffce00"),
           col(5, 5, "#000000"), col(295, 175, "#ffce00"), frac("#000000", 0.31, 0.36),
           frac("#dd0000", 0.31, 0.36), frac("#ffce00", 0.31, 0.36)],
          visual(["#000000", "#dd0000", "#ffce00"], 0.2, 3),
          "g.fillStyle='#000000';g.fillRect(0,0,300,60);g.fillStyle='#dd0000';g.fillRect(0,60,300,60);"
          "g.fillStyle='#ffce00';g.fillRect(0,120,300,60);", w=300, h=180))

    add(T("red-square", 1, "shapes",
          intro() + "Fill the background white (#ffffff). Draw a filled #ff0000 square, 64 px on "
          "each side, whose top-left corner is at (32, 48).",
          [col(64, 80, "#ff0000"), col(35, 51, "#ff0000"), col(92, 108, "#ff0000"),
           bg(28, 80), bg(100, 80), bg(64, 44), bg(64, 116), frac("#ff0000", 0.055, 0.07)],
          visual(["#ff0000", "#ffffff"], 0.04),
          WHITE + "g.fillStyle='#ff0000';g.fillRect(32,48,64,64);"))

    add(T("centered-circle", 2, "shapes",
          intro() + "Fill the background white. Draw a filled circle of colour #00a000 with "
          "radius 80 px centred at (128, 128).",
          [col(128, 128, "#00a000"), col(198, 128, "#00a000"), col(128, 58, "#00a000"),
           col(178, 178, "#00a000"), bg(218, 128), bg(128, 38), bg(190, 190), bg(10, 10),
           frac("#00a000", 0.28, 0.33)],
          visual(["#00a000", "#ffffff"], 0.2),
          WHITE + "g.fillStyle='#00a000';g.beginPath();g.arc(128,128,80,0,Math.PI*2);g.fill();"))

    add(T("triangle", 2, "shapes",
          intro() + "Fill the background white. Draw a filled #ffa500 triangle with vertices "
          "(128, 20), (20, 236) and (236, 236).",
          [col(128, 164, "#ffa500"), col(128, 40, "#ffa500"), col(128, 230, "#ffa500"),
           col(40, 230, "#ffa500"), bg(40, 40), bg(216, 40), bg(25, 200), bg(128, 246),
           frac("#ffa500", 0.33, 0.38)],
          visual(["#ffa500"], 0.2),
          WHITE + "g.fillStyle='#ffa500';g.beginPath();g.moveTo(128,20);g.lineTo(20,236);"
          "g.lineTo(236,236);g.closePath();g.fill();"))

    add(T("diamond", 2, "shapes",
          intro() + "Fill the background white. Draw a filled #800080 diamond (a square rotated "
          "45 degrees) with vertices (128, 28), (228, 128), (128, 228) and (28, 128).",
          [col(128, 128, "#800080"), col(128, 40, "#800080"), col(60, 128, "#800080"),
           col(200, 128, "#800080"), bg(40, 40), bg(216, 216), bg(128, 20),
           frac("#800080", 0.28, 0.33)],
          visual(["#800080"], 0.2),
          WHITE + "g.fillStyle='#800080';g.beginPath();g.moveTo(128,28);g.lineTo(228,128);"
          "g.lineTo(128,228);g.lineTo(28,128);g.closePath();g.fill();"))

    add(T("ring-outline", 2, "shapes",
          intro() + "Fill the background white. Stroke (do not fill) a circle of radius 60 "
          "centred at (128, 128) with a #0000ff line 6 px wide.",
          [col(188, 128, "#0000ff"), col(68, 128, "#0000ff"), col(128, 68, "#0000ff"),
           col(128, 188, "#0000ff"), col(170, 170, "#0000ff", 60), bg(128, 128), bg(200, 128),
           bg(128, 40), frac("#0000ff", 0.025, 0.045)],
          visual(["#0000ff"], 0.01),
          WHITE + "g.strokeStyle='#0000ff';g.lineWidth=6;g.beginPath();g.arc(128,128,60,0,Math.PI*2);g.stroke();"))

    add(T("horizontal-gradient", 2, "gradient",
          intro() + "Fill the whole canvas with a horizontal linear gradient from black "
          "(#000000) at the left edge to white (#ffffff) at the right edge.",
          [chan(1, 128, 0, 20), chan(254, 128, 235, 255), chan(128, 128, 108, 148),
           "(()=>{const a=__forge.pixel(64,128)[0],b=__forge.pixel(128,128)[0],"
           "d=__forge.pixel(192,128)[0];return a<b&&b<d})()",
           grey(64, 128),
           "Math.abs(__forge.pixel(128,5)[0]-__forge.pixel(128,250)[0])<=3"],
          visual((), 0.01, 8),
          "const gr=g.createLinearGradient(0,0,256,0);gr.addColorStop(0,'#000000');"
          "gr.addColorStop(1,'#ffffff');g.fillStyle=gr;g.fillRect(0,0,256,256);"))

    add(T("checkerboard-8", 2, "pattern",
          intro() + "Draw an 8x8 checkerboard that covers the whole canvas with 32x32 px cells. "
          "The top-left cell is #000000 and cells alternate between #000000 and #ffffff (fill "
          "the white cells explicitly).",
          [col(16, 16, "#000000"), col(48, 16, "#ffffff"), col(16, 48, "#ffffff"),
           col(48, 48, "#000000"), col(240, 240, "#000000"), col(208, 240, "#ffffff"),
           col(144, 112, "#ffffff"), col(31, 16, "#000000", 60), col(33, 16, "#ffffff", 60),
           frac("#000000", 0.47, 0.53), frac("#ffffff", 0.47, 0.53)],
          visual(["#000000", "#ffffff"], 0.3),
          "for(let j=0;j<8;j++)for(let i=0;i<8;i++){g.fillStyle=(i+j)%2===0?'#000000':'#ffffff';"
          "g.fillRect(i*32,j*32,32,32);}"))

    add(T("checkerboard-5", 3, "pattern",
          intro(250, 250) + "Draw a 5x5 checkerboard covering the whole canvas (cells 50x50 px). "
          "The top-left cell is #c0392b and cells alternate between #c0392b and #f1c40f.",
          [col(25, 25, "#c0392b"), col(75, 25, "#f1c40f"), col(225, 225, "#c0392b"),
           col(175, 225, "#f1c40f"), col(125, 125, "#c0392b"), col(25, 75, "#f1c40f"),
           frac("#c0392b", 0.49, 0.55), frac("#f1c40f", 0.45, 0.51)],
          visual(["#c0392b", "#f1c40f"], 0.3),
          "for(let j=0;j<5;j++)for(let i=0;i<5;i++){g.fillStyle=(i+j)%2===0?'#c0392b':'#f1c40f';"
          "g.fillRect(i*50,j*50,50,50);}", w=250, h=250))

    add(T("grid-lines", 2, "pattern",
          intro() + "Fill the background white. Draw black (#000000) grid lines 2 px thick at "
          "every multiple of 32 from 32 to 224: vertical line k covers x = k-1 and x = k over the "
          "full height, horizontal line k covers y = k-1 and y = k over the full width.",
          [col(31, 100, "#000000"), col(32, 100, "#000000"), col(100, 63, "#000000"),
           col(100, 64, "#000000"), col(224, 10, "#000000"), bg(16, 16), bg(48, 48),
           bg(100, 100), bg(240, 240), frac("#000000", 0.095, 0.12)],
          visual(["#000000", "#ffffff"], 0.05),
          WHITE + "g.fillStyle='#000000';for(let k=32;k<=224;k+=32){g.fillRect(k-1,0,2,256);"
          "g.fillRect(0,k-1,256,2);}"))

    add(T("concentric-rings", 2, "pattern",
          intro() + "Fill the background white. Centred at (128, 128), draw filled circles from "
          "largest to smallest: radius 120 #ff0000, radius 90 #ffffff, radius 60 #ff0000, "
          "radius 30 #ffffff.",
          [bg(143, 128), col(173, 128, "#ff0000"), bg(203, 128), col(233, 128, "#ff0000"),
           bg(253, 128), col(128, 83, "#ff0000"), col(128, 23, "#ff0000"), bg(181, 181),
           frac("#ff0000", 0.40, 0.46)],
          visual(["#ff0000", "#ffffff"], 0.2),
          WHITE + "[[120,'#ff0000'],[90,'#ffffff'],[60,'#ff0000'],[30,'#ffffff']].forEach(([r,f])=>"
          "{g.fillStyle=f;g.beginPath();g.arc(128,128,r,0,Math.PI*2);g.fill();});"))

    add(T("radial-gradient", 3, "gradient",
          intro() + "Fill the whole canvas with a radial gradient centred at (128, 128): white "
          "(#ffffff) at the centre (radius 0) to black (#000000) at radius 128. Areas beyond "
          "radius 128 (the corners) are black.",
          [chan(128, 128, 240, 255), chan(192, 128, 108, 148), chan(0, 0, 0, 15),
           "Math.abs(__forge.pixel(64,128)[0]-__forge.pixel(192,128)[0])<=6",
           "Math.abs(__forge.pixel(128,64)[0]-__forge.pixel(128,192)[0])<=6",
           "__forge.pixel(160,128)[0]>__forge.pixel(224,128)[0]+40", grey(160, 128)],
          visual((), 0.01, 8),
          "const gr=g.createRadialGradient(128,128,0,128,128,128);gr.addColorStop(0,'#ffffff');"
          "gr.addColorStop(1,'#000000');g.fillStyle=gr;g.fillRect(0,0,256,256);"))

    bars = [30, 80, 55, 100, 20]
    bar_checks = ["%s&&%s" % (col(28 + 50 * i, 240 - 2 * v + 4, "#4682b4"),
                              bg(28 + 50 * i, 240 - 2 * v - 4)) for i, v in enumerate(bars)]
    add(T("bar-chart", 3, "chart",
          intro() + "Fill the background white. Draw a bar chart of the data [30, 80, 55, 100, "
          "20] using filled #4682b4 rectangles: bar i (i = 0..4) is 40 px wide with its left "
          "edge at x = 8 + 50*i, its bottom at y = 240, and a height of 2 * value px. Draw "
          "nothing else (no axes, labels or borders).",
          bar_checks + [bg(53, 230), bg(28, 244), frac("#4682b4", 0.33, 0.37)],
          visual(["#4682b4"], 0.2),
          WHITE + "g.fillStyle='#4682b4';[30,80,55,100,20].forEach((v,i)=>g.fillRect(8+50*i,240-2*v,40,2*v));"))

    add(T("line-chart", 3, "chart",
          intro() + "Fill the background white. Draw a black (#000000) polyline 4 px wide "
          "through the points (20, 200), (80, 120), (140, 160), (200, 60), (240, 100), in that "
          "order. Draw nothing else.",
          [dark_near(50, 160), dark_near(110, 140), dark_near(170, 110), dark_near(220, 80),
           dark_near(200, 60, 3), bg(50, 60), bg(200, 200), bg(140, 100), bg(5, 5),
           frac("#000000", 0.004, 0.06)],
          visual(["#000000"], 0.003),
          WHITE + "g.strokeStyle='#000000';g.lineWidth=4;g.lineJoin='round';g.beginPath();"
          "[[20,200],[80,120],[140,160],[200,60],[240,100]].forEach(([x,y],i)=>i?g.lineTo(x,y):g.moveTo(x,y));g.stroke();"))

    add(T("pie-chart", 4, "chart",
          intro() + "Fill the background white. Draw a pie chart centred at (128, 128) with "
          "radius 100 for the shares [50%, 30%, 20%] in colours #e74c3c, #3498db, #2ecc71. The "
          "first slice starts at 12 o'clock and slices proceed clockwise in the given order.",
          [col(188, 128, "#e74c3c"), col(170, 86, "#e74c3c"), col(170, 170, "#e74c3c"),
           col(79, 163, "#3498db"), col(107, 184, "#3498db"), col(93, 79, "#2ecc71"),
           bg(5, 5), bg(128, 240), frac("#e74c3c", 0.22, 0.26), frac("#3498db", 0.125, 0.165),
           frac("#2ecc71", 0.08, 0.11)],
          visual(["#e74c3c", "#3498db", "#2ecc71"], 0.05, 4),
          WHITE + "let a=-Math.PI/2;[[0.5,'#e74c3c'],[0.3,'#3498db'],[0.2,'#2ecc71']].forEach(([s,f])=>"
          "{g.fillStyle=f;g.beginPath();g.moveTo(128,128);g.arc(128,128,100,a,a+s*2*Math.PI);"
          "g.closePath();g.fill();a+=s*2*Math.PI;});"))

    add(T("sine-wave", 3, "curve",
          intro() + "Fill the background white. Draw one period of y = 128 - 80*sin(2*pi*x/256) "
          "for x from 0 to 256 as a connected black (#000000) line 3 px wide (sample every x "
          "pixel). Draw nothing else.",
          [dark_in_col(64, 44, 52), dark_in_col(192, 204, 212), dark_in_col(128, 124, 132),
           dark_in_col(32, 67, 76), bg(64, 128), bg(64, 208), bg(192, 48), bg(10, 240),
           frac("#000000", 0.003, 0.06)],
          visual(["#000000"], 0.003),
          WHITE + "g.strokeStyle='#000000';g.lineWidth=3;g.beginPath();for(let x=0;x<=256;x++){"
          "const y=128-80*Math.sin(2*Math.PI*x/256);x?g.lineTo(x,y):g.moveTo(x,y);}g.stroke();"))

    add(T("alpha-overlap", 3, "compositing",
          intro() + "Fill the background white. Draw a filled #ff0000 rectangle at (32, 32) of "
          "size 128x128. Then draw a filled rectangle at (96, 96) of size 128x128 with colour "
          "rgba(0, 0, 255, 0.5) on top, using normal (source-over) blending.",
          [col(64, 64, "#ff0000", 10), col(128, 128, "#7f0080", 14), col(200, 200, "#7f7fff", 14),
           bg(20, 20), bg(200, 64), bg(64, 200)],
          visual(["#ff0000", "#7f7fff", "#7f0080"], 0.04, 3),
          WHITE + "g.fillStyle='#ff0000';g.fillRect(32,32,128,128);g.fillStyle='rgba(0,0,255,0.5)';"
          "g.fillRect(96,96,128,128);"))

    add(T("circle-grid", 3, "pattern",
          intro() + "Fill the background white. Draw a 4x4 grid of filled #008080 circles of "
          "radius 20, centred at (32 + 64*i, 32 + 64*j) for i, j = 0..3.",
          [count_cells("#008080", 4, 64, 32, 16), col(47, 32, "#008080"), bg(64, 64), bg(0, 0),
           bg(64, 32), bg(32, 64), frac("#008080", 0.28, 0.33)],
          visual(["#008080"], 0.2),
          WHITE + "g.fillStyle='#008080';for(let j=0;j<4;j++)for(let i=0;i<4;i++){g.beginPath();"
          "g.arc(32+64*i,32+64*j,20,0,Math.PI*2);g.fill();}"))

    add(T("text-label", 3, "text",
          intro() + "Fill the background white. Write the word FORGE in black (#000000), bold "
          "48px sans-serif, horizontally and vertically centred at (128, 128) (textAlign "
          "'center', textBaseline 'middle'). Draw nothing else.",
          [bg(5, 5), bg(250, 250), bg(5, 250), bg(250, 5),
           "(()=>{for(const y of [10,30,50,70,90,170,190,210,230,250])for(let x=0;x<256;x+=2){"
           "const p=__forge.pixel(x,y);if(p[3]>=128&&p[0]<100&&p[1]<100&&p[2]<100)return false}return true})()",
           "(()=>{let l=0,r=0;for(let y=100;y<=156;y+=2)for(let x=0;x<256;x+=2){const p=__forge.pixel(x,y);"
           "if(p[3]>=128&&p[0]<100&&p[1]<100&&p[2]<100){if(x<128)l++;else r++}}return l>=15&&r>=15})()",
           frac("#000000", 0.008, 0.2)],
          visual(["#000000"], 0.005),
          WHITE + "g.fillStyle='#000000';g.font='bold 48px sans-serif';g.textAlign='center';"
          "g.textBaseline='middle';g.fillText('FORGE',128,128);"))

    add(T("seeded-stars", 4, "random",
          intro() + "Fill the background with #000020. Treat the canvas as a 16x16 grid of 16x16 "
          "px cells. Using Math.random, pick exactly 20 distinct cells (re-draw on duplicates) "
          "and in each picked cell (cx, cy) draw a filled #ffff00 6x6 px square with its "
          "top-left corner at (cx*16 + 5, cy*16 + 5). Draw nothing else.",
          [count_cells("#ffff00", 16, 16, 8, 20),
           "(n=>n>=700&&n<=740)(Math.round(__forge.colorFraction('#ffff00',24)*65536))",
           count_cells("#ffff00", 16, 16, 1, 0), col(0, 0, "#000020", 10),
           col(255, 255, "#000020", 10), frac("#000020", 0.97, 0.995)],
          visual(["#000020", "#ffff00"], 0.005),
          "g.fillStyle='#000020';g.fillRect(0,0,256,256);const s=new Set();while(s.size<20)"
          "s.add(Math.floor(Math.random()*256));g.fillStyle='#ffff00';s.forEach(k=>"
          "g.fillRect((k%16)*16+5,Math.floor(k/16)*16+5,6,6));"))

    add(T("smiley", 4, "composite",
          intro() + "Fill the background white. Draw a smiley face: a filled #ffd700 circle of "
          "radius 100 centred at (128, 128); two filled black (#000000) eyes of radius 12 "
          "centred at (90, 100) and (166, 100); and a mouth stroked in black, 6 px wide, as the "
          "arc of radius 50 centred at (128, 128) from angle 0.2*pi to 0.8*pi (canvas angles, "
          "i.e. the lower part). Do not fill the mouth.",
          [dark(90, 100), dark(166, 100), dark_near(128, 178), dark_near(168, 157, 3),
           col(128, 128, "#ffd700"), col(128, 100, "#ffd700"), col(60, 128, "#ffd700"),
           col(128, 150, "#ffd700"), col(128, 215, "#ffd700"), bg(128, 240), bg(5, 5),
           frac("#ffd700", 0.42, 0.49)],
          visual(["#ffd700", "#000000"], 0.005, 3),
          WHITE + "g.fillStyle='#ffd700';g.beginPath();g.arc(128,128,100,0,Math.PI*2);g.fill();"
          "g.fillStyle='#000000';[[90,100],[166,100]].forEach(([x,y])=>{g.beginPath();"
          "g.arc(x,y,12,0,Math.PI*2);g.fill();});g.strokeStyle='#000000';g.lineWidth=6;"
          "g.beginPath();g.arc(128,128,50,0.2*Math.PI,0.8*Math.PI);g.stroke();"))
    return out


# ------------------------------------------------------------------ smoke
def smoke():
    i = lambda: intro(128, 128)
    return [
        T("smoke-fill", 1, "fill", i() + "Fill the entire canvas with #ff0000.",
          [col(2, 2, "#ff0000", 10), col(64, 64, "#ff0000", 10), col(125, 125, "#ff0000", 10),
           frac("#ff0000", 0.97, 1.0)],
          visual(["#ff0000"], 0.5, 1, non_blank=False),
          "g.fillStyle='#ff0000';g.fillRect(0,0,128,128);", 128, 128),
        T("smoke-split", 1, "fill",
          i() + "Fill the left half (x < 64) with #0000ff and the right half with #ffff00.",
          [col(10, 64, "#0000ff"), col(118, 64, "#ffff00"), frac("#0000ff", 0.45, 0.55),
           frac("#ffff00", 0.45, 0.55)],
          visual(["#0000ff", "#ffff00"], 0.3),
          "g.fillStyle='#0000ff';g.fillRect(0,0,64,128);g.fillStyle='#ffff00';g.fillRect(64,0,64,128);",
          128, 128),
        T("smoke-square", 1, "shapes",
          i() + "Fill the background white (#ffffff) and draw a filled black (#000000) square "
          "from (32, 32) to (96, 96) (64 px on each side).",
          [col(64, 64, "#000000"), col(35, 35, "#000000"), bg(28, 64), bg(100, 64),
           frac("#000000", 0.22, 0.28)],
          visual(["#000000", "#ffffff"], 0.1),
          WHITE + "g.fillStyle='#000000';g.fillRect(32,32,64,64);", 128, 128),
        T("smoke-circle", 2, "shapes",
          i() + "Fill the background white and draw a filled #00a000 circle of radius 40 "
          "centred at (64, 64).",
          [col(64, 64, "#00a000"), col(94, 64, "#00a000"), bg(110, 64), bg(5, 5),
           frac("#00a000", 0.28, 0.33)],
          visual(["#00a000"], 0.1),
          WHITE + "g.fillStyle='#00a000';g.beginPath();g.arc(64,64,40,0,Math.PI*2);g.fill();",
          128, 128),
        T("smoke-gradient", 2, "gradient",
          i() + "Fill the whole canvas with a horizontal linear gradient from black (#000000) "
          "at the left edge to white (#ffffff) at the right edge.",
          [chan(1, 64, 0, 20), chan(126, 64, 235, 255), chan(64, 64, 108, 148),
           "__forge.pixel(32,64)[0]<__forge.pixel(96,64)[0]"],
          visual((), 0.01, 6),
          "const gr=g.createLinearGradient(0,0,128,0);gr.addColorStop(0,'#000000');"
          "gr.addColorStop(1,'#ffffff');g.fillStyle=gr;g.fillRect(0,0,128,128);", 128, 128),
    ]


SUITES = {
    "smoke": ("1.0.0", "Five quick canvas tasks for end-to-end smoke tests (128x128).", smoke),
    "canvas-basic": ("1.0.0", "24 deterministic 2D-canvas tasks of graded difficulty (tag "
                     "difficulty:1..4): fills, shapes, gradients, patterns, charts, curves, text, "
                     "alpha compositing and seeded randomness. Checks probe pixels away from "
                     "edges; every task has a hand-written reference solution.", canvas_basic),
}


def build(name):
    version, desc, fn = SUITES[name]
    pairs = fn()
    doc = {"format": 1, "name": name, "version": version, "description": desc,
           "defaults": {"width": 256, "height": 256, "timeout_s": 10.0},
           "tasks": [t for t, _ in pairs], "references": {t["id"]: r for t, r in pairs}}
    return json.dumps(doc, indent=1, ensure_ascii=False) + "\n"


def main(argv):
    check = "--check" in argv
    stale = []
    for name in SUITES:
        path = OUT / (name + ".json")
        text = build(name)
        if check:
            # compare with normalised newlines (git may check files out with CRLF)
            if not path.exists() or path.read_text(encoding="utf-8").replace("\r\n", "\n") != text:
                stale.append(name)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
            print("wrote", path)
    if stale:
        print("stale suites:", stale)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
