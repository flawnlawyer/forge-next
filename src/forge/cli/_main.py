"""``forge`` command line. ``main(argv) -> int`` runs in-process (tests call it directly)."""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
import platform
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, TextIO

from ..contracts.errors import ForgeError, ValidationError
from ..contracts.types import JobState

# ForgeError.code -> process exit code (documented in docs/modules/cli.md)
EXIT_CODES: Dict[str, int] = {
    "validation_error": 2, "config_error": 2,
    "not_found": 3,
    "plugin_error": 4,
    "resource_error": 5, "admission_denied": 5, "resource_exhausted": 5, "limits_unavailable": 5,
    "model_error": 6, "model_unavailable": 6, "model_timeout": 6,
    "sandbox_error": 7, "sandbox_unavailable": 7, "sandbox_timeout": 7, "sandbox_violation": 7,
    "runtime_error": 8, "job_cancelled": 8, "job_timeout": 8, "dependency_failed": 8,
    "storage_error": 9,
    "pipeline_error": 10, "code_extraction_error": 10, "evaluation_error": 10,
    "optimization_error": 10, "artifact_error": 10,
}
EXIT_OK, EXIT_GENERIC, EXIT_USAGE, EXIT_WAIT_TIMEOUT, EXIT_INTERRUPTED = 0, 1, 2, 124, 130


def exit_code_for(error: ForgeError) -> int:
    return EXIT_CODES.get(getattr(error, "code", ""), EXIT_GENERIC)


