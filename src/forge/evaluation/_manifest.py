"""The experiment manifest: which experiment a benchmark ran, written down before it runs.

``requested`` is what the caller asked for. ``effective`` is what the run uses after defaults, limits and
precedence are applied. A value that cannot be determined is ``{"unknown": "<reason>"}`` and is listed again
under ``unknown``; it is never replaced by a guess.

Components describe themselves through an optional ``effective_config()`` method. It is trusted to be complete
only for the class that defines it: a subclass may have added settings the inherited method does not know.

The manifest identifies a configuration. It does not promise that running it again gives the same model output.
"""
from __future__ import annotations

import functools
import hashlib
import inspect
import json
import math
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from forge.contracts.errors import ForgeError
from forge.contracts.types import GenerativeTask, ModelInfo
from forge.models._delivery import Delivery, observe_deliveries

from ._isolation import _scan

MANIFEST_SCHEMA = "forge.experiment.manifest/1"
_GIT_TIMEOUT_S = 10


def unknown(reason: str) -> Dict[str, str]:
    return {"unknown": reason}


def is_unknown(value: Any) -> bool:
    return isinstance(value, Mapping) and set(value) == {"unknown"}


def plain(value: Any) -> Any:
    """``value`` as JSON data; what JSON cannot hold becomes unknown instead of a lossy string."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, Mapping):
        return {str(k): plain(value[k]) for k in sorted(value, key=str)}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if callable(getattr(value, "to_dict", None)) and not isinstance(value, type):
        return plain(value.to_dict())
    return unknown("a %s has no JSON form" % type(value).__name__)


def canonical(value: Any) -> str:
    """The same text for the same content, whatever the order of dictionary keys."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("ascii")).hexdigest()


def _class(obj: Any) -> str:
    return "%s.%s" % (type(obj).__module__, type(obj).__qualname__)


def _redact(value: Any) -> Any:
    from forge.config import redact
    return redact(value)


def describe(obj: Any, *args: Any) -> Dict[str, Any]:
    """Effective settings of one component, with its class. Never raises and never dumps attributes."""
    if obj is None:
        return unknown("the generator does not expose this component")
    method = getattr(obj, "effective_config", None)
    owner = getattr(method, "__self__", obj)              # looks through wrappers that delegate attributes
    out: Dict[str, Any] = {"class": _class(owner)}
    if not callable(method):
        name = getattr(obj, "name", None)
        out["name"] = name if isinstance(name, str) else type(obj).__name__
        out["settings"] = unknown("the class has no effective_config()")
        return out
    try:
        out.update(_redact(plain(method(*args))))
    except Exception as exc:
        out["settings"] = unknown("effective_config() failed with %s" % type(exc).__name__)
    if "effective_config" not in vars(type(owner)):
        out["additional_settings"] = unknown("effective_config() is inherited and may not cover this subclass")
    return out


def state_digest(obj: Any, skip: Sequence[str] = ()) -> Any:
    """Hash of everything reachable from ``obj``: tells two undescribed objects apart without exposing values."""
    try:
        values = _scan(obj)[1]
    except Exception as exc:
        return unknown("state could not be read (%s)" % type(exc).__name__)
    return fingerprint({k: v for k, v in values.items() if k not in {"." + s for s in skip}})


# ------------------------------------------------------------------ software identity
def _file_sha256(path: str) -> str:
    # line endings differ between checkouts of the same commit
    return hashlib.sha256(Path(path).read_bytes().replace(b"\r\n", b"\n")).hexdigest()


@functools.lru_cache(maxsize=256)
def _module_sha256(path: str) -> str:
    return _file_sha256(path)


def implementation(obj: Any) -> Any:
    """Which code a component is: its class and the hash of the file that defines it."""
    if obj is None:
        return unknown("no such component")
    owner = getattr(getattr(obj, "effective_config", None), "__self__", obj)
    out: Dict[str, Any] = {"class": _class(owner)}
    try:
        out["file_sha256"] = _module_sha256(inspect.getfile(type(owner)))
    except (TypeError, OSError):
        out["file_sha256"] = unknown("the class has no readable source file")
    return out


