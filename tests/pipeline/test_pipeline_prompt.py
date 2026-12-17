import pytest

from forge.contracts.errors import ValidationError
from forge.contracts.types import GenerativeTask
from forge.pipeline import PROMPT_VARIANTS, build_prompt

TASK = GenerativeTask(id="t1", prompt="Draw a red circle in the middle.", width=320, height=200)


def test_variants_exist():
    assert {"default", "concise", "stepwise"} <= set(PROMPT_VARIANTS)
    assert len(set(PROMPT_VARIANTS.values())) == len(PROMPT_VARIANTS)


def test_default_prompt_content():
    system, prompt = build_prompt(TASK)
    assert "forge-canvas" in system and "320" in system and "200" in system
    assert "```javascript" in system
    assert "network" in system and "import" in system
    assert "Draw a red circle" in prompt and "320 x 200" in prompt
    assert "Feedback" not in prompt


@pytest.mark.parametrize("variant", sorted(PROMPT_VARIANTS))
def test_variants_differ(variant):
    system, prompt = build_prompt(TASK, variant=variant)
    if variant != "default":
        assert (system, prompt) != build_prompt(TASK)


def test_feedback_section_and_truncation():
    _, prompt = build_prompt(TASK, feedback="ReferenceError: ctx is not defined")
    assert "Feedback on your previous attempt" in prompt and "ctx is not defined" in prompt
    _, long_prompt = build_prompt(TASK, feedback="x" * 10000)
    assert "[truncated]" in long_prompt and len(long_prompt) < 6000
    _, blank = build_prompt(TASK, feedback="   ")
    assert "Feedback" not in blank


def test_errors():
    with pytest.raises(ValidationError):
        build_prompt(TASK, variant="nope")
    with pytest.raises(ValidationError):
        build_prompt(GenerativeTask(id="x", prompt="  "))