class _Usage(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # never sys.exit inside main()
        raise _Usage("%s: error: %s" % (self.prog, message))

    def exit(self, status: int = 0, message: Optional[str] = None) -> None:
        if message:
            sys.stderr.write(message)
        raise _Exit(status)


class _Exit(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class Cli:
    def __init__(self, args: argparse.Namespace, out: TextIO, err: TextIO,
                 forge_factory: Optional[Callable[..., Any]]) -> None:
        self.args, self.out, self.err, self._factory = args, out, err, forge_factory
        self._forge: Any = None

    # -------------------------------------------------------------- helpers
    def config(self) -> Any:
        from ..config import load_config
        overrides = {"home": self.args.home} if self.args.home else None
        path = self.args.config
        if path is None and self.args.home and not os.environ.get("FORGE_CONFIG"):
            candidate = Path(self.args.home) / "forge.toml"
            path = str(candidate) if candidate.is_file() else None
        return load_config(path, overrides=overrides)

    def forge(self, *, start_runtime: bool = False, telemetry: bool = False) -> Any:
        if self._forge is None:
            cfg = self.config()
            if self._factory is not None:
                self._forge = self._factory(cfg, start_runtime=start_runtime, telemetry=telemetry)
            else:
                from ..api import Forge
                self._forge = Forge(cfg, start_runtime=start_runtime, telemetry=telemetry)
        return self._forge

    def runtime_forge(self) -> Any:
        """Forge that must own the runtime (worker/dashboard): refuse to run in client mode."""
        f = self.forge(start_runtime=True, telemetry=True)
        err = getattr(f, "runtime_error", None)
        if err is not None:
            raise err
        return f

    def close(self) -> None:
        if self._forge is not None:
            self._forge.close()
            self._forge = None

    def emit(self, data: Any, text: Optional[Callable[[], str]] = None) -> None:
        if self.args.json:
            self.out.write(json.dumps(_jsonable(data), indent=2, sort_keys=True, default=str) + "\n")
        else:
            self.out.write((text() if text else _pretty(data)).rstrip("\n") + "\n")
        self.out.flush()

    def line(self, data: Any, text: str) -> None:
        """Streaming output: one JSON object per line in --json mode."""
        if self.args.json:
            self.out.write(json.dumps(_jsonable(data), sort_keys=True, default=str) + "\n")
        else:
            self.out.write(text + "\n")
        self.out.flush()

    # ------------------------------------------------------------- commands
    def cmd_version(self) -> int:
        from .. import CONTRACT_VERSION, __version__
        data = {"forge": __version__, "contract": CONTRACT_VERSION, "python": platform.python_version(),
                "platform": platform.platform()}
        self.emit(data, lambda: "forge %s (contract %s, python %s)" % (__version__, CONTRACT_VERSION,
                                                                        data["python"]))
        return 0

    def cmd_doctor(self) -> int:
        checks: List[Dict[str, Any]] = []

        def add(name: str, ok: bool, detail: Any, required: bool = False) -> None:
            checks.append({"name": name, "ok": bool(ok), "detail": detail, "required": required})

        add("python", sys.version_info >= (3, 11), platform.python_version(), required=True)
        for extra, mod in (("browser", "playwright"), ("telemetry", "psutil"), ("vision", "PIL"),
                           ("vision", "numpy")):
            add("extra:%s:%s" % (extra, mod), importlib.util.find_spec(mod) is not None,
                "installed" if importlib.util.find_spec(mod) else "missing (optional)")
        f = self.forge()
        h = f.health()
        add("storage", h["storage"]["ok"], h["storage"]["error"] or h["storage"]["details"].get("path"),
            required=True)
        for comp, label in (("models", "models (provider)"), ("sandbox", "sandbox"), ("resources", "resources"),
                            ("evaluation", "evaluation"), ("optimize", "optimize")):
            add(label, h[comp]["ok"], h[comp]["error"] or _short(h[comp]["details"]))
        try:
            hw = f.hardware()
            add("hardware", True, {"tier": hw.tier, "cpu_logical": hw.cpu_logical, "mem_total": hw.mem_total,
                                   "os": "%s %s" % (hw.os, hw.os_version)})
        except Exception as exc:
            add("hardware", False, str(exc))
        try:
            limits = importlib.import_module("forge.resources.limits").limits_supported()
            add("process limits", bool(limits.get("memory")), limits)
        except Exception as exc:
            add("process limits", False, "forge.resources.limits unavailable: %s" % exc)
        if self.args.selftest:
            try:
                rep = importlib.import_module("forge.resources.selftest").limits_selftest(quick=True)
                add("limits selftest", rep.get("status") in ("ok", "skipped") or bool(rep.get("ok")),
                    {k: rep.get(k) for k in ("status", "ok", "note", "checks") if k in rep})
            except Exception as exc:
                add("limits selftest", False, "unavailable: %s" % exc)
        ok = all(c["ok"] for c in checks if c["required"])
        self.emit({"ok": ok, "checks": checks}, lambda: "\n".join(
            "[%s] %-28s %s" % ("ok" if c["ok"] else ("FAIL" if c["required"] else "--"), c["name"],
                               _short(c["detail"])) for c in checks))
        return 0 if ok else EXIT_GENERIC

    def cmd_hw(self) -> int:
        hw = self.forge().hardware()
        self.emit(hw.to_dict())
        return 0

    def cmd_resources(self) -> int:
        f = self.forge()
        n = 0
        while True:
            snap = f.resources()
            d = snap.to_dict()
            if self.args.watch:
                self.line(d, "%s cpu=%s%% mem_avail=%s load=%s%%" % (
                    time.strftime("%H:%M:%S", time.localtime(snap.timestamp)), _fmt(snap.cpu_busy_pct),
                    _bytes(snap.mem_available), _fmt(snap.mem_load_pct)))
            else:
                self.emit({"snapshot": d, "budget": f.budget()})
            n += 1
            if not self.args.watch or (self.args.count and n >= self.args.count):
                return 0
            time.sleep(self.args.watch)

    def cmd_models(self) -> int:
        f = self.forge()
        a = self.args
        if a.models_cmd == "list":
            ms = f.models()
            self.emit([m.to_dict() for m in ms], lambda: _table(
                [m.to_dict() for m in ms], ["name", "provider", "parameter_size", "quantization", "loaded"]))
        elif a.models_cmd == "show":
            self.emit(f.model(a.name).to_dict())
        elif a.models_cmd == "load":
            f.load_model(a.name)
            self.emit({"loaded": a.name}, lambda: "loaded %s" % a.name)
        elif a.models_cmd == "unload":
            f.unload_model(a.name)
            self.emit({"unloaded": a.name}, lambda: "unloaded %s" % a.name)
        return 0

    def _task(self) -> Any:
        a = self.args
        if a.task:
            try:
                data = json.loads(Path(a.task).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValidationError("cannot read task file %s: %s" % (a.task, exc)) from exc
            if a.prompt:
                raise ValidationError("give either PROMPT or --task, not both")
            return data
        if not a.prompt:
            raise ValidationError("a PROMPT or --task FILE.json is required")
        return a.prompt

    def cmd_run(self) -> int:
        a = self.args
        f = self.forge()
        run = f.run_task(self._task(), strategy=a.strategy, budget=a.budget, model=a.model)
        best = run.best
        out: Dict[str, Any] = {"run_id": run.id, "task_id": run.task.id, "strategy": run.strategy,
                               "candidates": len(run.candidates), "best_id": run.best_id,
                               "best_reward": best.reward if best else 0.0,
                               "cancelled": bool(run.config.get("cancelled")), "code_path": None,
                               "screenshot_path": None}
        shot = best.sandbox.screenshot if best is not None and best.sandbox is not None else None
        if a.out and best is not None:
            d = Path(a.out)
            d.mkdir(parents=True, exist_ok=True)
            code_path = d / ("%s.js" % run.id)
            code_path.write_text(best.code or "", encoding="utf-8", errors="replace")
            out["code_path"] = str(code_path)
            if shot is not None:
                try:
                    p = d / ("%s.png" % run.id)
                    p.write_bytes(f.artifact_bytes(shot.id))
                    out["screenshot_path"] = str(p)
                except ForgeError as exc:
                    out["screenshot_error"] = exc.message
        elif shot is not None:
            out["screenshot_path"] = shot.path or None
        self.emit(out, lambda: "\n".join(
            ["run %s  best reward %.3f  (%d candidate(s), strategy %s)%s" % (
                out["run_id"], out["best_reward"], out["candidates"], out["strategy"],
                "  [cancelled]" if out["cancelled"] else "")]
            + (["code:       %s" % out["code_path"]] if out["code_path"] else [])
            + (["screenshot: %s" % out["screenshot_path"]] if out["screenshot_path"] else [])))
        return 0

    def cmd_submit(self) -> int:
        a = self.args
        f = self.forge(start_runtime=a.wait)
        job = f.submit_task(self._task(), strategy=a.strategy, budget=a.budget, model=a.model, priority=a.priority)
        if a.wait:
            return self._report_wait(f.wait(job.id, timeout=a.timeout))
        self.emit(job.to_dict(), lambda: "submitted %s (%s); run `forge worker` or `forge dashboard` to execute"
                  % (job.id, job.state.value))
        return 0

    def _report_wait(self, rec: Any) -> int:
        self.emit(rec.to_dict(), lambda: _job_line(rec) + (
            "\nresult: %s" % json.dumps(rec.result) if rec.result else "") + (
            "\nerror: %s" % rec.error.get("message") if rec.error else ""))
        if not rec.state.terminal:
            return EXIT_WAIT_TIMEOUT
        if rec.state is JobState.SUCCEEDED:
            return 0
        return EXIT_CODES.get((rec.error or {}).get("code", ""), EXIT_GENERIC)

    def cmd_jobs(self) -> int:
        a = self.args
        # never start a runtime here: recovery would mark jobs owned by a running worker as interrupted
        f = self.forge()
        if a.jobs_cmd == "list":
            jobs = f.jobs(state=a.state, limit=a.limit)
            self.emit([j.to_dict() for j in jobs], lambda: _table([{
                "id": j.id, "kind": j.spec.kind, "state": j.state.value, "prio": j.spec.priority,
                "attempts": j.attempts, "progress": "%.0f%%" % (j.progress * 100), "name": j.spec.name}
                for j in jobs], ["id", "kind", "state", "prio", "attempts", "progress", "name"]))
        elif a.jobs_cmd == "show":
            self.emit(f.job(a.id).to_dict())
        elif a.jobs_cmd == "cancel":
            rec = f.cancel(a.id)
            self.emit(rec.to_dict(), lambda: "%s: %s%s" % (rec.id, rec.state.value,
                                                           " (cancel requested)" if not rec.state.terminal else ""))
        elif a.jobs_cmd == "wait":
            return self._report_wait(f.wait(a.id, timeout=a.timeout))
        return 0

    def cmd_worker(self) -> int:
        f = self.runtime_forge()
        self.err.write("forge worker: processing jobs (Ctrl-C to stop)\n")
        if self.args.until_idle:
            f.runtime.run_until_idle(timeout=self.args.timeout)
            self.emit(f.runtime.stats())
            return 0
        while True:  # pragma: no cover - interactive
            time.sleep(1.0)

    def cmd_events(self) -> int:
        a = self.args
        f = self.forge()
        since = a.since
        deadline = time.monotonic() + a.timeout if a.timeout else None
        kinds = [a.kind] if a.kind else None
        evs = f.events(job_id=a.job, since_id=since, kinds=kinds, limit=a.limit)
        if not a.follow:
            self.emit([e.to_dict() for e in evs], lambda: "\n".join(_event_line(e) for e in evs) or "(no events)")
            return 0
        while True:
            for e in evs:
                self.line(e.to_dict(), _event_line(e))
                since = max(since, e.id or since)
            if deadline is not None and time.monotonic() >= deadline:
                return 0
            time.sleep(a.interval)
            evs = f.events(job_id=a.job, since_id=since, kinds=kinds, limit=a.limit)

    def cmd_runs(self) -> int:
        a = self.args
        f = self.forge()
        if a.runs_cmd == "list":
            runs = f.runs(limit=a.limit)
            self.emit([_run_summary(r) for r in runs], lambda: _table(
                [_run_summary(r) for r in runs], ["id", "task_id", "strategy", "candidates", "best_reward", "job_id"]))
        else:
            run = f.run(a.id)
            if a.full:
                self.emit(run.to_dict())
            else:
                s = _run_summary(run)
                s["candidates"] = [{"id": c.id, "reward": c.reward, "model": c.model, "parent_id": c.parent_id,
                                    "screenshot": (c.sandbox.screenshot.id if c.sandbox and c.sandbox.screenshot
                                                   else None)} for c in run.candidates]
                self.emit(s)
        return 0

    def cmd_bench(self) -> int:
        a = self.args
        f = self.forge()
        if a.bench_cmd == "list":
            suites = f.suites()
            self.emit(suites, lambda: "\n".join(suites))
            return 0
        exp = f.benchmark(a.suite, strategy=a.strategy, budget=a.budget, repetitions=a.repetitions, model=a.model,
                          replication=a.replication)
        self.emit(exp.to_dict(), lambda: "experiment %s (%s) status=%s%s\n%s" % (
            exp.id, exp.name, exp.status, " [SIMULATED]" if exp.is_simulated else "",
            json.dumps(exp.summary, indent=2, default=str)))
        return 0 if exp.status != "failed" else EXIT_GENERIC

    def cmd_experiments(self) -> int:
        a = self.args
        f = self.forge()
        if a.exp_cmd == "list":
            exps = f.experiments(limit=a.limit)
            rows = [{"id": x.id, "name": x.name, "kind": x.kind, "status": x.status, "dataset": x.dataset,
                     "simulated": x.is_simulated} for x in exps]
            self.emit([x.to_dict() for x in exps], lambda: _table(rows, ["id", "name", "kind", "status", "dataset",
                                                                          "simulated"]))
        else:
            exp = f.experiment(a.id)
            d = exp.to_dict()
            d["trials"] = [t.to_dict() for t in f.trials(a.id)]
            self.emit(d)
        return 0

    def cmd_config(self) -> int:
        from ..config import default_config_path, dump_toml, redact
        from ..contracts.config import ForgeConfig
        a = self.args
        path = Path(a.config) if a.config else (
            Path(a.home) / "forge.toml" if a.home else default_config_path())
        if a.config_cmd == "path":
            self.emit({"path": str(path), "exists": path.is_file()}, lambda: str(path))
        elif a.config_cmd == "show":
            cfg = self.config()
            red = redact(cfg)
            self.emit(red, lambda: dump_toml(ForgeConfig.from_dict(red)))
        elif a.config_cmd == "init":
            if path.exists() and not a.force:
                raise ValidationError("%s already exists (use --force to overwrite)" % path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(dump_toml(ForgeConfig(), comment_default_budget=True), encoding="utf-8")
            self.emit({"path": str(path), "written": True}, lambda: "wrote %s" % path)
        return 0

    def cmd_dashboard(self) -> int:  # pragma: no cover - blocking server, covered via make_server tests
        from ..dashboard import serve
        f = self.runtime_forge()
        host = self.args.host or f.config.dashboard.host
        port = self.args.port if self.args.port is not None else f.config.dashboard.port
        serve(f, host, port, out=self.err)
        return 0


# ------------------------------------------------------------------ formatting
def _jsonable(v: Any) -> Any:
    if hasattr(v, "to_dict"):
        return v.to_dict()
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    return v


def _pretty(data: Any) -> str:
    return json.dumps(_jsonable(data), indent=2, sort_keys=True, default=str)


def _short(v: Any, n: int = 100) -> str:
    s = v if isinstance(v, str) else json.dumps(v, default=str, sort_keys=True)
    return s if len(s) <= n else s[: n - 3] + "..."


def _fmt(v: Optional[float]) -> str:
    return "?" if v is None else "%.1f" % v


def _bytes(n: Optional[int]) -> str:
    if n is None:
        return "?"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return "%.1f%s" % (n, unit) if unit != "B" else "%d%s" % (n, unit)
        n = n / 1024.0  # type: ignore[assignment]
    return str(n)  # pragma: no cover


def _printable(text: str) -> str:
    """Control characters as visible text: names and prompts from outside must not steer the terminal."""
    return "".join("\\x%02x" % ord(c) if ord(c) < 32 or 127 <= ord(c) < 160 else c for c in text)


def _table(rows: List[Dict[str, Any]], cols: Sequence[str]) -> str:
    if not rows:
        return "(none)"
    cells = [[("" if r.get(c) is None else _printable(str(r.get(c)))) for c in cols] for r in rows]
    widths = [max(len(c), *(len(row[i]) for row in cells)) for i, c in enumerate(cols)]
    lines = ["  ".join(c.upper().ljust(w) for c, w in zip(cols, widths))]
    lines += ["  ".join(v.ljust(w) for v, w in zip(row, widths)) for row in cells]
    return "\n".join(lines)


def _job_line(j: Any) -> str:
    return "%s  %s  %s  attempts=%d" % (j.id, j.spec.kind, j.state.value, j.attempts)


def _event_line(e: Any) -> str:
    ts = time.strftime("%H:%M:%S", time.localtime(e.timestamp))
    who = e.job_id or e.run_id or "-"
    return "%5s %s %-5s %-18s %s %s" % (e.id, ts, e.level, e.kind, who, _short(e.data, 120))


def _run_summary(r: Any) -> Dict[str, Any]:
    best = r.best
    return {"id": r.id, "task_id": r.task.id, "strategy": r.strategy, "candidates": len(r.candidates),
            "best_id": r.best_id, "best_reward": round(best.reward, 4) if best else None, "job_id": r.job_id,
            "started_at": r.started_at, "finished_at": r.finished_at,
            "cancelled": bool(r.config.get("cancelled"))}


# ---------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="forge", description="FORGE: CPU-first generative execution framework")
    p.add_argument("--config", help="config TOML file (default: $FORGE_CONFIG or <home>/forge.toml)")
    p.add_argument("--home", help="data directory (default: $FORGE_HOME or platform data dir)")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    sub = p.add_subparsers(dest="cmd", parser_class=_Parser)
    sub.required = True

    sub.add_parser("version", help="print versions")
    dr = sub.add_parser("doctor", help="check environment, extras, Ollama, sandbox, limits")
    dr.add_argument("--no-selftest", dest="selftest", action="store_false",
                    help="skip the quick process-limits self-test (spawns small child processes)")
    sub.add_parser("hw", help="hardware profile")
    r = sub.add_parser("resources", help="current resource snapshot")
    r.add_argument("--watch", type=float, metavar="N", help="refresh every N seconds")
    r.add_argument("--count", type=int, default=0, help="stop after this many samples (with --watch)")

    m = sub.add_parser("models", help="model provider operations")
    ms = m.add_subparsers(dest="models_cmd", parser_class=_Parser)
    ms.required = True
    ms.add_parser("list")
    for name in ("show", "load", "unload"):
        ms.add_parser(name).add_argument("name")

    def task_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("prompt", nargs="?", help="prompt text")
        sp.add_argument("--task", metavar="FILE.json", help="GenerativeTask as JSON")
        sp.add_argument("--strategy", help="optimizer: single, best_of_n, refine, bandit")
        sp.add_argument("--budget", type=int, help="max candidates")
        sp.add_argument("--model", help="model name")

    rn = sub.add_parser("run", help="run a task now and print the best reward")
    task_args(rn)
    rn.add_argument("--out", metavar="DIR", help="write best code and screenshot here")
    sb = sub.add_parser("submit", help="queue a task as a background job")
    task_args(sb)
    sb.add_argument("--priority", type=int, default=0)
    sb.add_argument("--wait", action="store_true", help="run it in this process and wait")
    sb.add_argument("--timeout", type=float, default=None)

    j = sub.add_parser("jobs", help="list/show/cancel/wait jobs")
    js = j.add_subparsers(dest="jobs_cmd", parser_class=_Parser)
    js.required = True
    jl = js.add_parser("list")
    jl.add_argument("--state", choices=[s.value for s in JobState])
    jl.add_argument("--limit", type=int, default=50)
    for name in ("show", "cancel"):
        js.add_parser(name).add_argument("id")
    jw = js.add_parser("wait")
    jw.add_argument("id")
    jw.add_argument("--timeout", type=float, default=None)

    w = sub.add_parser("worker", help="execute queued jobs in this process")
    w.add_argument("--until-idle", action="store_true", help="exit when the queue is empty")
    w.add_argument("--timeout", type=float, default=3600.0)

    ev = sub.add_parser("events", help="show events")
    ev.add_argument("--job")
    ev.add_argument("--kind")
    ev.add_argument("--since", type=int, default=0, help="only events with id > SINCE")
    ev.add_argument("--limit", type=int, default=200)
    ev.add_argument("--follow", action="store_true")
    ev.add_argument("--interval", type=float, default=1.0)
    ev.add_argument("--timeout", type=float, default=None, help="stop following after N seconds")

    rs = sub.add_parser("runs", help="pipeline runs")
    rss = rs.add_subparsers(dest="runs_cmd", parser_class=_Parser)
    rss.required = True
    rss.add_parser("list").add_argument("--limit", type=int, default=50)
    rsh = rss.add_parser("show")
    rsh.add_argument("id")
    rsh.add_argument("--full", action="store_true", help="include all candidate data")

    b = sub.add_parser("bench", help="benchmarks")
    bs = b.add_subparsers(dest="bench_cmd", parser_class=_Parser)
    bs.required = True
    bs.add_parser("list")
    br = bs.add_parser("run")
    br.add_argument("suite")
    br.add_argument("--strategy")
    br.add_argument("--budget", type=int, default=1)
    br.add_argument("--repetitions", type=int, default=1)
    br.add_argument("--replication", metavar="ID", help="use another set of seeds; the same ID gives the same seeds "
                                                        "again (default: the standard seeds)")
    br.add_argument("--model")

    x = sub.add_parser("experiments", help="experiment records")
    xs = x.add_subparsers(dest="exp_cmd", parser_class=_Parser)
    xs.required = True
    xs.add_parser("list").add_argument("--limit", type=int, default=50)
    xs.add_parser("show").add_argument("id")

    c = sub.add_parser("config", help="configuration")
    cs = c.add_subparsers(dest="config_cmd", parser_class=_Parser)
    cs.required = True
    cs.add_parser("show")
    cs.add_parser("path")
    ci = cs.add_parser("init")
    ci.add_argument("--force", action="store_true")

    d = sub.add_parser("dashboard", help="serve the local dashboard")
    d.add_argument("--host")
    d.add_argument("--port", type=int)
    return p


def main(argv: Optional[Sequence[str]] = None, *, forge_factory: Optional[Callable[..., Any]] = None,
         stdout: Optional[TextIO] = None, stderr: Optional[TextIO] = None) -> int:
    """Entry point. ``forge_factory(config, start_runtime=..., telemetry=...)`` lets tests inject a Forge."""
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    argv = list(argv) if argv is not None else sys.argv[1:]
    # E17: accept the global --json anywhere before a "--" separator (`forge doctor --json`)
    cut = argv.index("--") if "--" in argv else len(argv)
    if "--json" in argv[:cut]:
        argv = ["--json"] + [a for i, a in enumerate(argv) if not (i < cut and a == "--json")]
    try:
        args = build_parser().parse_args(argv)
    except _Usage as exc:
        err.write(str(exc) + "\n")
        return EXIT_USAGE
    except _Exit as exc:  # --help
        return exc.status
    cli = Cli(args, out, err, forge_factory)
    handler = getattr(cli, "cmd_" + args.cmd)
    try:
        return int(handler() or 0)
    except ForgeError as exc:
        if args.json:
            out.write(json.dumps({"error": exc.to_dict()}, default=str) + "\n")
        err.write("forge: %s: %s\n" % (exc.code, "\n".join(map(_printable, exc.message.splitlines()))))
        return exit_code_for(exc)
    except KeyboardInterrupt:
        err.write("forge: interrupted\n")
        return EXIT_INTERRUPTED
    except Exception as exc:
        err.write("forge: internal error: %s: %s\n" % (type(exc).__name__, "\n".join(map(_printable, str(exc).splitlines()))))
        if os.environ.get("FORGE_DEBUG"):
            import traceback
            traceback.print_exc(file=err)
        return EXIT_GENERIC
    finally:
        try:
            cli.close()
        except Exception:
            pass
