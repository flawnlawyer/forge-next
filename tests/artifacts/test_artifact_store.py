import hashlib
import json
import os
import threading
from pathlib import Path

import pytest

from forge.artifacts import FileArtifactStore, validate_id
from forge.contracts.errors import ArtifactError, NotFound
from forge.contracts.protocols import ArtifactStore
from forge.contracts.types import ArtifactRef


class MemIndex:
    """Minimal Store stand-in: only the artifact index methods."""

    def __init__(self):
        self.refs = {}

    def put_artifact(self, ref):
        self.refs[ref.id] = ArtifactRef.from_dict(ref.to_dict())

    def get_artifact(self, artifact_id):
        try:
            return ArtifactRef.from_dict(self.refs[artifact_id].to_dict())
        except KeyError:
            raise NotFound("missing") from None


@pytest.fixture
def store(tmp_path):
    return FileArtifactStore(str(tmp_path / "art"), max_bytes=1024)


def test_protocol_and_content_addressing(store):
    assert isinstance(store, ArtifactStore)
    data = b"hello forge"
    ref = store.put_bytes(data, "log", "text/plain", meta={"a": 1})
    sha = hashlib.sha256(data).hexdigest()
    assert ref.id == sha and ref.size == len(data) and ref.kind == "log" and ref.mime == "text/plain"
    p = Path(ref.path)
    assert p == Path(store.root) / sha[:2] / sha
    assert p.read_bytes() == data
    assert store.read_bytes(sha) == data
    assert store.path(sha) == str(p)
    got = store.get(sha)
    assert got.kind == "log" and got.meta == {"a": 1} and got.size == len(data)


def test_dedupe_keeps_single_file_and_created_at(store):
    r1 = store.put_bytes(b"x" * 10, "code")
    mtime = os.stat(r1.path).st_mtime_ns
    r2 = store.put_bytes(b"x" * 10, "code")
    assert r1.id == r2.id and r1.created_at == r2.created_at
    assert os.stat(r1.path).st_mtime_ns == mtime  # not rewritten
    files = [f for f in Path(store.root).rglob("*") if f.is_file() and not f.name.endswith(".json")]
    assert len(files) == 1


def test_size_cap(store):
    store.put_bytes(b"a" * 1024, "blob")
    with pytest.raises(ArtifactError):
        store.put_bytes(b"a" * 1025, "blob")


def test_put_file_and_cap(store, tmp_path):
    src = tmp_path / "in.bin"
    src.write_bytes(b"0123456789")
    ref = store.put_file(str(src), "blob")
    assert ref.id == hashlib.sha256(b"0123456789").hexdigest()
    assert store.read_bytes(ref.id) == b"0123456789"
    big = tmp_path / "big.bin"
    big.write_bytes(b"z" * 5000)
    with pytest.raises(ArtifactError):
        store.put_file(str(big), "blob")
    # no temp files left behind
    assert not list(Path(store.root).rglob(".tmp-*"))
    with pytest.raises(ArtifactError):
        store.put_file(str(tmp_path / "nope"), "blob")


@pytest.mark.parametrize("bad", [
    "", "../" * 10 + "etc/passwd", "..", "a" * 63, "a" * 65, "A" * 64, "g" * 64,
    "../../" + "a" * 58, "ab/" + "c" * 61, "ab\\" + "c" * 61, None, 123, "a" * 63 + "\n",
    "C:" + "a" * 62, "/" + "a" * 63,
])
def test_id_validation_rejects(store, bad):
    for fn in (store.get, store.read_bytes, store.path):
        with pytest.raises(ArtifactError):
            fn(bad)
    with pytest.raises(ArtifactError):
        validate_id(bad)


def test_missing_is_notfound(store):
    with pytest.raises(NotFound):
        store.get("0" * 64)
    with pytest.raises(NotFound):
        store.read_bytes("0" * 64)
    with pytest.raises(NotFound):
        store.path("0" * 64)


def test_kind_and_meta_validation(store):
    with pytest.raises(ArtifactError):
        store.put_bytes(b"x", "../evil")
    with pytest.raises(ArtifactError):
        store.put_bytes(b"x", "ok", meta={"o": object()})
    with pytest.raises(ArtifactError):
        store.put_bytes("not bytes", "ok")


def test_corruption_detected(store):
    ref = store.put_bytes(b"payload", "blob")
    Path(ref.path).write_bytes(b"tampered")
    with pytest.raises(ArtifactError):
        store.read_bytes(ref.id)
    assert store.read_bytes(ref.id, verify=False) == b"tampered"


def test_sidecar_index_and_store_index(tmp_path):
    fs = FileArtifactStore(str(tmp_path / "a"))
    ref = fs.put_bytes(b"png", "screenshot", "image/png")
    side = Path(ref.path + ".json")
    assert json.loads(side.read_text())["kind"] == "screenshot"

    idx = MemIndex()
    fs2 = FileArtifactStore(str(tmp_path / "b"), store=idx)
    ref2 = fs2.put_bytes(b"png", "screenshot", "image/png")
    assert ref2.id in idx.refs and not Path(ref2.path + ".json").exists()
    assert fs2.get(ref2.id).mime == "image/png"
    # a fresh instance over the same root and index sees the ref
    fs3 = FileArtifactStore(str(tmp_path / "b"), store=idx)
    assert fs3.get(ref2.id).kind == "screenshot"


def test_unindexed_content_get(tmp_path):
    fs = FileArtifactStore(str(tmp_path / "a"))
    ref = fs.put_bytes(b"q", "blob")
    os.unlink(ref.path + ".json")
    assert fs.get(ref.id).kind == "unknown"


def test_concurrent_puts_same_content(store):
    errors = []

    def worker(i):
        try:
            for _ in range(20):
                store.put_bytes(b"same-content", "blob")
                store.put_bytes(b"own-%d" % i, "blob")
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert not errors
    assert len(list(store.ids())) == 7
    assert not list(Path(store.root).rglob(".tmp-*"))


def test_atomic_write_failure_leaves_no_partial(store, monkeypatch):
    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(ArtifactError):
        store.put_bytes(b"partial?", "blob")
    monkeypatch.undo()
    sha = hashlib.sha256(b"partial?").hexdigest()
    assert not store.exists(sha)
    assert not list(Path(store.root).rglob(".tmp-*"))


def test_gc(store):
    a = store.put_bytes(b"keep", "blob")
    b = store.put_bytes(b"drop", "blob")
    (Path(store.root) / ".tmp-stale").write_bytes(b"x")
    assert store.gc({a.id}) == 1
    assert store.exists(a.id) and not store.exists(b.id)
    assert not Path(b.path + ".json").exists()
    assert not (Path(store.root) / ".tmp-stale").exists()


def test_bad_constructor(tmp_path):
    with pytest.raises(ArtifactError):
        FileArtifactStore("")
    with pytest.raises(ArtifactError):
        FileArtifactStore(str(tmp_path), max_bytes=0)
