import io
import random
import struct
import zlib

import pytest

from forge.contracts.errors import EvaluationError
from forge.evaluation import image as im
from forge.evaluation.image import Image, decode_png, decode_png_pure, encode_png


def rand_rgba(w, h, seed=0, opaque=False):
    rng = random.Random(seed)
    b = bytearray(rng.getrandbits(8) for _ in range(w * h * 4))
    if opaque:
        b[3::4] = b"\xff" * (w * h)
    return bytes(b)


@pytest.fixture
def no_pil(monkeypatch):
    monkeypatch.setattr(im, "_pil", lambda: None)


@pytest.fixture
def no_np(monkeypatch):
    monkeypatch.setattr(im, "_np", lambda: None)


def pil():
    return pytest.importorskip("PIL.Image")


# ------------------------------------------------------------ decoder
@pytest.mark.parametrize("filters", [0, 1, 2, 3, 4, [0, 1, 2, 3, 4]])
def test_roundtrip_every_filter_type_pure(filters, no_pil):
    w, h = 13, 11
    data = rand_rgba(w, h, seed=7)
    img = decode_png(encode_png(data, w, h, filters=filters))
    assert (img.width, img.height) == (w, h)
    assert img.rgba == data


@pytest.mark.parametrize("filters", [1, 2, 3, 4, [4, 3, 2, 1, 0]])
@pytest.mark.parametrize("color_type", [0, 2, 4, 6])
def test_pure_matches_pillow_on_our_encoder(filters, color_type):
    P = pil()
    w, h = 17, 9
    png = encode_png(rand_rgba(w, h, seed=color_type), w, h, color_type=color_type, filters=filters)
    expected = P.open(io.BytesIO(png)).convert("RGBA").tobytes()
    assert decode_png_pure(png).rgba == expected


@pytest.mark.parametrize("mode", ["L", "LA", "RGB", "RGBA", "P", "P4", "Ptrns", "RGBtrns"])
def test_pure_matches_pillow_on_pillow_encoded(mode):
    P = pil()
    w, h = 31, 23
    base = P.frombytes("RGBA", (w, h), rand_rgba(w, h, seed=3))
    kw = {}
    if mode in ("L", "LA", "RGB", "RGBA"):
        src = base.convert(mode)
    elif mode == "P":
        src = base.convert("RGB").quantize(colors=200)
    elif mode == "P4":
        src = base.convert("RGB").quantize(colors=16)
        kw["bits"] = 4
    elif mode == "Ptrns":
        src = base.convert("RGB").quantize(colors=8)
        src.info["transparency"] = 2
        kw["transparency"] = 2
    else:  # RGB with tRNS colour key
        src = P.new("RGB", (w, h), (10, 20, 30))
        src.paste((200, 100, 50), (5, 5, 15, 15))
        kw["transparency"] = (10, 20, 30)
    buf = io.BytesIO()
    src.save(buf, "PNG", **kw)
    png = buf.getvalue()
    expected = P.open(io.BytesIO(png)).convert("RGBA").tobytes()
    assert decode_png_pure(png).rgba == expected


def test_pillow_encoded_optimized_uses_adaptive_filters():
    P = pil()
    w, h = 64, 64
    src = P.frombytes("RGBA", (w, h), rand_rgba(w, h, seed=11))
    buf = io.BytesIO()
    src.save(buf, "PNG", optimize=True)
    assert decode_png_pure(buf.getvalue()).rgba == src.tobytes()


def _patch_ihdr(png, **changes):
    w, h, depth, ct, comp, filt, inter = struct.unpack(">IIBBBBB", png[16:29])
    vals = dict(w=w, h=h, depth=depth, ct=ct, comp=comp, filt=filt, inter=inter)
    vals.update(changes)
    body = struct.pack(">IIBBBBB", vals["w"], vals["h"], vals["depth"], vals["ct"], vals["comp"],
                       vals["filt"], vals["inter"])
    crc = struct.pack(">I", zlib.crc32(b"IHDR" + body) & 0xFFFFFFFF)
    return png[:16] + body + crc + png[33:]


def test_interlaced_rejected_by_pure_decoder(no_pil):
    png = _patch_ihdr(encode_png(rand_rgba(4, 4), 4, 4), inter=1)
    with pytest.raises(EvaluationError, match="interlaced"):
        decode_png(png)


def test_16bit_rejected_pure_but_decoded_with_pillow(monkeypatch):
    P = pil()
    src = P.new("I;16", (5, 4), 40000)
    buf = io.BytesIO()
    src.save(buf, "PNG")
    png = buf.getvalue()
    assert png[24] == 16  # bit depth byte in IHDR
    with pytest.raises(EvaluationError, match="16-bit"):
        decode_png_pure(png)
    img = decode_png(png)  # Pillow available -> decoded
    assert (img.width, img.height) == (5, 4)


@pytest.mark.parametrize("mutate,msg", [
    (lambda p: b"GIF89a" + p[6:], "signature"),
    (lambda p: p[:40] + bytes([p[40] ^ 0xFF]) + p[41:], "CRC"),
    (lambda p: p[:-20], "truncated|IEND|short"),
])
def test_corrupt_png_raises(mutate, msg, no_pil):
    png = encode_png(rand_rgba(8, 8), 8, 8)
    with pytest.raises(EvaluationError, match=msg):
        decode_png(mutate(png))


