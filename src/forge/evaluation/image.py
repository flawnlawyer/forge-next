"""PNG decoding/encoding and cheap image metrics for evaluation.

Standard library only. Pillow and NumPy are *optional accelerators*:

* ``decode_png`` uses Pillow when importable (fast, supports every PNG variant);
  otherwise a pure-Python decoder handles non-interlaced 8-bit greyscale, grey+alpha,
  RGB, RGBA and palette images (palette also at 1/2/4 bits), all five filter types.
  Interlaced and 16-bit images raise :class:`EvaluationError` on the pure path.
* Metrics use NumPy when importable, else plain Python loops. Both paths give the same
  results (tested).

All metrics work on :class:`Image` (straight RGBA, 8 bits per channel). Colours are
compared after compositing onto white, which is what a screenshot of the harness page
(white background) shows.
"""
from __future__ import annotations

import io
import struct
import zlib
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence, Tuple, Union

from forge.contracts.errors import EvaluationError

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_PIXELS = 4096 * 4096          # decompression-bomb guard
MAX_PNG_BYTES = 64 * 1024 * 1024

__all__ = [
    "Image", "decode_png", "decode_png_pure", "encode_png", "parse_hex", "is_flat", "is_blank",
    "distinct_colors", "color_coverage", "mean_abs_diff", "resize_nearest", "edge_density",
    "MAX_PIXELS",
]


# ------------------------------------------------------------ optional deps
def _pil():
    """Return the PIL.Image module or None. Tests monkeypatch this to force the pure path."""
    try:
        from PIL import Image as PILImage  # type: ignore
    except Exception:  # ImportError or a broken install
        return None
    return PILImage


def _np():
    """Return numpy or None. Tests monkeypatch this to force the pure path."""
    try:
        import numpy  # type: ignore
    except Exception:
        return None
    return numpy


# ------------------------------------------------------------------- Image
@dataclass(frozen=True)
class Image:
    """Decoded 8-bit straight-alpha RGBA image; ``rgba`` is row-major, 4 bytes per pixel."""
    width: int
    height: int
    rgba: bytes

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise EvaluationError("image dimensions must be positive",
                                  details={"width": self.width, "height": self.height})
        if len(self.rgba) != self.width * self.height * 4:
            raise EvaluationError("rgba buffer size does not match dimensions",
                                  details={"expected": self.width * self.height * 4,
                                           "actual": len(self.rgba)})

    def pixel(self, x: int, y: int) -> Tuple[int, int, int, int]:
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise EvaluationError("pixel out of range", details={"x": x, "y": y})
        i = (y * self.width + x) * 4
        b = self.rgba
        return b[i], b[i + 1], b[i + 2], b[i + 3]

    @property
    def size(self) -> Tuple[int, int]:
        return self.width, self.height


def parse_hex(color: str) -> Tuple[int, int, int]:
    """``"#rrggbb"`` (or ``"rrggbb"``) -> (r, g, b)."""
    s = color.strip().lstrip("#") if isinstance(color, str) else ""
    if len(s) != 6:
        raise EvaluationError("colour must be '#rrggbb'", details={"color": color})
    try:
        return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    except ValueError:
        raise EvaluationError("colour must be '#rrggbb'", details={"color": color}) from None


