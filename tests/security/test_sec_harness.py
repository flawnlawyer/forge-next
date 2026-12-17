"""Static checks on the sandbox harness page and on untrusted model-output handling (no browser)."""
from __future__ import annotations

import pytest

from forge.contracts import errors as E
from forge.contracts.types import SandboxRequest

BREAKOUT = ("const p = \"</script><script>window.__pwned=1</script>\";\n"
            "/* <!--<script>window.__pwned2=1</script>--> */\n"
            "// </SCRIPT ><img src=x onerror=window.__pwned3=1>\n")


def _harness():
    sb = pytest.importorskip("forge.sandbox")
    if not hasattr(sb, "build_harness"):
        pytest.skip("forge.sandbox.build_harness not available yet")
    return sb.build_harness


def test_harness_contract_elements():
    html = _harness()(SandboxRequest(code="1;", width=320, height=200))
    low = html.lower()
    assert 'id="forge-canvas"' in low or "id='forge-canvas'" in low or "id=forge-canvas" in low
    assert "320" in html and "200" in html
    assert "__forge" in html


@pytest.mark.parametrize("injected", ["window.__pwned=1</script>", "window.__pwned2=1</script>",
                                      "<img src=x onerror=window.__pwned3=1>"])
def test_code_cannot_break_out_of_script_element(injected):
    html = _harness()(SandboxRequest(code=BREAKOUT))
    assert injected not in html, "untrusted code embedded verbatim into HTML: script breakout possible"


def test_harness_does_not_reference_remote_resources():
    import re
    html = _harness()(SandboxRequest(code="1;"))
    assert not re.search(r"""(?:src|href)\s*=\s*["']?(?:https?:)?//""", html, re.I), "harness loads remote resources"


def _extract():
    pl = pytest.importorskip("forge.pipeline")
    if not hasattr(pl, "extract_code"):
        pytest.skip("forge.pipeline.extract_code not available yet")
    return pl.extract_code


def test_extract_code_rejects_oversize():
    with pytest.raises(E.CodeExtractionError):
        _extract()("```js\n" + "x=1;\n" * 100000 + "```", max_bytes=1024)


@pytest.mark.parametrize("text", [
    "```html\n<script src=\"http://evil.example/x.js\"></script>\n```",
    "```js\ndocument.write('<script src=//evil.example/x.js></script>')\n```",
])
def test_extract_code_rejects_external_script_tags(text):
    with pytest.raises(E.CodeExtractionError):
        _extract()(text)


def test_extract_code_rejects_empty():
    with pytest.raises(E.CodeExtractionError):
        _extract()("I cannot help with that.")


def test_extract_code_returns_plain_text_only():
    code = _extract()("Here you go:\n```javascript\nconst a = 1;\n```\nthanks")
    assert isinstance(code, str) and "const a = 1;" in code and "```" not in code


def test_model_output_is_never_evaluated_by_python(tmp_path, monkeypatch):
    """Run a task whose model output is Python-looking hostile text; Python must never eval/exec/
    shell it. Calls are recorded (not blocked) because stdlib may legitimately exec internally."""
    import builtins
    import os
    import subprocess
    api = pytest.importorskip("forge.api")
    models = pytest.importorskip("forge.models")
    from forge.contracts.config import ForgeConfig
    marker = "FORGE_QA_PY_PAYLOAD_93b1"
    payload = ("```js\n// %s\n__import__('os').system('echo %s')\n```\n"
               "```python\nimport os; os.system('echo %s')\n```" % (marker, marker, marker))
    seen = []
    real_eval, real_exec, real_system, real_popen = builtins.eval, builtins.exec, os.system, subprocess.Popen

    def rec(name, real):
        def f(*a, **k):
            if any(marker in str(x) for x in a):
                seen.append(name)
            return real(*a, **k)
        return f

    class RecPopen(subprocess.Popen):
        def __init__(self, args, *a, **k):
            if marker in str(args):
                seen.append("Popen")
            super().__init__(args, *a, **k)

    monkeypatch.setattr(builtins, "eval", rec("eval", real_eval))
    monkeypatch.setattr(builtins, "exec", rec("exec", real_exec))
    monkeypatch.setattr(os, "system", rec("os.system", real_system))
    monkeypatch.setattr(subprocess, "Popen", RecPopen)
    cfg = ForgeConfig()
    cfg.storage.home = str(tmp_path / "home")
    cfg.models.provider, cfg.sandbox.backend = "scripted", "fake"
    f = api.Forge(cfg, provider=models.ScriptedProvider(responses=[payload]))
    try:
        f.run_task("draw a red square")
    finally:
        f.close()
    assert seen == [], "model output reached a Python code-execution sink: %s" % seen
