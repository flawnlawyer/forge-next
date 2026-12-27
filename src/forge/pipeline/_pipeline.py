"""GenerationPipeline: prompt → generate → extract → sandbox → evaluate → reward for ONE candidate."""
from __future__ import annotations

import hashlib
import math
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from forge.contracts.config import ForgeConfig
from forge.contracts.errors import (AdmissionDenied, ForgeError, JobCancelled, PipelineError, SandboxError,
                                    ValidationError)
from forge.contracts.types import (Candidate, EvalResult, Event, GenerationRequest, GenerativeTask,
                                   ResourceRequest, SandboxRequest, StageRecord, StageStatus, new_id, now)
from forge.pipeline._extract import extract_code
from forge.pipeline._prompt import DEFAULT_VARIANT, PROMPT_VARIANTS, build_prompt
from forge.sandbox import is_page_check

STAGES = ("prompt", "generate", "extract", "sandbox", "evaluate", "reward")

# Sandbox outcomes after which the code did not meaningfully run: stop and score 0.
_SANDBOX_FATAL = {"sandbox_timeout", "sandbox_error", "sandbox_unavailable", "validation_error",
                  "resource_exhausted"}

_MODEL_MEMORY_BYTES = 512 * 1024 * 1024
_BROWSER_MEMORY_BYTES = 512 * 1024 * 1024


class _StageFailed(Exception):
    def __init__(self, error: Dict[str, Any]) -> None:
        super().__init__(error.get("message", ""))
        self.error = error


def _error_dict(exc: BaseException) -> Dict[str, Any]:
    if isinstance(exc, ForgeError):
        return exc.to_dict()
    return PipelineError("%s: %s" % (type(exc).__name__, str(exc)[:500])).to_dict()


