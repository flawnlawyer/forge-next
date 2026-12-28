"""Storing the correct content again repairs a damaged file (audit F8)."""
import hashlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from forge.artifacts import FileArtifactStore
from forge.artifacts import _store as impl
from forge.contracts.errors import ArtifactError

SRC = str(Path(impl.__file__).resolve().parents[2])


@pytest.fixture
def store(tmp_path):
    return FileArtifactStore(str(tmp_path / "art"))


def no_temp_files(store):
    return not list(Path(store.root).rglob(".tmp-*"))


def put_with(how, store, tmp_path, data):
    if how == "bytes":
        return store.put_bytes(data, "blob")
    src = tmp_path / "src.bin"
    src.write_bytes(data)
    return store.put_file(str(src), "blob")


@pytest.mark.parametrize("how", ["bytes", "file"])
@pytest.mark.parametrize("damage", [b"payloaX", b"pay", b"", b"payload and more"])
def test_storing_again_repairs_the_file(store, tmp_path, how, damage):
    ref = store.put_bytes(b"payload", "blob")
    Path(ref.path).write_bytes(damage)
    with pytest.raises(ArtifactError):
        store.read_bytes(ref.id)
    assert put_with(how, store, tmp_path, b"payload").id == ref.id
    assert store.read_bytes(ref.id) == b"payload" and no_temp_files(store)


@pytest.mark.parametrize("how", ["bytes", "file"])
def test_intact_file_is_not_rewritten(store, tmp_path, how):
    ref = store.put_bytes(b"payload", "blob")
    os.utime(ref.path, ns=(10 ** 18, 10 ** 18))
    put_with(how, store, tmp_path, b"payload")
    assert os.stat(ref.path).st_mtime_ns == 10 ** 18 and no_temp_files(store)


def refuse_replace(monkeypatch, content_id, times):
    """os.replace fails like on Windows while another program has the destination open."""
    real, left = os.replace, [times]

    def replace(src, dst):
        if Path(dst).name == content_id and left[0]:
            left[0] -= 1
            raise PermissionError(13, "in use")
        return real(src, dst)
    monkeypatch.setattr(os, "replace", replace)


def test_repair_waits_for_a_reader(store, monkeypatch):
    ref = store.put_bytes(b"payload", "blob")
    Path(ref.path).write_bytes(b"payloaX")
    refuse_replace(monkeypatch, ref.id, 3)
    store.put_bytes(b"payload", "blob")
    assert store.read_bytes(ref.id) == b"payload"


def test_repair_that_is_never_possible_is_an_error_and_not_a_success(store, monkeypatch):
    ref = store.put_bytes(b"payload", "blob")
    Path(ref.path).write_bytes(b"payloaX")
    monkeypatch.setattr(impl, "_REPLACE_WAIT_S", 0.1)
    refuse_replace(monkeypatch, ref.id, -1)
    with pytest.raises(ArtifactError):
        store.put_bytes(b"payload", "blob")
    assert no_temp_files(store)


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to replace an open file")
def test_real_open_handle_on_windows(store):
    ref = store.put_bytes(b"payload", "blob")
    Path(ref.path).write_bytes(b"payloaX")
    fh = open(ref.path, "rb")
    threading.Timer(0.3, fh.close).start()
    store.put_bytes(b"payload", "blob")
    assert store.read_bytes(ref.id) == b"payload"


def test_concurrent_damage_repair_and_reads(store):
    """Writers keep damaging and repairing one file. A reader gets the right bytes or an error, never wrong bytes,
    and the last put wins."""
    data = os.urandom(200_000)
    bad = bytes([data[0] ^ 1]) + data[1:]
    ref = store.put_bytes(data, "blob")
    stop, unexpected, good = threading.Event(), [], [0]

    def damage():
        while not stop.is_set():
            try:
                Path(ref.path).write_bytes(bad)
            except OSError:
                pass
            time.sleep(0.05)

    def write():
        while not stop.is_set():
            try:
                store.put_bytes(data, "blob")
            except Exception as exc:
                unexpected.append(exc)

    def read():
        while not stop.is_set():
            try:
                if store.read_bytes(ref.id) != data:
                    unexpected.append(AssertionError("wrong bytes"))
                good[0] += 1
            except ArtifactError:
                pass
            except Exception as exc:
                unexpected.append(exc)
    ts = [threading.Thread(target=f) for f in (damage, write, write, read, read)]
    for t in ts:
        t.start()
    time.sleep(0.5)
    stop.set()
    for t in ts:
        t.join(30)
    assert not unexpected and good[0]
    store.put_bytes(data, "blob")
    assert store.read_bytes(ref.id) == data and no_temp_files(store)


def test_two_processes_repair_the_same_file(store):
    data = b"z" * 100_000
    ref = store.put_bytes(data, "blob")
    code = ("import sys; from forge.artifacts import FileArtifactStore; s = FileArtifactStore(sys.argv[1])\n"
            "for _ in range(40):\n"
            "    s.put_bytes(b'z' * 100000, 'blob')\n")
    env = dict(os.environ, PYTHONPATH=SRC)
    procs = [subprocess.Popen([sys.executable, "-c", code, store.root], env=env, stderr=subprocess.PIPE, text=True)
             for _ in range(2)]
    Path(ref.path).write_bytes(b"y" * 100_000)
    for p in procs:
        _, err = p.communicate(timeout=60)
        assert p.returncode == 0, err[-2000:]
    assert hashlib.sha256(store.read_bytes(ref.id)).hexdigest() == ref.id and no_temp_files(store)
