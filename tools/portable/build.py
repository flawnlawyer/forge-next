"""Builds the portable test kit for Windows x64 from the committed state of this repository.

    py -3.13 tools/portable/build.py --out D:/FORGE-Portable

Needs the internet once (python.org, PyPI, Playwright); downloads are kept in --cache. Python and all packages are checked against
the hashes below and in requirements.txt. The kit then needs no internet.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PY_VERSION = "3.13.7"
PY_URL = "https://www.python.org/ftp/python/%s/python-%s-embed-amd64.zip" % (PY_VERSION, PY_VERSION)
PY_SHA256 = "f6cca216a359be84797cabb54149ce5e062afb16cc7567eb7fc51cacb2d86b65"
PTH = "python313.zip\r\n.\r\n..\\site\r\n..\\app\\src\r\n"          # the only folders this Python imports from


def git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True, timeout=120).stdout


def fetch_python(cache: Path) -> Path:
    target = cache / PY_URL.rsplit("/", 1)[1]
    if not target.is_file():
        with urllib.request.urlopen(PY_URL, timeout=60) as r:
            target.write_bytes(r.read())
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    if digest != PY_SHA256:
        raise SystemExit("%s has the wrong hash: %s" % (target, digest))
    return target


def build(out: Path, cache: Path) -> Path:
    if git("status", "--porcelain").strip():
        raise SystemExit("commit your changes first: the kit contains the committed state and names its commit")
    if (out / "kit.zip").exists():
        raise SystemExit("%s already holds a kit" % out)
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="forge-kit-") as tmp:
        kit = Path(tmp)
        with zipfile.ZipFile(fetch_python(cache)) as z:
            z.extractall(kit / "python")
        (kit / "python" / "python313._pth").write_bytes(PTH.encode())
        wheels = cache / "wheels"
        req = str(HERE / "requirements.txt")
        pip = [sys.executable, "-m", "pip", "--disable-pip-version-check"]
        target = ["--platform", "win_amd64", "--python-version", "3.13", "--only-binary=:all:", "--no-deps", "--require-hashes", "-q", "-r", req]
        subprocess.run(pip + ["download", "-d", str(wheels)] + target, check=True, timeout=900)
        subprocess.run(pip + ["install", "--no-index", "--find-links", str(wheels), "--no-compile", "--target", str(kit / "site")] + target,
                       check=True, timeout=900)
        with tarfile.open(fileobj=io.BytesIO(git("archive", "HEAD"))) as t:
            t.extractall(kit / "app", filter="data")
        # Not signed, and refused by Smart App Control on a tested computer. FORGE's plain Python version takes its place.
        shutil.copyfile(kit / "app/src/forge/sandbox/_fibers.py", kit / "site" / "greenlet.py")
        shutil.rmtree(kit / "site" / "bin", ignore_errors=True)         # unsigned start programs that nothing here uses
        listed = json.loads((kit / "site/playwright/driver/package/browsers.json").read_text(encoding="utf-8"))["browsers"]
        shell = next(b for b in listed if b["name"] == "chromium-headless-shell")
        folder = "chromium_headless_shell-" + shell["revision"]
        env = dict(os.environ, PLAYWRIGHT_BROWSERS_PATH=str(cache / "browsers"), PYTHONPATH=str(kit / "site"))
        subprocess.run([str(kit / "site/playwright/driver/node.exe"), str(kit / "site/playwright/driver/package/cli.js"),
                        "install", "--only-shell", "chromium"], check=True, timeout=1800, env=env)
        shutil.copytree(cache / "browsers" / folder, kit / "browsers" / folder)
        shutil.copyfile(HERE / "runner.py", kit / "runner.py")
        info = {"forge": subprocess.run([str(kit / "python/python.exe"), "-B", "-c", "import forge; print(forge.__version__)"], check=True,
                                        capture_output=True, text=True, timeout=60).stdout.strip(),
                "commit": git("rev-parse", "HEAD").decode().strip(), "python": PY_VERSION, "browser": shell["browserVersion"]}
        (kit / "kit.json").write_text(json.dumps(info), encoding="utf-8")
        out.mkdir(parents=True, exist_ok=True)
        part = out / "kit.zip.part"
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for f in sorted(kit.rglob("*")):
                if f.is_file() and "__pycache__" not in f.parts:
                    z.write(f, f.relative_to(kit).as_posix())
        part.replace(out / "kit.zip")
    for name in ("RUN-FORGE-TEST.cmd", "README.txt"):                   # CRLF: cmd.exe misreads labels in files with LF
        text = (HERE / name).read_text(encoding="utf-8")
        (out / name).write_bytes(text.replace("\n", "\r\n").encode("ascii"))
    return out / "kit.zip"


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--cache", type=Path, default=ROOT / "build" / "portable-cache")
    a = ap.parse_args()
    made = build(a.out, a.cache)
    print("%s, %.0f MB, sha256 %s" % (made, made.stat().st_size / 1e6, hashlib.sha256(made.read_bytes()).hexdigest()))
