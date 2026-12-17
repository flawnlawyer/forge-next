"""CPU-first inference measurement helper (raw rows + environment; no summary claims).

``measure_inference`` runs each prompt ``repetitions`` times, sequentially, one request at a
time, and returns every raw row. The first row usually includes the model load (``load_s``);
it is flagged ``cold``. Rows from a ScriptedProvider are flagged ``simulated``.
"""
from __future__ import annotations

import datetime as _dt
import os
import platform
import statistics
import sys
import time
from typing import Any, Dict, List, Optional, Sequence

from forge.contracts.errors import ForgeError
from forge.contracts.types import GenerationRequest

_METRICS = ("load_s", "prompt_tokens_per_s", "eval_tokens_per_s", "total_s", "wall_s",
            "time_to_first_token_s")


def _environment(provider: Any, model: str) -> Dict[str, Any]:
    env: Dict[str, Any] = {
        "timestamp_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "os": platform.system(), "os_release": platform.release(),
        "os_version": platform.version(), "machine": platform.machine(),
        "processor": platform.processor(), "cpu_logical": os.cpu_count(),
        "python": sys.version.split()[0], "provider": getattr(provider, "name", ""),
    }
    try:
        env["provider_health"] = provider.health()
    except Exception as exc:  # health must not abort a benchmark
        env["provider_health"] = {"ok": False, "error": repr(exc)}
    try:
        env["model"] = provider.describe(model).to_dict()
    except ForgeError as exc:
        env["model"] = {"name": model, "error": exc.to_dict()}
    return env


def _summary(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"n_rows": len(rows), "n_errors": sum(1 for r in rows if r["error"])}
    warm = [r for r in rows if not r["error"] and not r["cold"]]
    for key in _METRICS:
        vals = [r[key] for r in warm if isinstance(r.get(key), (int, float))]
        if vals:
            out[key] = {"n": len(vals), "median": statistics.median(vals), "min": min(vals),
                        "max": max(vals)}
    out["note"] = "summary over warm (non-cold), non-error rows only; raw rows are authoritative"
    return out


def measure_inference(provider: Any, model: str, prompts: Sequence[str], *,
                      repetitions: int = 3, max_tokens: int = 64,
                      num_threads: Optional[int] = None, temperature: float = 0.0,
                      seed: int = 0, timeout_s: float = 300.0) -> Dict[str, Any]:
    if repetitions < 1 or not prompts:
        raise ValueError("need repetitions >= 1 and at least one prompt")
    env = _environment(provider, model)
    rows: List[Dict[str, Any]] = []
    for rep in range(repetitions):
        for i, prompt in enumerate(prompts):
            req = GenerationRequest(model=model, prompt=prompt, temperature=temperature,
                                    seed=seed, max_tokens=max_tokens, num_threads=num_threads,
                                    timeout_s=timeout_s)
            row: Dict[str, Any] = {"repetition": rep, "prompt_index": i,
                                   "prompt_chars": len(prompt), "max_tokens": max_tokens,
                                   "num_threads": num_threads, "cold": not rows, "error": None}
            t0 = time.perf_counter()
            try:
                res = provider.generate(req)
            except ForgeError as exc:
                row.update(wall_s=time.perf_counter() - t0, error=exc.to_dict())
                rows.append(row)
                continue
            wall = time.perf_counter() - t0
            ptps = res.meta.get("prompt_tokens_per_s")
            if ptps is None and res.prompt_tokens and res.prompt_eval_s:
                ptps = res.prompt_tokens / res.prompt_eval_s
            row.update(load_s=res.load_s, prompt_tokens=res.prompt_tokens,
                       prompt_eval_s=res.prompt_eval_s, prompt_tokens_per_s=ptps,
                       completion_tokens=res.completion_tokens, eval_s=res.eval_s,
                       eval_tokens_per_s=res.tokens_per_s, total_s=res.total_s, wall_s=wall,
                       time_to_first_token_s=res.meta.get("time_to_first_token_s"),
                       finish_reason=res.finish_reason,
                       simulated=bool(res.meta.get("simulated", False)))
            rows.append(row)
    return {
        "kind": "forge.models.measure_inference",
        "procedure": ("sequential single requests; temperature=%s seed=%s max_tokens=%d "
                      "num_threads=%s; %d prompt(s) x %d repetition(s); first row is cold "
                      "(includes load)" % (temperature, seed, max_tokens, num_threads,
                                           len(prompts), repetitions)),
        "model": model, "repetitions": repetitions, "prompts": list(prompts),
        "simulated": any(r.get("simulated") for r in rows),
        "environment": env, "rows": rows, "summary": _summary(rows),
    }