# ----------------------------------------------------------------- decoding
def decode_png(data: bytes) -> Image:
    """Decode PNG bytes to :class:`Image`. Raises :class:`EvaluationError` on bad input."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise EvaluationError("PNG data must be bytes")
    data = bytes(data)
    if len(data) > MAX_PNG_BYTES:
        raise EvaluationError("PNG too large", details={"bytes": len(data)})
    if not data.startswith(PNG_SIGNATURE):
        raise EvaluationError("not a PNG (bad signature)")
    pil = _pil()
    if pil is not None:
        return _decode_with_pillow(pil, data)
    return decode_png_pure(data)


def _decode_with_pillow(pil, data: bytes) -> Image:
    try:
        with pil.open(io.BytesIO(data)) as im:
            w, h = im.size
            if w * h > MAX_PIXELS:
                raise EvaluationError("PNG has too many pixels", details={"width": w, "height": h})
            rgba = im.convert("RGBA").tobytes()
    except EvaluationError:
        raise
    except Exception as exc:
        raise EvaluationError("Pillow could not decode PNG: %s" % exc) from exc
    return Image(w, h, rgba)


_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


def decode_png_pure(data: bytes) -> Image:
    """Pure-Python PNG decoder (see module docstring for the supported subset)."""
    data = bytes(data)
    if not data.startswith(PNG_SIGNATURE):
        raise EvaluationError("not a PNG (bad signature)")
    pos = len(PNG_SIGNATURE)
    ihdr = None
    palette: Optional[bytes] = None
    trns: Optional[bytes] = None
    idat = []
    seen_iend = False
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        start, end = pos + 8, pos + 8 + length
        if end + 4 > len(data):
            raise EvaluationError("truncated PNG chunk", details={"chunk": ctype.decode("latin1")})
        body = data[start:end]
        (crc,) = struct.unpack(">I", data[end:end + 4])
        if zlib.crc32(ctype + body) & 0xFFFFFFFF != crc:
            raise EvaluationError("PNG CRC mismatch", details={"chunk": ctype.decode("latin1")})
        pos = end + 4
        if ctype == b"IHDR":
            if length != 13:
                raise EvaluationError("bad IHDR length")
            ihdr = struct.unpack(">IIBBBBB", body)
        elif ctype == b"PLTE":
            palette = body
        elif ctype == b"tRNS":
            trns = body
        elif ctype == b"IDAT":
            idat.append(body)
        elif ctype == b"IEND":
            seen_iend = True
            break
    if ihdr is None:
        raise EvaluationError("PNG missing IHDR")
    if not idat:
        raise EvaluationError("PNG missing IDAT")
    if not seen_iend:
        raise EvaluationError("PNG missing IEND (truncated)")
    width, height, depth, ctype_, comp, filt, interlace = ihdr
    if width == 0 or height == 0:
        raise EvaluationError("PNG has zero dimension")
    if width * height > MAX_PIXELS:
        raise EvaluationError("PNG has too many pixels", details={"width": width, "height": height})
    if ctype_ not in _CHANNELS:
        raise EvaluationError("unsupported PNG colour type", details={"color_type": ctype_})
    if comp != 0 or filt != 0:
        raise EvaluationError("unsupported PNG compression/filter method")
    if interlace != 0:
        raise EvaluationError("interlaced PNG needs Pillow (install forge[vision])",
                              details={"interlace": interlace})
    if depth == 16:
        raise EvaluationError("16-bit PNG needs Pillow (install forge[vision])",
                              details={"bit_depth": depth})
    if depth != 8 and not (ctype_ == 3 and depth in (1, 2, 4)):
        raise EvaluationError("unsupported PNG bit depth for pure decoder",
                              details={"bit_depth": depth, "color_type": ctype_})
    channels = _CHANNELS[ctype_]
    bits_pp = channels * depth
    stride = (width * bits_pp + 7) // 8
    bpp = max(1, bits_pp // 8)
    expected = (stride + 1) * height
    try:
        d = zlib.decompressobj()
        raw = d.decompress(b"".join(idat), expected + 1)
    except zlib.error as exc:
        raise EvaluationError("corrupt PNG zlib stream: %s" % exc) from exc
    if len(raw) < expected:
        raise EvaluationError("PNG image data too short",
                              details={"expected": expected, "actual": len(raw)})
    pixels = _unfilter(raw, stride, height, bpp)
    return Image(width, height, _to_rgba(pixels, width, height, ctype_, depth, stride,
                                         palette, trns))


def _unfilter(raw: bytes, stride: int, height: int, bpp: int) -> bytes:
    out = bytearray(stride * height)
    prev = bytearray(stride)
    pos = 0
    for y in range(height):
        ftype = raw[pos]
        line = bytearray(raw[pos + 1:pos + 1 + stride])
        pos += stride + 1
        if ftype == 0:
            pass
        elif ftype == 1:  # Sub
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                if pa <= pb and pa <= pc:
                    pr = a
                elif pb <= pc:
                    pr = b
                else:
                    pr = c
                line[i] = (line[i] + pr) & 0xFF
        else:
            raise EvaluationError("invalid PNG filter type", details={"row": y, "filter": ftype})
        out[y * stride:(y + 1) * stride] = line
        prev = line
    return bytes(out)


def _to_rgba(px: bytes, w: int, h: int, ctype: int, depth: int, stride: int,
             palette: Optional[bytes], trns: Optional[bytes]) -> bytes:
    n = w * h
    if ctype == 6:
        return px
    out = bytearray(n * 4)
    if ctype == 2:
        out[0::4] = px[0::3]
        out[1::4] = px[1::3]
        out[2::4] = px[2::3]
        out[3::4] = b"\xff" * n
        if trns is not None and len(trns) >= 6:
            key = (trns[1], trns[3], trns[5])
            for i in range(n):
                if (px[3 * i], px[3 * i + 1], px[3 * i + 2]) == key:
                    out[4 * i + 3] = 0
        return bytes(out)
    if ctype == 0:
        out[0::4] = px
        out[1::4] = px
        out[2::4] = px
        out[3::4] = b"\xff" * n
        if trns is not None and len(trns) >= 2:
            key = trns[1]
            for i in range(n):
                if px[i] == key:
                    out[4 * i + 3] = 0
        return bytes(out)
    if ctype == 4:
        g = px[0::2]
        out[0::4] = g
        out[1::4] = g
        out[2::4] = g
        out[3::4] = px[1::2]
        return bytes(out)
    # ctype == 3, palette
    if palette is None or len(palette) % 3:
        raise EvaluationError("palette PNG missing/invalid PLTE")
    entries = len(palette) // 3
    alpha = trns or b""
    lut = [(palette[3 * i], palette[3 * i + 1], palette[3 * i + 2],
            alpha[i] if i < len(alpha) else 255) for i in range(entries)]
    if depth == 8:
        indices: Iterable[int] = px
    else:
        per = 8 // depth
        mask = (1 << depth) - 1
        idx = []
        for y in range(h):
            row = px[y * stride:(y + 1) * stride]
            for x in range(w):
                byte = row[x // per]
                shift = 8 - depth * (x % per + 1)
                idx.append((byte >> shift) & mask)
        indices = idx
    j = 0
    for i in indices:
        if i >= entries:
            raise EvaluationError("palette index out of range", details={"index": i})
        out[j:j + 4] = bytes(lut[i])
        j += 4
    return bytes(out)


# ----------------------------------------------------------------- encoding
def _chunk(ctype: bytes, body: bytes) -> bytes:
    return (struct.pack(">I", len(body)) + ctype + body
            + struct.pack(">I", zlib.crc32(ctype + body) & 0xFFFFFFFF))


def encode_png(rgba: bytes, width: int, height: int, *, color_type: int = 6,
               filters: Union[int, Sequence[int]] = 0, level: int = 6) -> bytes:
    """Encode straight RGBA bytes as an 8-bit PNG (pure Python; used by tests/fakes).

    ``color_type``: 6 RGBA, 2 RGB (alpha dropped), 4 grey+alpha, 0 grey (grey = red channel).
    ``filters``: one filter type 0..4 for every row, or a sequence cycled per row.
    """
    if len(rgba) != width * height * 4:
        raise EvaluationError("rgba buffer size does not match dimensions")
    if color_type not in (0, 2, 4, 6):
        raise EvaluationError("encode_png supports colour types 0, 2, 4, 6")
    src = bytes(rgba)
    if color_type == 6:
        px = src
    elif color_type == 2:
        b = bytearray(width * height * 3)
        b[0::3], b[1::3], b[2::3] = src[0::4], src[1::4], src[2::4]
        px = bytes(b)
    elif color_type == 4:
        b = bytearray(width * height * 2)
        b[0::2], b[1::2] = src[0::4], src[3::4]
        px = bytes(b)
    else:
        px = src[0::4]
    bpp = _CHANNELS[color_type]
    stride = width * bpp
    seq = [filters] if isinstance(filters, int) else list(filters)
    if not seq or any(f not in (0, 1, 2, 3, 4) for f in seq):
        raise EvaluationError("PNG filter types must be 0..4")
    raw = bytearray()
    prev = bytes(stride)
    for y in range(height):
        line = px[y * stride:(y + 1) * stride]
        f = seq[y % len(seq)]
        raw.append(f)
        raw += _filter_line(f, line, prev, bpp)
        prev = line
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return (PNG_SIGNATURE + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(bytes(raw), level)) + _chunk(b"IEND", b""))


def _filter_line(f: int, line: bytes, prev: bytes, bpp: int) -> bytes:
    if f == 0:
        return line
    out = bytearray(len(line))
    for i in range(len(line)):
        a = line[i - bpp] if i >= bpp else 0
        b = prev[i]
        c = prev[i - bpp] if i >= bpp else 0
        if f == 1:
            pred = a
        elif f == 2:
            pred = b
        elif f == 3:
            pred = (a + b) >> 1
        else:
            p = a + b - c
            pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
            pred = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
        out[i] = (line[i] - pred) & 0xFF
    return bytes(out)


# ------------------------------------------------------------------ metrics
def _rgb_over_white(img: Image):
    """Composite onto white; returns (r, g, b) as bytes (pure) or uint8 arrays (numpy)."""
    np = _np()
    if np is not None:
        a = np.frombuffer(img.rgba, dtype=np.uint8).reshape(-1, 4).astype(np.int32)
        alpha = a[:, 3:4]
        rgb = (a[:, :3] * alpha + 255 * (255 - alpha) + 127) // 255
        return np, rgb
    b = img.rgba
    if all(x == 255 for x in b[3::4]):
        return None, (b[0::4], b[1::4], b[2::4])
    r = bytearray(len(b) // 4)
    g = bytearray(len(r))
    bl = bytearray(len(r))
    for i in range(len(r)):
        al = b[4 * i + 3]
        inv = 255 * (255 - al)
        r[i] = (b[4 * i] * al + inv + 127) // 255
        g[i] = (b[4 * i + 1] * al + inv + 127) // 255
        bl[i] = (b[4 * i + 2] * al + inv + 127) // 255
    return None, (bytes(r), bytes(g), bytes(bl))


def is_flat(img: Image, tolerance: int = 0) -> bool:
    """True if every pixel (composited on white) is within ``tolerance`` of the first pixel."""
    np, rgb = _rgb_over_white(img)
    if np is not None:
        return bool((np.abs(rgb - rgb[0]) <= tolerance).all())
    r, g, b = rgb
    r0, g0, b0 = r[0], g[0], b[0]
    if tolerance == 0:
        return (r.count(r0) == len(r) and g.count(g0) == len(g) and b.count(b0) == len(b))
    return all(abs(r[i] - r0) <= tolerance and abs(g[i] - g0) <= tolerance
               and abs(b[i] - b0) <= tolerance for i in range(len(r)))


def is_blank(img: Image, tolerance: int = 4) -> bool:
    """A blank image is (nearly) one flat colour: nothing visible was drawn."""
    return is_flat(img, tolerance)


def distinct_colors(img: Image, *, bits: int = 4, min_fraction: float = 0.0) -> int:
    """Number of distinct colours after quantising each channel to ``bits`` bits.

    Colours covering less than ``min_fraction`` of the pixels are ignored (anti-aliasing
    fringes create many rare colours).
    """
    if not 1 <= bits <= 8:
        raise EvaluationError("bits must be in 1..8")
    shift = 8 - bits
    np, rgb = _rgb_over_white(img)
    n = img.width * img.height
    threshold = min_fraction * n
    if np is not None:
        q = rgb >> shift
        keys = (q[:, 0] << 16) | (q[:, 1] << 8) | q[:, 2]
        _, counts = np.unique(keys, return_counts=True)
        return int((counts > threshold).sum() if threshold > 0 else len(counts))
    r, g, b = rgb
    counts: dict = {}
    for i in range(n):
        k = ((r[i] >> shift) << 16) | ((g[i] >> shift) << 8) | (b[i] >> shift)
        counts[k] = counts.get(k, 0) + 1
    if threshold > 0:
        return sum(1 for c in counts.values() if c > threshold)
    return len(counts)


def color_coverage(img: Image, color: str, tolerance: int = 24) -> float:
    """Fraction of pixels whose colour (on white) is within ``tolerance`` per channel."""
    tr, tg, tb = parse_hex(color)
    np, rgb = _rgb_over_white(img)
    n = img.width * img.height
    if np is not None:
        target = np.array([tr, tg, tb], dtype=np.int32)
        hit = (np.abs(rgb - target) <= tolerance).all(axis=1)
        return float(hit.sum()) / n
    r, g, b = rgb
    t = tolerance
    hits = 0
    for i in range(n):
        if abs(r[i] - tr) <= t and abs(g[i] - tg) <= t and abs(b[i] - tb) <= t:
            hits += 1
    return hits / n


def resize_nearest(img: Image, width: int, height: int) -> Image:
    """Nearest-neighbour resize (pixel centres)."""
    if width <= 0 or height <= 0:
        raise EvaluationError("target size must be positive")
    if (width, height) == img.size:
        return img
    xs = [min(img.width - 1, (2 * x + 1) * img.width // (2 * width)) for x in range(width)]
    ys = [min(img.height - 1, (2 * y + 1) * img.height // (2 * height)) for y in range(height)]
    src = img.rgba
    out = bytearray(width * height * 4)
    j = 0
    for y in ys:
        base = y * img.width * 4
        for x in xs:
            i = base + 4 * x
            out[j:j + 4] = src[i:i + 4]
            j += 4
    return Image(width, height, bytes(out))


def mean_abs_diff(a: Image, b: Image) -> float:
    """Mean absolute RGB difference in [0, 1] (on white); ``b`` is resized to ``a``'s size."""
    if b.size != a.size:
        b = resize_nearest(b, a.width, a.height)
    np, ra = _rgb_over_white(a)
    _, rb = _rgb_over_white(b)
    n = a.width * a.height * 3
    if np is not None:
        return float(np.abs(ra - rb).sum()) / (255.0 * n)
    total = 0
    for ca, cb in zip(ra, rb):
        total += sum(abs(x - y) for x, y in zip(ca, cb))
    return total / (255.0 * n)


