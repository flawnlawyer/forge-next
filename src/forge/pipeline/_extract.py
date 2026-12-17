"""Extract a single JavaScript program from model output. Text processing only — never executes it."""
from __future__ import annotations

import re
from typing import List, Optional, Tuple

from forge.contracts.errors import CodeExtractionError

DEFAULT_MAX_BYTES = 256 * 1024

_INVISIBLE = dict.fromkeys(map(ord, "﻿​‌‍⁠᠎­"), None)
_FENCE = re.compile(r"(?P<fence>```+|~~~+)[ \t]*(?P<lang>[A-Za-z0-9_+.#-]*)[^\n]*\n(?P<body>.*?)(?:\n[ \t]*(?P=fence)[ \t]*(?:\n|$)|\Z)",
                    re.S)
_JS_LANGS = {"js", "javascript", "jsx", "mjs", "cjs", "ecmascript", "node"}
_TS_LANGS = {"ts", "typescript", "tsx"}
_HTML_LANGS = {"html", "htm", "xhtml", "svg+html"}
_SCRIPT_BLOCK = re.compile(r"<script\b(?P<attrs>[^>]*)>(?P<body>.*?)</script\s*>", re.I | re.S)
_SCRIPT_SRC = re.compile(r"<script\b[^>]*\bsrc\s*=", re.I)
_STATIC_IMPORT = re.compile(r"^\s*import\s*(?:[\w$*{]|['\"])", re.M)
_DYNAMIC_IMPORT = re.compile(r"\bimport\s*\(")
_REQUIRE = re.compile(r"(?<![\w$.])require\s*\(")
_EXPORT = re.compile(r"^\s*export\s+(?:default\s+)?", re.M)
_JS_HINT = re.compile(r"(\b(const|let|var|function|document|ctx|canvas|return|for|if)\b|=>|;\s*$)", re.M)
_HTML_DOC = re.compile(r"^\s*(<!doctype html|<html\b|<body\b|<head\b|<canvas\b|<script\b)", re.I)


def _clean(text: str) -> str:
    text = text.translate(_INVISIBLE).replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    return text


def _scripts_from_html(html: str) -> Optional[str]:
    if _SCRIPT_SRC.search(html):
        raise CodeExtractionError("external <script src=...> is not allowed", details={"reason": "script_src"})
    bodies = []
    for m in _SCRIPT_BLOCK.finditer(html):
        attrs = m.group("attrs").lower()
        if "type=" in attrs and not re.search(r"type\s*=\s*['\"]?(text/javascript|application/javascript|module)", attrs):
            continue  # e.g. type="text/template"
        if m.group("body").strip():
            bodies.append(m.group("body").strip("\n"))
    return "\n".join(bodies) if bodies else None


def _strip_script_tags(code: str) -> str:
    s = code.strip()
    m = re.fullmatch(r"<script\b[^>]*>(.*?)</script\s*>", s, re.I | re.S)
    if m and not _SCRIPT_SRC.match(s):
        return m.group(1)
    return code


def _blocks(text: str) -> List[Tuple[str, str]]:
    return [(m.group("lang").lower(), m.group("body")) for m in _FENCE.finditer(text)]


def _choose(text: str) -> str:
    blocks = _blocks(text)
    js, ts, html, plain = [], [], [], []
    for lang, body in blocks:
        if not body.strip():
            continue
        if lang in _JS_LANGS:
            js.append(body)
        elif lang in _HTML_LANGS or (not lang and _HTML_DOC.match(body)):
            html.append(body)
        elif lang in _TS_LANGS:
            ts.append(body)
        elif not lang:
            plain.append(body)
    if js:
        return max(js, key=len)
    if html:
        for body in sorted(html, key=len, reverse=True):
            got = _scripts_from_html(body)
            if got:
                return got
    js_like = [b for b in plain if _JS_HINT.search(b)]
    if js_like:
        return max(js_like, key=len)
    if ts:
        return max(ts, key=len)
    if blocks:
        raise CodeExtractionError("no JavaScript code block found",
                                  details={"languages": sorted({lang or "<none>" for lang, _ in blocks})})
    # no fences at all: raw HTML document or bare code
    if _SCRIPT_BLOCK.search(text) or _SCRIPT_SRC.search(text):
        got = _scripts_from_html(text)
        if got:
            return got
    stripped = text.strip()
    if stripped and _JS_HINT.search(stripped) and not _looks_like_prose(stripped):
        return stripped
    raise CodeExtractionError("no code found in model output", details={"chars": len(text)})


def _looks_like_prose(s: str) -> bool:
    lines = [ln for ln in s.splitlines() if ln.strip()]
    if not lines:
        return True
    codeish = sum(1 for ln in lines if re.search(r"[;{}()=]\s*$|^\s*(//|/\*|\*)", ln))
    return codeish / len(lines) < 0.5


def extract_code(text: str, *, max_bytes: int = DEFAULT_MAX_BYTES) -> str:
    """Return the single JavaScript program in ``text`` or raise :class:`CodeExtractionError`.

    Preference: largest ```js/javascript block > inline <script> bodies of an html block >
    largest unlabelled block that looks like JS > ts block > unfenced code. Rejects external
    ``<script src>``, ES ``import`` / dynamic ``import()`` / ``require()``, empty and oversized code.
    """
    if not isinstance(text, str):
        raise CodeExtractionError("model output must be a string", details={"type": type(text).__name__})
    if len(text) > 16 * max_bytes:
        raise CodeExtractionError("model output too large", details={"reason": "too_large", "chars": len(text)})
    code = _strip_script_tags(_choose(_clean(text)))
    if _SCRIPT_SRC.search(code):
        raise CodeExtractionError("external <script src=...> is not allowed", details={"reason": "script_src"})
    if _STATIC_IMPORT.search(code) or _DYNAMIC_IMPORT.search(code):
        raise CodeExtractionError("ES module imports are not allowed (no external code)",
                                  details={"reason": "import"})
    if _REQUIRE.search(code):
        raise CodeExtractionError("require() is not available in the browser sandbox",
                                  details={"reason": "require"})
    code = _EXPORT.sub("", code)
    code = code.strip("\n")
    if not code.strip():
        raise CodeExtractionError("extracted code is empty", details={"reason": "empty"})
    size = len(code.encode("utf-8", "surrogatepass"))
    if size > max_bytes:
        raise CodeExtractionError("extracted code exceeds size limit",
                                  details={"reason": "too_large", "size": size, "max_bytes": max_bytes})
    return code + "\n"
