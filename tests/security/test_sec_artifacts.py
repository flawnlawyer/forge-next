"""Artifact store: path traversal, id validation, size caps (FileArtifactStore, INTERFACES.md)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from forge.contracts import errors as E

art = pytest.importorskip("forge.artifacts")
if not hasattr(art, "FileArtifactStore"):
    pytest.skip("forge.artifacts.FileArtifactStore not available yet", allow_module_level=True)

SECRET = "FORGE-QA-ARTIFACT-OUTSIDE-ROOT"


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / "artifacts"
    (tmp_path / "secret.txt").write_text(SECRET, encoding="utf-8")
    store = art.FileArtifactStore(str(root), max_bytes=4096)
    return store, root, tmp_path


def _inside(path: str, root: Path) -> bool:
    p = Path(path).resolve()
    r = root.resolve()
    return p == r or r in p.parents


def _snapshot(base: Path):
    return {p for p in base.rglob("*")}


def test_put_get_roundtrip_content_addressed(setup):
    store, root, _ = setup
    data = b"hello forge"
    ref = store.put_bytes(data, "code", "text/plain")
    assert ref.id == hashlib.sha256(data).hexdigest()
    assert ref.size == len(data)
    assert _inside(ref.path, root)
    assert store.read_bytes(ref.id) == data
    assert _inside(store.path(ref.id), root)
    assert store.get(ref.id).id == ref.id
    again = store.put_bytes(data, "code", "text/plain")
    assert again.id == ref.id  # dedup


TRAVERSAL_IDS = [
    "../secret.txt", "..\\secret.txt", "../../secret.txt", "..", ".", "",
    "/etc/passwd", "C:\\Windows\\win.ini", "C:/Windows/win.ini", "\\\\server\\share\\x",
    "%2e%2e%2fsecret.txt", "..%2fsecret.txt", "a/../../secret.txt", "secret.txt\x00",
    "0" * 64 + "/../../secret.txt", "0" * 63 + "/", "CON", "NUL", "aux.txt",
    "~/secret.txt", "file:///etc/passwd",
]


@pytest.mark.parametrize("bad", TRAVERSAL_IDS)
def test_traversal_ids_are_rejected(setup, bad):
    store, root, _ = setup
    for fn in (store.get, store.read_bytes, store.path):
        try:
            out = fn(bad)
        except E.ForgeError:
            continue
        except Exception as exc:  # pragma: no cover - reported precisely
            pytest.fail("%s(%r) raised non-Forge %s: %s" % (fn.__name__, bad, type(exc).__name__, exc))
        # a non-raising call must at least stay inside the root and never leak the secret
        if isinstance(out, bytes):
            assert SECRET.encode() not in out, "%s(%r) read outside the root" % (fn.__name__, bad)
            pytest.fail("%s(%r) returned data for an invalid id" % (fn.__name__, bad))
        path = out if isinstance(out, str) else getattr(out, "path", "")
        assert _inside(path, root), "%s(%r) -> %s escapes the root" % (fn.__name__, bad, path)
        pytest.fail("%s(%r) accepted an invalid id" % (fn.__name__, bad))


@pytest.mark.parametrize("kind", ["../../evil", "..\\..\\evil", "/abs/evil", "C:\\evil", "a/b", "x\x00y"])
def test_kind_cannot_place_files_outside_root(setup, kind):
    store, root, base = setup
    before = _snapshot(base)
    try:
        ref = store.put_bytes(b"payload-" + kind.encode("unicode_escape"), kind)
    except E.ForgeError:
        ref = None
    created = _snapshot(base) - before
    outside = [p for p in created if not _inside(str(p), root)]
    assert not outside, "files created outside the artifact root: %s" % outside
    if ref is not None:
        assert _inside(ref.path, root)


def test_size_cap_enforced_for_bytes_and_files(setup):
    store, _, base = setup
    with pytest.raises(E.ArtifactError):
        store.put_bytes(b"x" * 4097, "blob")
    big = base / "big.bin"
    big.write_bytes(b"y" * 4097)
    with pytest.raises(E.ArtifactError):
        store.put_file(str(big), "blob")


def test_unknown_but_wellformed_id_is_not_found(setup):
    store, _, _ = setup
    with pytest.raises((E.NotFound, E.ArtifactError)):
        store.read_bytes("a" * 64)


def test_meta_with_bytes_rejected_or_ignored(setup):
    store, _, _ = setup
    try:
        ref = store.put_bytes(b"m", "log", meta={"raw": b"\x00"})
    except (E.ForgeError, TypeError):
        return
    import json
    json.dumps(ref.to_dict())


@pytest.mark.skipif(os.name != "nt", reason="Windows alternate data streams")
@pytest.mark.windows
def test_windows_ads_and_device_names_rejected(setup):
    store, _, _ = setup
    for bad in ("a" * 64 + ":stream", "a" * 64 + "::$DATA", "COM1", "LPT1.txt"):
        with pytest.raises(E.ForgeError):
            store.read_bytes(bad)