def _luma(img: Image):
    np, rgb = _rgb_over_white(img)
    if np is not None:
        return np, (rgb[:, 0] * 299 + rgb[:, 1] * 587 + rgb[:, 2] * 114) // 1000
    r, g, b = rgb
    return None, [(r[i] * 299 + g[i] * 587 + b[i] * 114) // 1000 for i in range(len(r))]


def edge_density(img: Image, threshold: int = 32) -> float:
    """Fraction of pixels whose luma gradient |dx| + |dy| (forward differences) exceeds
    ``threshold``. Last row/column are compared with themselves (gradient 0)."""
    w, h = img.width, img.height
    np, lum = _luma(img)
    if np is not None:
        L = lum.reshape(h, w)
        dx = np.zeros_like(L)
        dy = np.zeros_like(L)
        dx[:, :-1] = np.abs(L[:, 1:] - L[:, :-1])
        dy[:-1, :] = np.abs(L[1:, :] - L[:-1, :])
        return float(((dx + dy) > threshold).sum()) / (w * h)
    hits = 0
    for y in range(h):
        row = y * w
        for x in range(w):
            v = lum[row + x]
            gx = abs(lum[row + x + 1] - v) if x + 1 < w else 0
            gy = abs(lum[row + w + x] - v) if y + 1 < h else 0
            if gx + gy > threshold:
                hits += 1
    return hits / (w * h)
