import re
import threading
import time

import pytest

from forge.contracts.errors import ModelError, ValidationError
from forge.contracts.protocols import ModelProvider
from forge.contracts.types import GenerationRequest
from forge.models import ScriptedProvider

FENCE = re.compile(r"```(?:javascript|js)\s*\n(.*?)```", re.S)


def _extract(text: str) -> str:
    """Minimal stand-in for forge.pipeline.extract_code (owned by A4)."""
    blocks = FENCE.findall(text)
    assert len(blocks) == 1, text
    code = blocks[0].strip()
    assert code and len(code.encode()) < 256 * 1024
    assert "<script" not in code.lower()
    return code


def _gen(p, prompt, **kw):
    return p.generate(GenerationRequest(model="scripted-demo", prompt=prompt, **kw))


def test_protocol():
    assert isinstance(ScriptedProvider(), ModelProvider)


def test_demo_is_deterministic_and_labelled():
    a = _gen(ScriptedProvider(), "draw a red square")
    b = _gen(ScriptedProvider(), "draw a red square")
    assert a.text == b.text
    assert a.provider == "scripted" and a.meta["simulated"] is True
    assert "approximate" in a.meta["token_counts"]
    assert a.completion_tokens == -(-len(a.text) // 4)


@pytest.mark.parametrize("prompt,needles", [
    ("draw a red square", ["#ff0000", "fillRect"]),
    ("a blue circle in the middle", ["#0000ff", "ctx.arc"]),
    ("horizontal gradient from yellow to purple", ["createLinearGradient", "#ffd700", "#800080"]),
    ("black and white checkerboard", ["const N = 8", "#000000", "#ffffff"]),
    ("write the text 'hi there' in green", ["fillText('hi there'", "#00a000"]),
    ("green triangle", ["lineTo", "#00a000"]),
    ("something abstract", ["forge-canvas"]),
])
def test_demo_recognises_words(prompt, needles):
    code = _extract(_gen(ScriptedProvider(), prompt).text)
    assert "document.getElementById('forge-canvas')" in code
    assert "NOT produced by a model" in code
    for n in needles:
        assert n in code


def test_demo_text_escaped():
    code = _extract(_gen(ScriptedProvider(), "text \"</script><b>\"").text)
    assert "</script>" not in code


def test_unrecognised_prompts_differ_deterministically():
    texts = {_gen(ScriptedProvider(), "prompt number %d" % i).text for i in range(12)}
    assert len(texts) > 1


def test_list_cycles():
    p = ScriptedProvider(["a", "b"])
    assert [_gen(p, "x").text for _ in range(5)] == ["a", "b", "a", "b", "a"]


def test_callable_and_on_token():
    p = ScriptedProvider(lambda r: "echo:" + r.prompt)
    toks = []
    res = p.generate(GenerationRequest(model="m", prompt="hello world"), on_token=toks.append)
    assert res.text == "echo:hello world" and "".join(toks) == res.text
    assert p.calls[0].prompt == "hello world"


def test_callable_wrong_type():
    with pytest.raises(ModelError):
        _gen(ScriptedProvider(lambda r: 5), "x")


def test_bad_constructor_args():
    with pytest.raises(ValidationError):
        ScriptedProvider([])
    with pytest.raises(ValidationError):
        ScriptedProvider(latency_s=-1)


def test_max_tokens_and_stop():
    p = ScriptedProvider(["0123456789" * 10])
    r = _gen(p, "x", max_tokens=2)
    assert r.text == "01234567" and r.finish_reason == "length"
    r = _gen(ScriptedProvider(["abcSTOPdef"]), "x", stop=["STOP"])
    assert r.text == "abc" and r.finish_reason == "stop"


def test_latency():
    t0 = time.perf_counter()
    _gen(ScriptedProvider(["x"], latency_s=0.05), "x")
    assert time.perf_counter() - t0 >= 0.05


def test_load_unload_and_describe():
    p = ScriptedProvider()
    p.load("m")
    assert p.loaded_models() == ["m"] and p.describe("m").loaded
    p.unload("m")
    assert p.loaded_models() == [] and p.health()["ok"]
    assert p.list_models()[0].details["simulated"] is True


def test_thread_safe_cycle():
    p = ScriptedProvider(["a", "b", "c"])
    out = []
    lock = threading.Lock()

    def run():
        for _ in range(30):
            t = _gen(p, "x").text
            with lock:
                out.append(t)

    ts = [threading.Thread(target=run) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    assert sorted(out).count("a") == 40 and len(out) == 120


@pytest.mark.parametrize("prompt", [
    "red circle, blue square, green triangle, yellow line, stripes, gradient, checkerboard, "
    "rectangle and the text 'it''s \\\\ ok'",
    "nothing recognisable at all",
])
def test_demo_js_syntax_with_node(prompt, tmp_path):
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed; JS syntax not checked")
    code = _extract(_gen(ScriptedProvider(), prompt).text)
    f = tmp_path / "demo.js"
    f.write_text(code, encoding="utf-8")
    r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
