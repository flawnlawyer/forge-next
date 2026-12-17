#!/usr/bin/env python3
"""FORGE static security/policy scanner (A7 QA).

AST-based, standard library only, no third-party imports. Scans Python sources (default:
``src/forge``) for patterns that violate FORGE's non-negotiable rules (CLAUDE.md):

  FP001  third-party import at module import time (allowed only inside a function, a
         ``try`` block, or ``if TYPE_CHECKING:``)
  FP002  ``shell=`` passed to any call with a value other than the literal ``False``
  FP003  builtin ``eval`` / ``exec`` / ``compile`` / ``__import__`` call
  FP004  shell-spawning os/subprocess helpers (``os.system``, ``os.popen``, ``os.spawn*``,
         ``os.exec*``, ``subprocess.getoutput``, ``subprocess.getstatusoutput``)
  FP005  unsafe deserialisation (``pickle``/``cPickle``/``dill``/``marshal`` ``load(s)``,
         ``shelve.open``, ``jsonpickle.decode``)
  FP006  wildcard bind address literal (``"0.0.0.0"`` or ``"::"``) outside a comparison
  FP007  subprocess call whose argv is a string (str literal, f-string, ``%``/``+``/``.format``)
  FP008  environment dict printed / logged / dumped (``os.environ`` passed whole)
  FP009  hard-coded secret (known key formats, or secret-named variable with a literal)
  FP010  ``yaml.load`` / ``yaml.unsafe_load`` / ``yaml.full_load``
  FP011  insecure temp file (``tempfile.mktemp``) or disabled TLS verification
         (``ssl._create_unverified_context``, ``verify=False``, ``CERT_NONE``)

Suppression: append ``# policy: allow FP0xx <reason>`` on the offending line. A suppression
without a reason is itself reported (FP000). Suppressions are listed in ``--json`` output so
reviewers can audit them.

CLI::

    python tools/policy_scan.py [PATH ...] [--json] [--list-rules] [--select FP001,FP003]

Exit status: 0 = clean, 1 = findings, 2 = usage / parse error.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Set

RULES: Dict[str, str] = {
    "FP000": "policy suppression without a reason",
    "FP001": "third-party import at module import time (move into a function or try block)",
    "FP002": "shell= must be the literal False (or omitted)",
    "FP003": "eval/exec/compile/__import__ are forbidden",
    "FP004": "shell-spawning os/subprocess helper",
    "FP005": "unsafe deserialisation (pickle/marshal/shelve/...)",
    "FP006": "wildcard bind address literal (0.0.0.0 / ::)",
    "FP007": "subprocess argv must be a list, not a string",
    "FP008": "environment dict printed/logged/serialised",
    "FP009": "hard-coded secret",
    "FP010": "yaml.load/unsafe_load/full_load",
    "FP011": "insecure tempfile or disabled TLS verification",
    "FP999": "file could not be parsed",
}

FIRST_PARTY = {"forge"}
# Third-party packages FORGE knows about (optional extras); any other non-stdlib import is
# also reported. Listed for documentation of the error message only.
KNOWN_EXTRAS = {"playwright": "browser", "psutil": "telemetry", "PIL": "vision", "numpy": "vision"}

SUBPROCESS_FUNCS = {"run", "Popen", "call", "check_call", "check_output"}
FORGE_SPAWN_FUNCS = {"spawn_limited"}
SHELL_HELPERS_OS = {"system", "popen", "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv",
                    "spawnve", "spawnvp", "spawnvpe", "execl", "execle", "execlp", "execlpe",
                    "execv", "execve", "execvp", "execvpe", "startfile"}
SHELL_HELPERS_SUBPROCESS = {"getoutput", "getstatusoutput"}
UNSAFE_DESER = {("pickle", "load"), ("pickle", "loads"), ("cPickle", "load"), ("cPickle", "loads"),
                ("_pickle", "load"), ("_pickle", "loads"), ("dill", "load"), ("dill", "loads"),
                ("marshal", "load"), ("marshal", "loads"), ("shelve", "open"),
                ("jsonpickle", "decode"), ("pickle", "Unpickler")}
LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
DUMP_FUNCS = {("json", "dumps"), ("json", "dump"), ("pprint", "pprint"), ("pprint", "pformat")}

SECRET_VALUE_PATTERNS = [
    ("aws access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private key block", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----")),
    ("github token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("openai/anthropic-style key", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_\-]{20,}\b")),
    ("slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b")),
    ("google api key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("url with credentials", re.compile(r"\b[a-z][a-z0-9+.\-]*://[^/\s:@]+:[^/\s@]{3,}@")),
]
SECRET_NAME = re.compile(r"(?i)(?:^|_)(password|passwd|pwd|secret|api_?key|access_?key|private_?key|"
                         r"auth_?token|access_?token|bearer|client_?secret)$")
PLACEHOLDER = re.compile(r"(?i)^(|x+|\*+|changeme|redacted|<[^>]*>|\$\{[^}]*\}|%\([^)]*\)s|none|null|"
                         r"\[redacted\]|example|dummy|test|fake.*)$")
SUPPRESS = re.compile(r"#\s*policy:\s*allow\s+(FP\d{3})\b[ \t]*(.*)$")
WILDCARD_HOSTS = {"0.0.0.0", "::", "[::]"}


@dataclass
class Finding:
    rule: str
    path: str
    line: int
    col: int
    message: str
    suppressed: bool = False
    reason: str = ""

    def format(self) -> str:
        tag = " (suppressed: %s)" % self.reason if self.suppressed else ""
        return "%s:%d:%d: %s %s%s" % (self.path, self.line, self.col, self.rule, self.message, tag)


@dataclass
class ScanResult:
    files: int = 0
    findings: List[Finding] = field(default_factory=list)

    @property
    def active(self) -> List[Finding]:
        return [f for f in self.findings if not f.suppressed]

    def to_dict(self) -> dict:
        return {"files": self.files, "active": len(self.active),
                "findings": [asdict(f) for f in self.findings]}


def _stdlib_names() -> Set[str]:
    names = set(getattr(sys, "stdlib_module_names", ()))
    names.update(sys.builtin_module_names)
    names.add("__future__")
    return names


STDLIB = _stdlib_names()


def _dotted(node: ast.AST) -> Optional[str]:
    """Return 'a.b.c' for Name/Attribute chains, else None."""
    parts: List[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _is_str_expr(node: ast.AST) -> bool:
    """True when the expression obviously evaluates to a str (not a list)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return True
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        return _is_str_expr(node.left) or (isinstance(node.op, ast.Add) and _is_str_expr(node.right))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("format", "join"):
        return _is_str_expr(node.func.value)
    return False