def _git(root: Path, *args: str) -> Optional[str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, env=env,
                           stdin=subprocess.DEVNULL, timeout=_GIT_TIMEOUT_S, encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


@functools.lru_cache(maxsize=1)
def _source_json() -> str:
    import forge
    root = Path(forge.__file__).resolve().parent
    files = sorted(p for p in root.rglob("*") if p.is_file() and p.suffix in (".py", ".json"))
    out: Dict[str, Any] = {"package_sha256": fingerprint([[p.relative_to(root).as_posix(), _file_sha256(str(p))]
                                                          for p in files])}
    # Only trust git if it tracks this very package: an installed copy may sit inside someone else's repository.
    if _git(root, "ls-files", "--error-unmatch", "__init__.py") is None:
        why = unknown("the forge package is not in a git checkout, or git is unavailable")
        out.update(commit=why, uncommitted_changes=why)
    else:
        status = _git(root, "status", "--porcelain", "--untracked-files=all", "--", ".")
        out["commit"] = _git(root, "rev-parse", "HEAD") or unknown("git rev-parse failed")
        out["uncommitted_changes"] = unknown("git status failed") if status is None else bool(status)
    return canonical(out)


def source_identity() -> Dict[str, Any]:
    """Commit, whether the package differs from it, and a hash of its files. Read once per process, so a later
    edit on disk is not mistaken for the code that is running."""
    return json.loads(_source_json())


# ------------------------------------------------------------------ manifest
def _model(info: Optional[ModelInfo], name: Any) -> Dict[str, Any]:
    keys = ("digest", "quantization", "parameter_size", "family", "context_length")
    if info is None:
        why = unknown("the provider did not describe the model")
        return dict({k: why for k in keys}, name=name if isinstance(name, str) and name else why)
    out: Dict[str, Any] = {k: getattr(info, k) or unknown("not reported by the provider") for k in keys}
    out["name"] = info.name
    return out


def _software(versions: Mapping[str, Any]) -> Dict[str, Any]:
    return {k: unknown(v) if isinstance(v, str) and v.startswith(("unknown", "unavailable")) else v
            for k, v in versions.items()}


def _sampling(optimizer: Mapping[str, Any], own: Mapping[str, Any], provider: Mapping[str, Any],
              info: Optional[ModelInfo]) -> Dict[str, Any]:
    """What each model call is sent, and where each value comes from."""
    request = own.get("request")
    if not isinstance(request, Mapping):
        return unknown("the generator does not report its request settings")
    out = {k: v for k, v in request.items() if k not in ("temperature", "model")}
    sources: Dict[str, Any] = {k: "configuration" for k in out}
    sources.update(own.get("request_sources") or {})
    default = request.get("temperature", unknown("not reported by the generator"))
    planned = optimizer.get("temperatures")
    if isinstance(planned, list):
        out["temperatures"] = [default if t is None else t for t in planned]
        sources["temperatures"] = ["configuration" if t is None else "optimizer" for t in planned]
    else:
        out["temperatures"] = unknown("chosen by the optimizer at run time; see candidate_requests in each row")
        sources["temperatures"] = "optimizer"
    fixed = provider.get("fixed_options")                 # added by the provider itself
    for key, value in (fixed if isinstance(fixed, Mapping) else {}).items():
        out[key], sources[key] = value, "configuration"
    # Not sent: the model file decides, else the server's built-in default, which it does not report.
    reported = (info.details or {}).get("parameters") if info is not None else None
    for key in provider.get("decided_by_server") or []:
        name = {"num_thread": "num_threads"}.get(key, key)
        if out.get(name) not in (None, []):
            continue
        if isinstance(reported, Mapping) and key in reported:
            out[name], sources[name] = plain(reported[key]), "model file"
        elif key == "stop" and isinstance(reported, Mapping):
            out[name], sources[name] = [], "model file"
        else:
            out[name] = unknown("not sent, and the server does not report the default it applies")
            sources[name] = "server"
    out["sources"] = sources
    return out


def _task(task: GenerativeTask, seeds: Sequence[int], reward: Any, caps: Sequence[float],
          grace: Any) -> Dict[str, Any]:
    out = {"id": task.id, "sha256": fingerprint(plain(task)), "base_seeds": list(seeds),
           "requested_timeout_s": task.timeout_s,
           "width": task.width, "height": task.height, "checks": len(task.checks), "weight": task.weight}
    if caps:
        out["effective_timeout_s"] = min(task.timeout_s, *caps)
        if isinstance(grace, (int, float)):
            out["killed_after_s"] = out["effective_timeout_s"] + grace     # by the host, if nothing has come back
    else:
        out["effective_timeout_s"] = unknown("neither the generator nor the sandbox reports its timeout cap")
    if task.reward_weights:
        while not callable(getattr(reward, "effective_weights", None)) and getattr(reward, "inner", None) is not None:
            reward = reward.inner
        weigh = getattr(reward, "effective_weights", None)
        out["reward_weights"] = plain(weigh(task)) if callable(weigh) else \
            unknown("the task overrides reward weights, and the reward does not report the result")
    return out


def _find_unknown(value: Any, path: str = "") -> Dict[str, str]:
    if is_unknown(value):
        return {path: value["unknown"]}
    found: Dict[str, str] = {}
    if isinstance(value, Mapping):
        for k, v in value.items():
            found.update(_find_unknown(v, "%s.%s" % (path, k) if path else str(k)))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            found.update(_find_unknown(v, "%s[%d]" % (path, i)))
    return found


def build_manifest(*, generator: Any, optimizer: Any, seed_attr: Optional[str], tasks: Sequence[GenerativeTask],
                   suite: Mapping[str, Any], schedule: Mapping[str, Sequence[int]], budget: int, repetitions: int,
                   model_info: Optional[ModelInfo], model_name: Any, arguments: Any, software: Mapping[str, Any], hardware: Any,
                   seed_rules: Mapping[str, Any], scoring: Mapping[str, Any],
                   replication: Optional[str] = None) -> Dict[str, Any]:
    """Describe the run about to start. ``optimizer`` is the benchmark's own, not yet seeded or used."""
    own = describe(generator)
    parts = {k: getattr(generator, k, None) for k in ("provider", "sandbox", "evaluator", "reward")}
    provider = describe(parts["provider"])
    requested: Dict[str, Any] = {"budget": budget, "repetitions": repetitions, "replication": replication}
    if arguments is not None:
        requested["arguments"] = _redact(plain(arguments))
    if optimizer is None:
        opt: Dict[str, Any] = {"name": "none", "max_candidates": 1, "temperatures": [None]}
    else:
        opt = describe(optimizer, budget)
        opt["name"] = getattr(optimizer, "name", type(optimizer).__name__)
        settings = getattr(optimizer, "settings", None)
        requested["optimizer"] = _redact(plain(settings())) if callable(settings) else \
            unknown("the class has no settings()")
        if any(is_unknown(opt.get(k)) for k in ("settings", "additional_settings")):
            opt["state_sha256"] = state_digest(optimizer, [seed_attr] if seed_attr else [])
        opt.setdefault("max_candidates", unknown("not reported by the optimizer"))
    if callable(getattr(parts["reward"], "settings", None)):
        requested["reward"] = _redact(plain(parts["reward"].settings()))
    sandbox = describe(parts["sandbox"])
    caps = [v for v in (own.get("sandbox_timeout_s"), sandbox.get("timeout_s"))
            if isinstance(v, (int, float)) and not isinstance(v, bool)]
    effective = {
        "optimizer": opt,
        "model": _model(model_info, model_name),
        "provider": provider,
        "sampling": _sampling(opt, own, provider, model_info),
        "generator": {k: v for k, v in own.items() if k not in ("request", "request_sources")},
        "sandbox": sandbox,
        "sandbox_timeout_s": min(caps) if caps else unknown("not reported"),
        "evaluator": describe(parts["evaluator"]),
        "reward": describe(parts["reward"]),
        "scoring": dict(scoring),
        "suite": dict(suite),
        "tasks": [_task(t, schedule[t.id], parts["reward"], caps, sandbox.get("timeout_grace_s")) for t in tasks],        # in the order they run
        "execution": {"order": "all tasks in the listed order, then the next repetition",
                      "repetitions": list(range(repetitions))},
        "seeds": dict(seed_rules, optimizer_attribute=seed_attr),
    }
    opt.pop("temperatures", None)                         # recorded under sampling with defaults resolved
    components = dict(parts, generator=generator)
    if optimizer is not None:
        components["optimizer"] = optimizer
    hw = plain(hardware) or {}
    environment = {"software": _software(software), "hardware": {
                       k: hw.get(k) or unknown("not detected")
                       for k in ("cpu_model", "cpu_physical", "cpu_logical", "mem_total", "machine")},
                    "forge_source": source_identity(),
                   "components": {k: implementation(v) for k, v in components.items()}}
    body = json.loads(canonical(plain({"requested": requested, "effective": effective, "environment": environment})))
    return {"schema": MANIFEST_SCHEMA, "config_fingerprint": fingerprint(body["effective"]),
            "environment_fingerprint": fingerprint(body["environment"]), **body,
            "shared_with_other_runs": ["evaluator", "provider", "reward", "sandbox"],
            "unknown": dict(sorted(_find_unknown(body).items()))}


class RequestRecorder:
    """Generator that notes what the strategy asked for before each call, so a crash cannot erase it.

    ``calls`` runs parallel to ``requests``: what the provider reported to have sent, and the candidate that came
    back or the error raised instead. ``unplanned`` holds reports made outside any of these calls. ``note(event, **data)`` hears all of it live."""

    def __init__(self, inner: Any, note: Callable[..., None] = lambda event, **data: None) -> None:
        self._inner, self._note = inner, note
        self.requests: List[Dict[str, Any]] = []
        self.calls: List[Dict[str, Any]] = []
        self.unplanned: List[Delivery] = []

    def observe_unplanned(self) -> Any:
        return observe_deliveries(lambda d: self._delivered(self.unplanned, None, d))

    def _delivered(self, into: List[Delivery], index: Optional[int], delivery: Delivery) -> None:
        if not any(d is delivery for d in into):
            into.append(delivery)
        self._note("delivery", index=index, seed=delivery.seed, state=delivery.state)

    def __getattr__(self, item: str) -> Any:
        return getattr(self._inner, item)

    def generate_candidate(self, task: GenerativeTask, *args: Any, **kw: Any) -> Any:
        entry: Dict[str, Any] = {"seed": kw.get("seed"), "temperature": kw.get("temperature"),
                                 "prompt_variant": kw.get("prompt_variant"), "feedback_chars": len(kw.get("feedback") or ""),
                                 "outcome": "not finished", "reward": None,
                                 "effective": unknown("the generator did not report what it sent")}
        call: Dict[str, Any] = {"delivered": [], "candidate": None, "error": None}
        index = len(self.requests)
        self.requests.append(entry)
        self.calls.append(call)
        self._note("call", index=index, seed=entry["seed"])
        try:
            with observe_deliveries(lambda d: self._delivered(call["delivered"], index, d)):
                cand = self._inner.generate_candidate(task, *args, **kw)
        except BaseException as exc:
            entry["outcome"] = "raised " + type(exc).__name__
            call["error"] = exc.to_dict() if isinstance(exc, ForgeError) else {"code": type(exc).__name__, "message": str(exc)}
            raise
        call["candidate"] = cand
        entry["outcome"] = "returned"
        entry["reward"] = plain(getattr(cand, "reward", None))
        for stage in getattr(cand, "stages", None) or []:
            sent = stage.output.get("request") if stage.name == "generate" and isinstance(stage.output, dict) else None
            if isinstance(sent, dict):
                entry["effective"] = plain(dict(sent, prompt_variant=cand.prompt_variant))
        return cand
