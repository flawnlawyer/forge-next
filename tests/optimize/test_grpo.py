import json
import math

import pytest

from forge.contracts.errors import ValidationError
from forge.contracts.types import GenerativeTask, PipelineRun, StageRecord, StageStatus
from forge.optimize import BestOfN, export_grpo_dataset, group_advantages, grpo_rows
from optimize_fakes import FakeGenerator, make_candidate


def test_advantages_math():
    adv = group_advantages([0.0, 0.5, 1.0], eps=0.0)
    std = math.sqrt(((0.5) ** 2 * 2) / 3)
    assert adv == pytest.approx([-0.5 / std, 0.0, 0.5 / std])
    assert sum(adv) == pytest.approx(0.0, abs=1e-12)
    pop = [(r - 0.5) / (std + 1e-6) for r in (0.0, 0.5, 1.0)]
    assert group_advantages([0.0, 0.5, 1.0]) == pytest.approx(pop)


def test_advantages_sample_std():
    adv = group_advantages([1.0, 0.0], eps=0.0, ddof=1)
    assert adv == pytest.approx([1 / math.sqrt(2), -1 / math.sqrt(2)])


def test_advantages_zero_variance_and_degenerate():
    assert group_advantages([0.7, 0.7, 0.7]) == [0.0, 0.0, 0.0]
    assert group_advantages([0.0] * 4, eps=0.0) == [0.0] * 4
    assert group_advantages([]) == []
    assert group_advantages([0.3]) == [0.0]
    assert group_advantages([0.3], ddof=1) == [0.0]


def test_advantages_validation():
    with pytest.raises(ValidationError):
        group_advantages([0.1, float("nan")])
    with pytest.raises(ValidationError):
        group_advantages([0.1, 0.2], eps=-1)
    with pytest.raises(ValidationError):
        group_advantages([0.1, 0.2], ddof=2)


def _run(run_id="r1", rewards=(0.2, 0.8, 0.5)):
    task = GenerativeTask(id="t-" + run_id, prompt="draw")
    return BestOfN(threshold=2.0).optimize(task, FakeGenerator(list(rewards)), budget=len(rewards),
                                           run_id=run_id)


def test_export_rows_and_jsonl_validity(tmp_path):
    runs = [_run("r1"), _run("r2", (0.4, 0.4))]
    path = tmp_path / "out" / "grpo.jsonl"
    n = export_grpo_dataset(runs, str(path))
    assert n == 2
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    rows = [json.loads(line) for line in lines]
    r0 = rows[0]
    assert set(r0) == {"prompt", "completions", "rewards", "advantages", "task_id", "model", "meta"}
    assert r0["prompt"] == "P|None|None" and r0["task_id"] == "t-r1" and r0["model"] == "fake-model"
    assert r0["rewards"] == [0.2, 0.8, 0.5]
    assert r0["advantages"] == pytest.approx(group_advantages([0.2, 0.8, 0.5]))
    assert len(r0["completions"]) == 3 and all(isinstance(c, str) and c for c in r0["completions"])
    assert r0["meta"]["format"] == "forge-grpo/1" and r0["meta"]["run_id"] == "r1"
    assert r0["meta"]["seeds"] == [0, 1, 2] and r0["meta"]["group_size"] == 3
    assert rows[1]["advantages"] == [0.0, 0.0]
    assert not (tmp_path / "out" / "grpo.jsonl.tmp").exists()


def test_export_groups_by_prompt_and_skips_failures(tmp_path):
    task = GenerativeTask(id="t", prompt="task prompt")
    cands = [make_candidate("t", 0.1, cid="a", prompt="A"),
             make_candidate("t", 0.9, cid="b", prompt="A"),
             make_candidate("t", 0.5, cid="c", prompt="B"),         # singleton -> dropped
             make_candidate("t", 0.0, cid="d", prompt="A", raw_output=""),
             make_candidate("t", 0.0, cid="e", prompt="A",
                            stages=[StageRecord(name="generate", status=StageStatus.FAILED)]),
             make_candidate("t", 0.4, cid="f", prompt="", model="m2"),
             make_candidate("t", 0.6, cid="g", prompt="", model="m2")]
    cands[3].code = ""  # no completion at all
    run = PipelineRun(id="r", task=task, candidates=cands, strategy="best_of_n")
    rows = grpo_rows([run])
    assert [r["meta"]["candidate_ids"] for r in rows] == [["a", "b"], ["f", "g"]]
    assert rows[1]["prompt"] == "task prompt" and rows[1]["model"] == "m2"
    assert len(grpo_rows([run], min_group_size=1)) == 3
    with pytest.raises(ValidationError):
        grpo_rows([run], min_group_size=0)


def test_export_empty(tmp_path):
    p = tmp_path / "e.jsonl"
    assert export_grpo_dataset([], str(p)) == 0
    assert p.read_text(encoding="utf-8") == ""


def test_export_unicode_completions(tmp_path):
    task = GenerativeTask(id="t", prompt="p")
    run = PipelineRun(id="r", task=task, candidates=[
        make_candidate("t", 0.1, cid="a", raw_output="// ünïcödé ✓\nline2"),
        make_candidate("t", 0.2, cid="b", raw_output="b")])
    p = tmp_path / "u.jsonl"
    export_grpo_dataset([run], str(p))
    row = json.loads(p.read_text(encoding="utf-8"))
    assert row["completions"][0] == "// ünïcödé ✓\nline2"