class _Visitor(ast.NodeVisitor):
    def __init__(self, path: str, source_lines: Sequence[str]) -> None:
        self.path = path
        self.lines = source_lines
        self.findings: List[Finding] = []
        self._stack: List[ast.AST] = []        # enclosing nodes
        self._aliases: Dict[str, str] = {}     # local name -> module dotted name (import x as y)
        self._parents: Dict[int, ast.AST] = {}

    # ------------------------------------------------------------------ utils
    def report(self, rule: str, node: ast.AST, message: str) -> None:
        line = getattr(node, "lineno", 0)
        col = getattr(node, "col_offset", 0)
        self.findings.append(Finding(rule, self.path, line, col, message))

    def _resolve(self, dotted: Optional[str]) -> Optional[str]:
        if not dotted:
            return None
        head, _, rest = dotted.partition(".")
        if head in self._aliases:
            head = self._aliases[head]
        return head + ("." + rest if rest else "")

    def generic_visit(self, node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            self._parents[id(child)] = node
        self._stack.append(node)
        super().generic_visit(node)
        self._stack.pop()

    def _import_time(self) -> bool:
        """Is the current node executed at module import time, outside a try block?"""
        for anc in self._stack:
            if isinstance(anc, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.Try)):
                return False
            if sys.version_info >= (3, 11) and isinstance(anc, getattr(ast, "TryStar", ())):
                return False
            if isinstance(anc, ast.If):
                test = _dotted(anc.test)
                if test and test.split(".")[-1] == "TYPE_CHECKING":
                    return False
        return True

    # ---------------------------------------------------------------- imports
    def _check_module(self, node: ast.AST, module: str) -> None:
        top = module.split(".")[0]
        if top in STDLIB or top in FIRST_PARTY or not top:
            return
        if self._import_time():
            extra = KNOWN_EXTRAS.get(top)
            hint = " (optional extra %r)" % extra if extra else ""
            self.report("FP001", node, "module-level import of third-party %r%s" % (top, hint))

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._check_module(node, alias.name)
            if alias.asname:
                self._aliases[alias.asname] = alias.name
            else:
                self._aliases.setdefault(alias.name.split(".")[0], alias.name.split(".")[0])
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level == 0 and node.module:
            self._check_module(node, node.module)
            for alias in node.names:
                self._aliases[alias.asname or alias.name] = "%s.%s" % (node.module, alias.name)
        self.generic_visit(node)

    # ------------------------------------------------------------------ calls
    def visit_Call(self, node: ast.Call) -> None:
        raw = _dotted(node.func)
        name = self._resolve(raw) or ""
        parts = name.split(".")
        last = parts[-1] if parts else ""
        mod = ".".join(parts[:-1])

        # FP002 shell=
        for kw in node.keywords:
            if kw.arg == "shell" and not (isinstance(kw.value, ast.Constant) and kw.value.value is False):
                self.report("FP002", kw.value, "shell=%s" % ast.unparse(kw.value))
            if kw.arg == "verify" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                self.report("FP011", kw.value, "verify=False disables TLS verification")

        # FP003 eval/exec/compile/__import__ (bare builtins or builtins.x)
        if raw in ("eval", "exec", "compile", "__import__") or name in (
                "builtins.eval", "builtins.exec", "builtins.compile", "builtins.__import__"):
            self.report("FP003", node, "call to %s()" % last)

        # FP004 shell helpers
        if (mod == "os" and last in SHELL_HELPERS_OS) or (mod == "subprocess" and last in SHELL_HELPERS_SUBPROCESS):
            self.report("FP004", node, "%s() spawns via a shell or replaces the process" % name)

        # FP005 unsafe deserialisation
        if (mod, last) in UNSAFE_DESER:
            self.report("FP005", node, "%s() can execute arbitrary code on untrusted data" % name)

        # FP007 subprocess argv string
        is_sub = (mod == "subprocess" and last in SUBPROCESS_FUNCS) or last in FORGE_SPAWN_FUNCS \
            or (mod.endswith("asyncio") and last in ("create_subprocess_exec", "create_subprocess_shell"))
        if is_sub:
            if last == "create_subprocess_shell":
                self.report("FP004", node, "asyncio.create_subprocess_shell spawns via a shell")
            argv = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "args"), None)
            if argv is not None and _is_str_expr(argv):
                self.report("FP007", argv, "%s() argv is a string; pass a list" % name)

        # FP008 env dict logged / printed / dumped
        is_sink = raw == "print" or (mod, last) in DUMP_FUNCS \
            or (isinstance(node.func, ast.Attribute) and node.func.attr in LOG_METHODS)
        if is_sink:
            for arg in list(node.args) + [k.value for k in node.keywords]:
                if self._contains_whole_environ(arg):
                    self.report("FP008", arg, "whole environment passed to %s()" % (raw or last))
                    break

        # FP010 yaml
        if mod == "yaml" and last in ("load", "unsafe_load", "full_load", "load_all", "unsafe_load_all"):
            self.report("FP010", node, "%s(); use yaml.safe_load (and note yaml is not a core dependency)" % name)

        # FP011 insecure temp / TLS
        if name in ("tempfile.mktemp",) or name.endswith("ssl._create_unverified_context"):
            self.report("FP011", node, "%s() is insecure" % name)

        self.generic_visit(node)

    def _contains_whole_environ(self, node: ast.AST) -> bool:
        """True if ``os.environ`` (or ``environ``) appears not as a subscript/.get target."""
        parents: Dict[int, ast.AST] = {}
        for p in ast.walk(node):
            for c in ast.iter_child_nodes(p):
                parents[id(c)] = p
        for sub in ast.walk(node):
            d = _dotted(sub) if isinstance(sub, (ast.Attribute, ast.Name)) else None
            resolved = self._resolve(d) if d else None
            if resolved not in ("os.environ", "os.environb"):
                continue
            parent = parents.get(id(sub))
            if isinstance(parent, ast.Subscript) and parent.value is sub:
                continue
            if isinstance(parent, ast.Attribute) and parent.value is sub and parent.attr in ("get",):
                continue
            if isinstance(parent, ast.Compare):
                continue  # e.g. "X" in os.environ
            return True
        return False

    # -------------------------------------------------------------- constants
    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            parent = self._parents.get(id(node))
            if node.value in WILDCARD_HOSTS and not isinstance(parent, ast.Compare) \
                    and not (isinstance(parent, (ast.Tuple, ast.List, ast.Set))
                             and isinstance(self._parents.get(id(parent)), ast.Compare)):
                self.report("FP006", node, "wildcard bind address %r" % node.value)
            for label, rx in SECRET_VALUE_PATTERNS:
                if rx.search(node.value):
                    self.report("FP009", node, "string literal looks like a %s" % label)
                    break
        self.generic_visit(node)

    def _secret_assign(self, target: ast.AST, value: Optional[ast.AST]) -> None:
        if value is None or not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
            return
        tname = _dotted(target) if isinstance(target, (ast.Name, ast.Attribute)) else None
        if not tname:
            return
        leaf = tname.split(".")[-1]
        if SECRET_NAME.search(leaf) and not PLACEHOLDER.match(value.value.strip()) and len(value.value) >= 8:
            self.report("FP009", value, "literal assigned to secret-named %r" % leaf)

    def visit_Assign(self, node: ast.Assign) -> None:
        for t in node.targets:
            self._secret_assign(t, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._secret_assign(node.target, node.value)
        self.generic_visit(node)

    def visit_keyword(self, node: ast.keyword) -> None:
        if node.arg and SECRET_NAME.search(node.arg) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str) and len(node.value.value) >= 8 \
                and not PLACEHOLDER.match(node.value.value.strip()):
            self.report("FP009", node.value, "literal passed as secret-named argument %r" % node.arg)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        name = self._resolve(_dotted(node)) or ""
        if name.endswith("ssl.CERT_NONE"):
            self.report("FP011", node, "ssl.CERT_NONE disables certificate verification")
        self.generic_visit(node)