class GenerationPipeline:
    """Implements :class:`forge.contracts.protocols.Generator`.

    Never raises for a candidate failure: a failing stage yields a candidate with a FAILED
    StageRecord, the later stages SKIPPED and ``EvalResult(score=0, passed=False,
    details={"failed_stage": ...})``. Exceptions that do propagate: :class:`JobCancelled`
    (cancel callable returned True between stages) and :class:`ValidationError` for an unknown
    ``prompt_variant`` (a caller error, raised before any work).
    """

    def __init__(self, *, provider: Any, sandbox: Any, evaluator: Any, reward: Any, config: ForgeConfig,
                 model: Optional[str] = None, admission: Any = None, sink: Any = None,
                 cancel: Optional[Callable[[], bool]] = None, artifacts: Any = None) -> None:
        self.provider = provider
        self.sandbox = sandbox
        self.evaluator = evaluator
        self.reward = reward
        self.config = config
        self.model = model or config.models.default_model
        self.admission = admission
        self.sink = sink
        self.cancel = cancel
        self.artifacts = artifacts
        self._threads: Dict[Tuple[str, str], Optional[int]] = {}
        self._threads_lock = threading.Lock()

    # ------------------------------------------------------------ helpers
    def _emit(self, kind: str, stage: str, data: Dict[str, Any], level: str = "info") -> None:
        if self.sink is None:
            return
        try:
            self.sink.emit(Event(kind=kind, stage=stage, data=data, level=level))
        except Exception:
            pass  # observability must never break generation

    def _check_cancel(self) -> None:
        if self.cancel is not None and self.cancel():
            raise JobCancelled("generation cancelled")

    def _num_threads(self) -> Optional[int]:
        """Decided once per (provider, model): changing num_thread makes Ollama reload the runner."""
        key = (str(getattr(self.provider, "name", "")), self.model)
        with self._threads_lock:
            if key not in self._threads:
                value = self.config.models.num_threads
                if value is None and self.admission is not None:
                    try:
                        value = int(self.admission.recommended_threads())
                    except Exception:
                        value = None
                self._threads[key] = value if (value is None or value > 0) else None
            return self._threads[key]

    def _admit(self, request: ResourceRequest) -> Optional[str]:
        """Admit or WAIT. A retryable denial (retry_after_s set) is waited out, cancel-aware,
        for up to ``admission_wait_s`` (config.extra["admission_wait_s"], default 120 s) before
        the stage fails. Regression: the first best-of-4 benchmark scored transient memory
        pressure from desktop apps as reward 0 instead of waiting for memory to free up.
        """
        if self.admission is None:
            return None
        try:
            max_wait = float((self.config.extra or {}).get("admission_wait_s", 120.0))
        except (TypeError, ValueError):
            max_wait = 120.0
        deadline = time.monotonic() + max(0.0, max_wait)
        waited = 0.0
        while True:
            decision = self.admission.admit(request)
            if decision.admitted:
                if waited:
                    self._emit("admission.granted", request.tag or "admission",
                               {"tag": request.tag, "waited_s": round(waited, 3)})
                self._last_decision = decision
                return decision.ticket or ""
            remaining = deadline - time.monotonic()
            if decision.retry_after_s is None or remaining <= 0:
                raise AdmissionDenied("admission denied for %s: %s" % (request.tag, decision.reason),
                                      retry_after_s=decision.retry_after_s,
                                      details={"tag": request.tag, "reason": decision.reason,
                                               "retry_after_s": decision.retry_after_s,
                                               "waited_s": round(waited, 3)})
            pause = max(0.05, min(float(decision.retry_after_s), remaining))
            self._emit("admission.wait", request.tag or "admission",
                       {"tag": request.tag, "reason": decision.reason, "pause_s": pause}, level="warning")
            end = time.monotonic() + pause
            while time.monotonic() < end:
                self._check_cancel()
                time.sleep(min(0.1, max(0.0, end - time.monotonic())))
            waited += pause

    def _release(self, ticket: Optional[str]) -> None:
        if ticket is not None and self.admission is not None:
            try:
                self.admission.release(ticket)
            except Exception:
                pass

    def _resolve_images(self, images) -> list:
        out = []
        for ref in images or []:
            if self.artifacts is not None and isinstance(ref, str) and len(ref) == 64:
                try:
                    out.append(self.artifacts.path(ref))
                    continue
                except ForgeError:
                    pass
            out.append(ref)
        return out

    # ------------------------------------------------------------ stages
    def _stage_prompt(self, cand: Candidate, task: GenerativeTask, feedback, variant) -> Dict[str, Any]:
        system, prompt = build_prompt(task, feedback=feedback, variant=variant)
        cand.prompt = prompt
        self._system = system
        return {"variant": variant, "template": PROMPT_VARIANTS[variant], "prompt_chars": len(prompt),
                "system_chars": len(system), "has_feedback": bool(feedback)}

    def _stage_generate(self, cand: Candidate, task: GenerativeTask, temperature) -> Dict[str, Any]:
        mcfg = self.config.models
        threads = self._num_threads()
        out: Dict[str, Any] = {"num_threads": threads}
        self._last_decision = None
        ticket = self._admit(ResourceRequest(memory_bytes=_MODEL_MEMORY_BYTES, cpu_cores=float(threads or 1),
                                             expected_wall_s=mcfg.request_timeout_s, tag="model"))
        try:
            dec = self._last_decision
            if dec is not None and (dec.degraded or dec.adjustments):
                out["admission"] = {"degraded": dec.degraded, "adjustments": dict(dec.adjustments)}
            req = GenerationRequest(
                model=self.model, prompt=cand.prompt, system=self._system,
                temperature=mcfg.temperature if temperature is None else float(temperature),
                seed=cand.seed, max_tokens=mcfg.max_tokens, num_threads=threads,
                timeout_s=mcfg.request_timeout_s, keep_alive_s=mcfg.keep_alive_s,
                images=self._resolve_images([]))
            self._check_cancel()
            res = self.provider.generate(req)
        finally:
            self._release(ticket)
        cand.generation = res
        cand.raw_output = res.text if isinstance(res.text, str) else str(res.text)
        if res.model:
            cand.model = res.model
        out.update({"model": res.model, "provider": res.provider, "chars": len(cand.raw_output),
                    "completion_tokens": res.completion_tokens, "total_s": res.total_s,
                    "tokens_per_s": res.tokens_per_s, "finish_reason": res.finish_reason})
        return out

    def _stage_extract(self, cand: Candidate) -> Dict[str, Any]:
        cand.code = extract_code(cand.raw_output, max_bytes=self.config.sandbox.max_code_bytes)
        data = cand.code.encode("utf-8", "surrogatepass")
        return {"code_bytes": len(data), "code_sha256": hashlib.sha256(data).hexdigest()}

    def _stage_sandbox(self, cand: Candidate, task: GenerativeTask, record: StageRecord) -> Dict[str, Any]:
        ticket = self._admit(ResourceRequest(memory_bytes=_BROWSER_MEMORY_BYTES, cpu_cores=1.0,
                                             expected_wall_s=float(task.timeout_s), tag="browser"))
        try:
            req = SandboxRequest(code=cand.code, width=task.width, height=task.height, timeout_s=task.timeout_s,
                                 checks=list(task.checks), seed=cand.seed if cand.seed is not None else 0)
            res = self.sandbox.execute(req)
        finally:
            self._release(ticket)
        cand.sandbox = res
        if res.screenshot is not None:
            record.artifacts.append(res.screenshot.id)
        out = {"ok": res.ok, "timed_out": res.timed_out, "duration_s": res.duration_s,
               "checks_passed": sum(1 for c in res.checks if c.passed and not is_page_check(c.expression)),
               "checks_total": len(res.checks),
               "checks_not_authoritative": sum(1 for c in res.checks if is_page_check(c.expression)),
               "page_errors": len(res.page_errors), "blocked_requests": len(res.blocked_requests),
               "screenshot": res.screenshot.id if res.screenshot else None,
               "error_code": (res.error or {}).get("code")}
        code = (res.error or {}).get("code")
        if res.timed_out or code in _SANDBOX_FATAL:
            raise _StageFailed(res.error or SandboxError("sandbox failed").to_dict())
        return out

    def _stage_evaluate(self, cand: Candidate, task: GenerativeTask) -> Dict[str, Any]:
        ev = self.evaluator.evaluate(task, cand)
        if not isinstance(ev, EvalResult):
            raise PipelineError("evaluator returned %s, expected EvalResult" % type(ev).__name__)
        cand.evaluation = ev
        return {"evaluator": ev.evaluator, "passed": ev.passed, "score": ev.score, "components": dict(ev.components)}

    def _stage_reward(self, cand: Candidate, task: GenerativeTask) -> Dict[str, Any]:
        r = float(self.reward(task, dict(cand.evaluation.components)))
        if math.isnan(r):
            r = 0.0
        r = min(1.0, max(0.0, r))
        cand.evaluation.score = r
        return {"reward": r, "reward_fn": getattr(self.reward, "name", type(self.reward).__name__)}

    # ------------------------------------------------------------ main
    def generate_candidate(self, task: GenerativeTask, *, seed: Optional[int] = None,
                           temperature: Optional[float] = None, feedback: Optional[str] = None,
                           prompt_variant: Optional[str] = None, parent_id: Optional[str] = None) -> Candidate:
        variant = prompt_variant or DEFAULT_VARIANT
        if variant not in PROMPT_VARIANTS:
            raise ValidationError("unknown prompt variant %r" % variant,
                                  details={"variants": sorted(PROMPT_VARIANTS)})
        cand = Candidate(id=new_id("cand-"), task_id=task.id, prompt="", model=self.model, seed=seed,
                         temperature=temperature, parent_id=parent_id, prompt_variant=variant)
        self._system = ""
        runners = {
            "prompt": lambda rec: self._stage_prompt(cand, task, feedback, variant),
            "generate": lambda rec: self._stage_generate(cand, task, temperature),
            "extract": lambda rec: self._stage_extract(cand),
            "sandbox": lambda rec: self._stage_sandbox(cand, task, rec),
            "evaluate": lambda rec: self._stage_evaluate(cand, task),
            "reward": lambda rec: self._stage_reward(cand, task),
        }
        for i, name in enumerate(STAGES):
            self._check_cancel()
            rec = StageRecord(name=name, started_at=now())
            base = {"candidate_id": cand.id, "task_id": task.id}
            self._emit("stage.start", name, dict(base))
            t0 = time.perf_counter()
            try:
                rec.output = runners[name](rec) or {}
            except JobCancelled:
                rec.status = StageStatus.FAILED
                rec.duration_s = time.perf_counter() - t0
                rec.error = JobCancelled("generation cancelled").to_dict()
                cand.stages.append(rec)
                self._emit("stage.end", name, dict(base, status="cancelled", duration_s=rec.duration_s))
                raise
            except Exception as exc:  # any stage failure -> 0-score candidate, never a crash
                rec.status = StageStatus.FAILED
                rec.duration_s = time.perf_counter() - t0
                rec.error = exc.error if isinstance(exc, _StageFailed) else _error_dict(exc)
                if name == "sandbox" and cand.sandbox is not None:
                    rec.output = {"ok": cand.sandbox.ok, "timed_out": cand.sandbox.timed_out,
                                  "duration_s": cand.sandbox.duration_s}
                cand.stages.append(rec)
                self._emit("stage.end", name, dict(base, status="failed", duration_s=rec.duration_s,
                                                   error_code=rec.error.get("code")), level="warning")
                for rest in STAGES[i + 1:]:
                    cand.stages.append(StageRecord(name=rest, status=StageStatus.SKIPPED))
                cand.evaluation = EvalResult(score=0.0, passed=False, components={},
                                             details={"failed_stage": name, "error": rec.error},
                                             evaluator="pipeline")
                return cand
            rec.duration_s = time.perf_counter() - t0
            cand.stages.append(rec)
            self._emit("stage.end", name, dict(base, status="ok", duration_s=rec.duration_s))
        return cand
