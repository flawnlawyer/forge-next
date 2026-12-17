import pytest

from forge.contracts.errors import CodeExtractionError
from forge.pipeline import extract_code

JS = "const c = document.getElementById('forge-canvas');\nconst ctx = c.getContext('2d');\nctx.fillRect(0, 0, 10, 10);"

OK_CASES = [
    # (name, model output, substring expected in result, substring that must NOT be in result)
    ("js_fence", "Here:\n```js\n%s\n```\nDone." % JS, "fillRect", "Here"),
    ("javascript_fence", "```javascript\n%s\n```" % JS, "getContext", "```"),
    ("uppercase_lang", "```JavaScript\n%s\n```" % JS, "fillRect", None),
    ("largest_js_block", "```js\nconsole.log(1);\n```\ntext\n```js\n%s\n```" % JS, "fillRect", "console.log(1)"),
    ("js_preferred_over_plain", "```\nfoo();\n```\n```javascript\n%s\n```" % JS, "fillRect", "foo()"),
    ("plain_fence", "```\n%s\n```" % JS, "fillRect", None),
    ("tilde_fence", "~~~js\n%s\n~~~" % JS, "fillRect", None),
    ("html_fence_scripts", "```html\n<!DOCTYPE html><html><body><canvas id=\"forge-canvas\"></canvas>"
     "<script>\n%s\n</script><script>ctx.fillStyle='red';</script></body></html>\n```" % JS, "fillStyle", "<canvas"),
    ("html_no_fence", "<html><body><script>%s</script></body></html>" % JS, "fillRect", "<body>"),
    ("unclosed_fence_truncated", "```javascript\n%s\nctx.fillStyle = 'blue'" % JS, "fillStyle = 'blue'", "```"),
    ("bare_code", JS, "fillRect", None),
    ("bom_and_zero_width", "﻿```js\nconst a​ = 1;‍\nctx.fillRect(0,0,1,1);\n```", "const a = 1;", "​"),
    ("ts_fallback", "```ts\nconst x: number = 1;\nctx.fillRect(0,0,x,x);\n```", "fillRect", None),
    ("script_tags_inside_js_fence", "```js\n<script>\n%s\n</script>\n```" % JS, "fillRect", "<script>"),
    ("crlf", "```js\r\n%s\r\n```" % JS.replace("\n", "\r\n"), "fillRect", "\r"),
    ("export_stripped", "```js\nexport default function draw() { ctx.fillRect(0,0,1,1); }\ndraw();\n```",
     "function draw", "export"),
    ("html_template_script_skipped",
     "```html\n<script type=\"text/template\">nope</script><script>%s</script>\n```" % JS, "fillRect", "nope"),
    ("fence_with_info_string", "```js title=draw.js\n%s\n```" % JS, "fillRect", "title"),
    ("closing_script_in_string_kept", "```js\nconst s = '</script>';\nctx.fillRect(0,0,1,1);\n```", "'</script>'", None),
]

BAD_CASES = [
    ("empty", ""),
    ("whitespace", "   \n\t "),
    ("prose_only", "I cannot help with that request.\nPlease ask something else."),
    ("empty_fence", "```js\n\n```"),
    ("script_src_html", "```html\n<script src=\"https://cdn.example/lib.js\"></script><script>%s</script>\n```" % JS),
    ("script_src_in_js", "```js\ndocument.write('<script src=\"x.js\"></script>');\n```"),
    ("static_import", "```js\nimport * as THREE from 'three';\n%s\n```" % JS),
    ("import_named", "```js\nimport {a} from './a.js';\n```"),
    ("side_effect_import", "```js\nimport 'x';\n```"),
    ("dynamic_import", "```js\nimport('https://x/y.js').then(m => m.draw());\n```"),
    ("require", "```js\nconst fs = require('fs');\n```"),
    ("python_only", "```python\nprint('hi')\n```"),
    ("not_a_string", None),
]


@pytest.mark.parametrize("name,text,want,not_want", OK_CASES, ids=[c[0] for c in OK_CASES])
def test_extract_ok(name, text, want, not_want):
    code = extract_code(text)
    assert want in code
    if not_want:
        assert not_want not in code
    assert code.endswith("\n") and code.strip()


@pytest.mark.parametrize("name,text", BAD_CASES, ids=[c[0] for c in BAD_CASES])
def test_extract_rejects(name, text):
    with pytest.raises(CodeExtractionError):
        extract_code(text)


def test_size_limit():
    big = "```js\n" + "ctx.fillRect(0,0,1,1);\n" * 1000 + "```"
    assert extract_code(big, max_bytes=100_000)
    with pytest.raises(CodeExtractionError) as ei:
        extract_code(big, max_bytes=1000)
    assert ei.value.details["reason"] == "too_large"


def test_require_as_identifier_suffix_allowed():
    assert "myrequire(" in extract_code("```js\nfunction myrequire(x){return x}\nmyrequire(1);\n```")


def test_corpus_size():
    assert len(OK_CASES) + len(BAD_CASES) >= 15