def _apply_suppressions(findings: List[Finding], lines: Sequence[str]) -> List[Finding]:
    out: List[Finding] = []
    for f in findings:
        text = lines[f.line - 1] if 0 < f.line <= len(lines) else ""
        m = SUPPRESS.search(text)
        if m and m.group(1) == f.rule:
            reason = m.group(2).strip()
            if reason:
                f.suppressed, f.reason = True, reason
            else:
                out.append(Finding("FP000", f.path, f.line, 0, "suppression of %s has no reason" % f.rule))
        out.append(f)
    return out


def scan_source(source: str, path: str = "<string>") -> List[Finding]:
    """Scan one module's source text. Never executes it."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        return [Finding("FP999", path, exc.lineno or 0, exc.offset or 0, "syntax error: %s" % exc.msg)]
    lines = source.splitlines()
    v = _Visitor(path, lines)
    v.visit(tree)
    # de-duplicate (same rule, same position)
    seen = set()
    uniq = []
    for f in v.findings:
        key = (f.rule, f.line, f.col)
        if key not in seen:
            seen.add(key)
            uniq.append(f)
    return _apply_suppressions(uniq, lines)


def iter_python_files(paths: Iterable[Path]) -> Iterator[Path]:
    for p in paths:
        if p.is_dir():
            for f in sorted(p.rglob("*.py")):
                if "__pycache__" not in f.parts:
                    yield f
        elif p.suffix == ".py":
            yield p


def scan_paths(paths: Iterable[Path], select: Optional[Set[str]] = None) -> ScanResult:
    res = ScanResult()
    for f in iter_python_files(paths):
        res.files += 1
        text = f.read_text(encoding="utf-8", errors="replace")
        for finding in scan_source(text, str(f)):
            if select is None or finding.rule in select or finding.rule in ("FP000", "FP999"):
                res.findings.append(finding)
    return res


def main(argv: Optional[Sequence[str]] = None) -> int:
    default = Path(__file__).resolve().parent.parent / "src" / "forge"
    ap = argparse.ArgumentParser(description="FORGE static security policy scanner")
    ap.add_argument("paths", nargs="*", type=Path, help="files or directories (default: src/forge)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--list-rules", action="store_true")
    ap.add_argument("--select", default="", help="comma-separated rule ids to report")
    ap.add_argument("--show-suppressed", action="store_true")
    ns = ap.parse_args(argv)
    if ns.list_rules:
        for k, v in RULES.items():
            print("%s  %s" % (k, v))
        return 0
    paths = ns.paths or [default]
    for p in paths:
        if not p.exists():
            print("policy_scan: no such path: %s" % p, file=sys.stderr)
            return 2
    select = {s.strip() for s in ns.select.split(",") if s.strip()} or None
    res = scan_paths(paths, select)
    if ns.json:
        print(json.dumps(res.to_dict(), indent=2))
    else:
        for f in res.findings:
            if not f.suppressed or ns.show_suppressed:
                print(f.format())
        print("policy_scan: %d file(s), %d finding(s), %d suppressed"
              % (res.files, len(res.active), len(res.findings) - len(res.active)))
    return 1 if res.active else 0


if __name__ == "__main__":
    sys.exit(main())
