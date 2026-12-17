"""Static security policy over src/forge (A7 QA). Runs on any tree, no optional deps.

Two halves:
1. The real tree (``src/forge``) must be clean under ``tools/policy_scan.py``.
2. Fixture snippets prove every rule fires (positive) and does not misfire (negative), so a
   regression in the scanner itself cannot silently turn the tree check into a no-op.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "forge"


def _load_scanner():
    spec = importlib.util.spec_from_file_location("forge_policy_scan", ROOT / "tools" / "policy_scan.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses need the module registered
    spec.loader.exec_module(mod)
    return mod


ps = _load_scanner()


def rules_in(src: str):
    return sorted({f.rule for f in ps.scan_source(textwrap.dedent(src)) if not f.suppressed})


# ----------------------------------------------------------------- the tree
def test_source_tree_exists():
    assert (SRC / "__init__.py").is_file()
    assert (SRC / "contracts" / "__init__.py").is_file()


def test_src_forge_has_no_policy_violations():
    res = ps.scan_paths([SRC])
    assert res.files >= 6
    msg = "\n".join(f.format() for f in res.active)
    assert not res.active, "policy violations in src/forge:\n" + msg


def test_suppressions_in_tree_are_justified():
    res = ps.scan_paths([SRC])
    for f in res.findings:
        if f.suppressed:
            assert len(f.reason) >= 10, "suppression needs a real reason: " + f.format()


def test_contracts_import_only_stdlib_anywhere():
    """Contracts are imported by everyone: no third-party import even inside functions."""
    import ast
    stdlib = ps.STDLIB
    for path in (SRC / "contracts").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods = [node.module]
            else:
                continue
            for m in mods:
                top = m.split(".")[0]
                assert top in stdlib or top == "forge", "%s imports %s" % (path, m)


def test_pyproject_core_has_no_dependencies():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    import tomllib
    data = tomllib.loads(text)
    assert data["project"]["dependencies"] == []
    for heavy in ("torch", "transformers", "tensorflow"):
        assert heavy not in text.lower(), heavy


def test_dashboard_default_host_is_loopback():
    from forge.contracts.config import DashboardConfig
    assert DashboardConfig().host in ("127.0.0.1", "localhost", "::1")


def test_all_forge_modules_import_without_optional_extras():
    """Import every forge module with playwright/psutil/PIL/numpy made unimportable.

    This is the dynamic counterpart of FP001: a missing extra must not break import.
    """
    script = textwrap.dedent(r"""
        import importlib, importlib.abc, pkgutil, sys, json
        BLOCK = {"playwright", "psutil", "PIL", "numpy", "yaml", "requests", "torch"}
        class Blocker(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                if name.split(".")[0] in BLOCK:
                    raise ImportError("blocked by test: " + name)
                return None
        sys.meta_path.insert(0, Blocker())
        import forge
        failed, ok = {}, []
        for m in pkgutil.walk_packages(forge.__path__, "forge."):
            if m.name.endswith("__main__"):
                continue
            try:
                importlib.import_module(m.name); ok.append(m.name)
            except Exception as exc:
                failed[m.name] = "%s: %s" % (type(exc).__name__, exc)
        print(json.dumps({"ok": ok, "failed": failed}))
    """)
    env = {"PYTHONPATH": str(ROOT / "src"), "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", ""),
           "PATH": __import__("os").environ.get("PATH", "")}
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                         timeout=120, env=env, cwd=str(ROOT))
    assert out.returncode == 0, out.stderr[-2000:]
    data = json.loads(out.stdout.strip().splitlines()[-1])
    assert "forge.contracts" in data["ok"]
    assert not data["failed"], data["failed"]


# ----------------------------------------------------------- rule fixtures
POSITIVE = [
    ("FP001", "import psutil\n"),
    ("FP001", "from playwright.sync_api import sync_playwright\n"),
    ("FP001", "import numpy as np\n"),
    ("FP001", "from PIL import Image\n"),
    ("FP001", "import sys\nif sys.platform == 'win32':\n    import psutil\n"),
    ("FP001", "class A:\n    import numpy\n"),
    ("FP002", "import subprocess\nsubprocess.run(['a'], shell=True)\n"),
    ("FP002", "import subprocess\nflag = True\nsubprocess.Popen(['a'], shell=flag)\n"),
    ("FP003", "eval('1+1')\n"),
    ("FP003", "exec(code)\n"),
    ("FP003", "import builtins\nbuiltins.eval(x)\n"),
    ("FP003", "compile(src, 'f', 'exec')\n"),
    ("FP003", "__import__(name)\n"),
    ("FP004", "import os\nos.system('dir')\n"),
    ("FP004", "import os\nos.popen('ls')\n"),
    ("FP004", "from os import system\nsystem('x')\n"),
    ("FP004", "import subprocess\nsubprocess.getoutput('ls')\n"),
    ("FP004", "import os\nos.execv('/bin/sh', ['sh'])\n"),
    ("FP005", "import pickle\npickle.loads(b)\n"),
    ("FP005", "import pickle as p\np.load(f)\n"),
    ("FP005", "from pickle import loads\nloads(b)\n"),
    ("FP005", "import marshal\nmarshal.loads(b)\n"),
    ("FP005", "import shelve\nshelve.open('x')\n"),
    ("FP006", "HOST = '0.0.0.0'\n"),
    ("FP006", "def serve(host='0.0.0.0'):\n    pass\n"),
    ("FP006", "srv = make_server('::', 80)\n"),
    ("FP007", "import subprocess\nsubprocess.run('ls -la')\n"),
    ("FP007", "import subprocess\nsubprocess.check_output(f'git {cmd}')\n"),
    ("FP007", "import subprocess\nsubprocess.Popen('a ' + b)\n"),
    ("FP007", "import subprocess\nsubprocess.call(args='x y')\n"),
    ("FP007", "spawn_limited('python -c 1', limits)\n"),
    ("FP008", "import os\nprint(os.environ)\n"),
    ("FP008", "import os\nprint(dict(os.environ))\n"),
    ("FP008", "import os, logging\nlogging.info('env %s', os.environ)\n"),
    ("FP008", "import os\nlog.debug(os.environ.copy())\n"),
    ("FP008", "import os, json\njson.dumps({**os.environ})\n"),
    ("FP008", "from os import environ\nprint(environ)\n"),
    ("FP009", "KEY = 'AKIAABCDEFGHIJKLMNOP'\n"),
    ("FP009", "api_key = 'sk-abcdefghijklmnopqrstuvwxyz012345'\n"),
    ("FP009", "x = '-----BEGIN RSA PRIVATE KEY-----'\n"),
    ("FP009", "self.password = 'hunter2hunter2'\n"),
    ("FP009", "url = 'http://admin:s3cretpw@host/'\n"),
    ("FP009", "connect(auth_token='abcd1234efgh5678')\n"),
    ("FP010", "import yaml\nyaml.load(s)\n"),
    ("FP010", "import yaml\nyaml.unsafe_load(s)\n"),
    ("FP011", "import tempfile\ntempfile.mktemp()\n"),
    ("FP011", "import ssl\nctx = ssl._create_unverified_context()\n"),
    ("FP011", "requests.get(u, verify=False)\n"),
    ("FP011", "import ssl\nctx.verify_mode = ssl.CERT_NONE\n"),
    ("FP999", "def broken(:\n"),
]

NEGATIVE = [
    "import json, os, sys, sqlite3, ctypes, tomllib\n",
    "from __future__ import annotations\nfrom . import types\nfrom .errors import ForgeError\n",
    "import forge.contracts\nfrom forge.contracts.types import JobRecord\n",
    "def f():\n    import psutil\n    return psutil\n",
    "try:\n    import psutil\nexcept ImportError:\n    psutil = None\n",
    "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from playwright.sync_api import Page\n",
    "import subprocess\nsubprocess.run(['git', 'status'], shell=False, timeout=5)\n",
    "import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', '1'])\n",
    "import subprocess\nargv = ['a', 'b']\nsubprocess.run(argv)\n",
    "page.evaluate('1+1')\nre.compile('x')\nmodel.eval()\n",
    "import os\nv = os.environ.get('FORGE_HOME')\nw = os.environ['PATH']\n",
    "import os\nif 'FORGE_X' in os.environ:\n    pass\n",
    "import os\nprint(os.environ.get('FORGE_HOME'))\n",
    "import os\nenv = dict(os.environ)\nsubprocess.run(['x'], env=env)\n",
    "if host == '0.0.0.0':\n    warn('exposed')\n",
    "if host in ('0.0.0.0', '::'):\n    warn('exposed')\n",
    "HOST = '127.0.0.1'\n",
    "password = os.environ.get('X')\napi_key = ''\ntoken_header = 'X-Forge-Token'\nsecret = '<redacted>'\n",
    "import json\njson.loads(s)\n",
    "def f(s):\n    import yaml\n    return yaml.safe_load(s)\n",
    "import tempfile\ntempfile.mkstemp()\n",
    "import pickle\npickle.dumps(obj)\n",
    "s = 'sk-short'\n",
]


@pytest.mark.parametrize("rule,src", POSITIVE, ids=["%s-%d" % (r, i) for i, (r, _) in enumerate(POSITIVE)])
def test_rule_fires(rule, src):
    assert rule in rules_in(src), "%s did not fire on:\n%s" % (rule, src)


@pytest.mark.parametrize("src", NEGATIVE, ids=[str(i) for i in range(len(NEGATIVE))])
def test_rule_does_not_misfire(src):
    assert rules_in(src) == [], src


def test_every_rule_has_a_positive_fixture():
    covered = {r for r, _ in POSITIVE}
    missing = set(ps.RULES) - covered - {"FP000"}
    assert not missing, missing


def test_suppression_with_reason_is_honoured_and_recorded():
    src = "import os\nos.system('x')  # policy: allow FP004 documented test helper only\n"
    fs = ps.scan_source(src)
    assert [f.rule for f in fs if not f.suppressed] == []
    assert any(f.suppressed and f.reason.startswith("documented") for f in fs)


def test_suppression_without_reason_is_reported():
    src = "import os\nos.system('x')  # policy: allow FP004\n"
    assert "FP000" in rules_in(src)


def test_suppression_of_other_rule_does_not_hide_finding():
    src = "import os\nos.system('x')  # policy: allow FP003 wrong rule id here\n"
    assert "FP004" in rules_in(src)


def test_cli_json_and_exit_codes(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("import subprocess\nsubprocess.run('x', shell=True)\n", encoding="utf-8")
    good = tmp_path / "good.py"
    good.write_text("x = 1\n", encoding="utf-8")
    tool = str(ROOT / "tools" / "policy_scan.py")
    r = subprocess.run([sys.executable, tool, str(bad), "--json"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 1
    data = json.loads(r.stdout)
    assert {f["rule"] for f in data["findings"]} >= {"FP002", "FP007"}
    r = subprocess.run([sys.executable, tool, str(good)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout
    r = subprocess.run([sys.executable, tool, str(tmp_path / "missing")], capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 2
    r = subprocess.run([sys.executable, tool, "--list-rules"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "FP001" in r.stdout