def test_invalid_filter_type_raises():
    raw = b"\x07" + b"\x00" * 4
    body = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)

    def chunk(t, b):
        return struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b) & 0xFFFFFFFF)

    png = im.PNG_SIGNATURE + chunk(b"IHDR", body) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    with pytest.raises(EvaluationError, match="filter"):
        decode_png_pure(png)


def test_too_many_pixels_rejected():
    body = struct.pack(">IIBBBBB", 5000, 5000, 8, 6, 0, 0, 0)

    def chunk(t, b):
        return struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b) & 0xFFFFFFFF)

    png = im.PNG_SIGNATURE + chunk(b"IHDR", body) + chunk(b"IDAT", zlib.compress(b"")) + chunk(b"IEND", b"")
    with pytest.raises(EvaluationError, match="too many pixels"):
        decode_png_pure(png)


def test_non_bytes_and_bad_image():
    with pytest.raises(EvaluationError):
        decode_png("not bytes")
    with pytest.raises(EvaluationError):
        Image(2, 2, b"\x00" * 15)
    with pytest.raises(EvaluationError):
        Image(2, 2, b"\x00" * 16).pixel(2, 0)


# ------------------------------------------------------------ metrics
def solid(w, h, c):
    return Image(w, h, bytes(c) * (w * h))


def split_img():
    """8x4: left half red, right half blue, one transparent pixel at (0,0)."""
    w, h = 8, 4
    b = bytearray()
    for y in range(h):
        for x in range(w):
            b += bytes((255, 0, 0, 255) if x < 4 else (0, 0, 255, 255))
    b[0:4] = bytes((0, 0, 0, 0))
    return Image(w, h, bytes(b))


@pytest.fixture(params=["numpy", "pure"])
def backend(request, monkeypatch):
    if request.param == "numpy":
        pytest.importorskip("numpy")
    else:
        monkeypatch.setattr(im, "_np", lambda: None)
    return request.param


def test_flat_and_blank(backend):
    assert im.is_flat(solid(4, 4, (10, 20, 30, 255)))
    assert im.is_blank(solid(4, 4, (0, 0, 0, 0)))  # transparent composites to white
    assert not im.is_blank(split_img())
    near = Image(2, 1, bytes((100, 100, 100, 255, 103, 100, 100, 255)))
    assert not im.is_flat(near, 0) and im.is_flat(near, 3) and im.is_blank(near)


def test_distinct_colors(backend):
    s = split_img()
    assert im.distinct_colors(s) == 3          # red, blue, white (transparent pixel)
    assert im.distinct_colors(s, min_fraction=0.05) == 2
    assert im.distinct_colors(solid(3, 3, (1, 2, 3, 255))) == 1
    with pytest.raises(EvaluationError):
        im.distinct_colors(s, bits=0)


def test_color_coverage(backend):
    s = split_img()
    assert im.color_coverage(s, "#ff0000") == pytest.approx(15 / 32)
    assert im.color_coverage(s, "#0000ff") == pytest.approx(16 / 32)
    assert im.color_coverage(s, "#ffffff") == pytest.approx(1 / 32)
    assert im.color_coverage(s, "#f00000", tolerance=0) == 0.0
    assert im.color_coverage(s, "#f00000", tolerance=15) == pytest.approx(15 / 32)
    half = Image(1, 1, bytes((0, 0, 255, 128)))  # 50% blue over white
    assert im.color_coverage(half, "#7f7fff", tolerance=1) == 1.0
    with pytest.raises(EvaluationError):
        im.color_coverage(s, "red")


def test_mean_abs_diff_and_resize(backend):
    a = solid(4, 4, (0, 0, 0, 255))
    b = solid(2, 2, (255, 255, 255, 255))
    assert im.mean_abs_diff(a, b) == pytest.approx(1.0)
    assert im.mean_abs_diff(a, a) == 0.0
    c = solid(4, 4, (51, 102, 0, 255))
    assert im.mean_abs_diff(a, c) == pytest.approx((51 + 102) / (3 * 255))
    r = im.resize_nearest(split_img(), 4, 2)
    assert r.pixel(0, 0)[:3] == (255, 0, 0) and r.pixel(3, 1)[:3] == (0, 0, 255)
    assert im.resize_nearest(split_img(), 8, 4) is not None


def test_edge_density(backend):
    assert im.edge_density(solid(5, 5, (9, 9, 9, 255))) == 0.0
    s = split_img()
    # vertical edge between x=3 and x=4 on every row -> 4 pixels; plus the white pixel at
    # (0,0) differs from its right and lower neighbours -> (0,0) only (forward differences)
    assert im.edge_density(s) == pytest.approx(5 / 32)


def test_numpy_and_pure_agree_on_random_image(monkeypatch):
    pytest.importorskip("numpy")
    a = Image(20, 15, rand_rgba(20, 15, seed=5))
    b = Image(10, 9, rand_rgba(10, 9, seed=6))
    fns = [lambda: im.distinct_colors(a), lambda: im.distinct_colors(a, bits=2, min_fraction=0.01),
           lambda: im.color_coverage(a, "#808080", 60), lambda: im.mean_abs_diff(a, b),
           lambda: im.edge_density(a), lambda: im.is_blank(a)]
    with_np = [f() for f in fns]
    monkeypatch.setattr(im, "_np", lambda: None)
    pure = [f() for f in fns]
    for x, y in zip(with_np, pure):
        assert x == pytest.approx(y)
