"""Extract a single JavaScript program from model output. Text processing only — never executes it."""
from __future__ import annotations

import re
from typing import List, Optional, Tuple

from forge.contracts.errors import CodeExtractionError

DEFAULT_MAX_BYTES = 256 * 1024

_INVISIBLE = dict.fromkeys(map(ord, "﻿​‌‍⁠᠎­"), None)
# Every scan of model output must take time proportional to its length: a regular expression that starts over at each
# position holds the interpreter lock, and then neither the job timeout nor a cancel can run.
_FENCE_OPEN = re.compile(r"`{3,}|~{3,}")
_FENCE_LANG = re.compile(r"[ \t]*([A-Za-z0-9_+.#-]*)")
_JS_LANGS = {"js", "javascript", "jsx", "mjs", "cjs", "ecmascript", "node"}
_TS_LANGS = {"ts", "typescript", "tsx"}
_HTML_LANGS = {"html", "htm", "xhtml", "svg+html"}
_SCRIPT_OPEN = re.compile(r"<script\b", re.I)
_SCRIPT_CLOSE = re.compile(r"</script\s*>", re.I)
_SRC_ATTR = re.compile(r"\bsrc\s*=", re.I)
_STATIC_IMPORT = re.compile(r"^[^\S\n]*import\s*(?:[\w$*{]|['\"])", re.M)
_DYNAMIC_IMPORT = re.compile(r"\bimport\s*\(")
_REQUIRE = re.compile(r"(?<![\w$.])require\s*\(")
_EXPORT = re.compile(r"^[^\S\n]*export\s+(?:default\s+)?", re.M)
_JS_HINT = re.compile(r"(\b(const|let|var|function|document|ctx|canvas|return|for|if)\b|=>|;\s*$)", re.M)
_HTML_DOC = re.compile(r"^\s*(<!doctype html|<html\b|<body\b|<head\b|<canvas\b|<script\b)", re.I)


def _clean(text: str) -> str:
    text = text.translate(_INVISIBLE).replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    return text


def _has_script_src(text: str) -> bool:
    """Is there a ``<script ... src=`` tag, closed or not?"""
    pos = 0
    while True:
        m = _SCRIPT_OPEN.search(text, pos)
        if m is None:
            return False
        end = text.find(">", m.end())
        if _SRC_ATTR.search(text, m.end(), len(text) if end < 0 else end + 1):
            return True
        if end < 0:
            return False
        pos = end + 1


def _script_blocks(text: str) -> List[Tuple[str, str]]:
    """(attributes, body) of every complete ``<script>...</script>``."""
    out = []
    pos = 0
    while True:
        m = _SCRIPT_OPEN.search(text, pos)
        end = text.find(">", m.end()) if m else -1
        close = _SCRIPT_CLOSE.search(text, end + 1) if end >= 0 else None
        if m is None or close is None:
            return out
        out.append((text[m.end():end], text[end + 1:close.start()]))
        pos = close.end()


def _scripts_from_html(html: str) -> Optional[str]:
    if _has_script_src(html):
        raise CodeExtractionError("external <script src=...> is not allowed", details={"reason": "script_src"})
    bodies = []
    for attrs, body in _script_blocks(html):
        attrs = attrs.lower()
        if "type=" in attrs and not re.search(r"type\s*=\s*['\"]?(text/javascript|application/javascript|module)", attrs):
            continue  # e.g. type="text/template"
        if body.strip():
            bodies.append(body.strip("\n"))
    return "\n".join(bodies) if bodies else None


def _strip_script_tags(code: str) -> str:
    s = code.strip()
    m = re.fullmatch(r"<script\b[^>]*>(.*?)</script\s*>", s, re.I | re.S)
    if m and not _SRC_ATTR.search(s, 0, s.index(">") + 1):
        return m.group(1)
    return code


def _blocks(text: str) -> List[Tuple[str, str]]:
    """(language, body) of every fenced block; an unclosed one runs to the end of the text."""
    out = []
    lines = text.split("\n")
    fence = lang = ""
    start = 0
    for i, line in enumerate(lines):
        if fence:
            if line.strip(" \t") == fence:
                out.append((lang, "\n".join(lines[start:i])))
                fence = ""
            continue
        m = _FENCE_OPEN.search(line)
        if m and i + 1 < len(lines):
            fence, start = m.group(), i + 1
            lang = _FENCE_LANG.match(line, m.end()).group(1).lower()  # type: ignore[union-attr]  # always matches
    if fence:
        out.append((lang, "\n".join(lines[start:])))
    return out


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
    if _script_blocks(text) or _has_script_src(text):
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
    if _has_script_src(code):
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
