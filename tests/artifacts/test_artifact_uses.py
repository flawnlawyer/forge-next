"""Identical content is stored once, but every use of it stays on record (audit F9)."""
import json
import threading
from pathlib import Path

import pytest

from forge.artifacts import FileArtifactStore
from forge.contracts.errors import ArtifactError, NotFound
from forge.contracts.types import ArtifactRef
from forge.storage import SQLiteStore


@pytest.fixture(params=["store", "sidecar"])
def make(request, tmp_path):
    opened = []

    def f():
        if request.param == "sidecar":
            return FileArtifactStore(str(tmp_path / "art"))
        opened.append(SQLiteStore(str(tmp_path / "f.db")))
        return FileArtifactStore(str(tmp_path / "art"), store=opened[-1])
    yield f
    for s in opened:
        s.close()


def test_every_seed_is_kept(make):
    art = make()
    for seed in (1, 2, 2):
        ref = art.put_bytes(b"png", "screenshot", "image/png", meta={"seed": seed})
    art.put_bytes(b"other", "screenshot", meta={"seed": 9})
    art = make()                                             # from disk
    uses = art.uses(ref.id)
    assert [u["meta"]["seed"] for u in uses] == [1, 2, 2]
    assert {(u["kind"], u["mime"]) for u in uses} == {("screenshot", "image/png")}
    assert [u["used_at"] for u in uses] == sorted(u["used_at"] for u in uses)
    got = art.get(ref.id)                                    # readers of the index see what they always saw
    assert got.meta == {"seed": 2} and got.created_at == ref.created_at
    assert len(list(art.ids())) == 2


def test_unknown_and_invalid_ids(make):
    with pytest.raises(NotFound):
        make().uses("0" * 64)
    with pytest.raises(ArtifactError):
        make().uses("../x")


def test_concurrent_uses_are_all_kept(make):
    art, errors = make(), []

    def put(i):
        try:
            for n in range(10):
                art.put_bytes(b"same", "screenshot", meta={"seed": i * 100 + n})
        except Exception as exc:
            errors.append(exc)
    ts = [threading.Thread(target=put, args=(i,)) for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert not errors
    sha = next(iter(art.ids()))
    assert sorted(u["meta"]["seed"] for u in art.uses(sha)) == sorted(i * 100 + n for i in range(4) for n in range(10))


def test_sidecar_written_by_an_older_version(tmp_path):
    art = FileArtifactStore(str(tmp_path / "art"))
    ref = art.put_bytes(b"png", "screenshot", meta={"seed": 1})
    Path(ref.path + ".json").write_text(json.dumps(ref.to_dict()), encoding="utf-8")
    assert [(u["meta"], u["used_at"]) for u in art.uses(ref.id)] == [({"seed": 1}, None)]
    art.put_bytes(b"png", "screenshot", meta={"seed": 2})
    assert [u["meta"]["seed"] for u in art.uses(ref.id)] == [1, 2]
    assert ArtifactRef.from_dict(json.loads(Path(ref.path + ".json").read_text(encoding="utf-8"))).meta == {"seed": 2}


def test_index_without_support_for_uses_still_works(tmp_path):
    class Minimal:
        refs = {}

        def put_artifact(self, ref):
            self.refs[ref.id] = ref

        def get_artifact(self, artifact_id):
            if artifact_id not in self.refs:
                raise NotFound(artifact_id)
            return self.refs[artifact_id]
    art = FileArtifactStore(str(tmp_path / "art"), store=Minimal())
    art.put_bytes(b"png", "screenshot", meta={"seed": 1})
    ref = art.put_bytes(b"png", "screenshot", meta={"seed": 2})
    assert [(u["meta"], u["used_at"]) for u in art.uses(ref.id)] == [({"seed": 2}, None)]


def test_uses_survive_the_removal_of_the_content(tmp_path):
    with SQLiteStore(":memory:") as s:
        art = FileArtifactStore(str(tmp_path / "art"), store=s)
        ref = art.put_bytes(b"png", "screenshot", meta={"seed": 1})
        assert art.gc(set()) == 1
        assert [u["meta"]["seed"] for u in art.uses(ref.id)] == [1]
