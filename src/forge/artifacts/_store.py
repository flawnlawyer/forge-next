"""Content-addressed artifact store on the local filesystem.

Layout::

    <root>/<sha[:2]>/<sha>          content (immutable once written)
    <root>/<sha[:2]>/<sha>.json     ref sidecar (only when no Store is given)

Artifact ids are the lowercase sha256 hex digest of the content. Every id that enters
this module from outside is validated against ``^[0-9a-f]{64}$`` before it is used to
build a path, so ids can never traverse out of the root.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Set

from forge.contracts.errors import ArtifactError, ForgeError, NotFound
from forge.contracts.types import ArtifactRef, now

_ID_RE = re.compile(r"[0-9a-f]{64}")
_KIND_RE = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
_TMP_PREFIX = ".tmp-"
_CHUNK = 1024 * 1024
DEFAULT_MAX_BYTES = 32 * 2 ** 20
_REPLACE_WAIT_S = 2.0    # Windows: how long to wait for other programs to close a file that must be replaced
_READ_WAIT_S = 0.5


def validate_id(artifact_id: Any) -> str:
    """Return ``artifact_id`` if it is a 64-char lowercase sha256 hex string, else raise."""
    if not isinstance(artifact_id, str) or _ID_RE.fullmatch(artifact_id) is None:
        shown = artifact_id[:80] if isinstance(artifact_id, str) else type(artifact_id).__name__
        raise ArtifactError("invalid artifact id (expected 64 lowercase hex chars)",
                            details={"id": shown})
    return artifact_id


def _validate_kind(kind: Any) -> str:
    if not isinstance(kind, str) or _KIND_RE.fullmatch(kind) is None:
        raise ArtifactError("invalid artifact kind (1-64 chars of [A-Za-z0-9_.-])",
                            details={"kind": str(kind)[:80]})
    return kind


def _json_meta(meta: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    out = dict(meta or {})
    try:
        json.dumps(out)
    except (TypeError, ValueError) as exc:
        raise ArtifactError("artifact meta must be JSON-serialisable") from exc
    return out


def _use(ref: ArtifactRef, used_at: Optional[float]) -> Dict[str, Any]:
    return {"used_at": used_at, "kind": ref.kind, "mime": ref.mime, "meta": dict(ref.meta)}


class FileArtifactStore:
    """Implements :class:`forge.contracts.protocols.ArtifactStore`.

    Thread-safe. Writes are atomic (temp file in the destination directory, fsync, then
    ``os.replace``); identical content is stored once, and a damaged file is replaced when
    its content is stored again. ``max_bytes`` caps a single artifact. When ``store`` (a contracts ``Store``) is given, refs are indexed with
    ``store.put_artifact``; otherwise a JSON sidecar next to the content is used.
    """

    def __init__(self, root: str, *, store: Any = None, max_bytes: int = DEFAULT_MAX_BYTES) -> None:
        if not root:
            raise ArtifactError("artifact root must be a non-empty path")
        if not isinstance(max_bytes, int) or max_bytes <= 0:
            raise ArtifactError("max_bytes must be a positive int")
        self._root = Path(root).expanduser().resolve()
        try:
            self._root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ArtifactError("cannot create artifact root", details={"root": str(self._root)}) from exc
        self.root = str(self._root)
        self.max_bytes = max_bytes
        self._store = store
        self._lock = threading.RLock()

    # ------------------------------------------------------------- paths
    def _content_path(self, artifact_id: str) -> Path:
        validate_id(artifact_id)
        return self._root / artifact_id[:2] / artifact_id

    def _sidecar_path(self, artifact_id: str) -> Path:
        validate_id(artifact_id)
        return self._root / artifact_id[:2] / (artifact_id + ".json")

    # ------------------------------------------------------------- writes
    def put_bytes(self, data: bytes, kind: str, mime: str = "application/octet-stream",
                  meta: Optional[Mapping[str, Any]] = None) -> ArtifactRef:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise ArtifactError("put_bytes requires bytes", details={"type": type(data).__name__})
        data = bytes(data)
        _validate_kind(kind)
        meta_d = _json_meta(meta)
        if len(data) > self.max_bytes:
            raise ArtifactError("artifact exceeds size cap",
                                details={"size": len(data), "max_bytes": self.max_bytes})
        digest = hashlib.sha256(data).hexdigest()
        dest = self._content_path(digest)
        if not self._matches(dest, len(data), digest):
            self._atomic_write(dest, data, digest)
        return self._index(digest, kind, str(mime), len(data), meta_d)

    def put_file(self, path: str, kind: str, mime: str = "application/octet-stream",
                 meta: Optional[Mapping[str, Any]] = None) -> ArtifactRef:
        _validate_kind(kind)
        meta_d = _json_meta(meta)
        src = Path(path)
        if not src.is_file():
            raise ArtifactError("put_file source is not a regular file", details={"path": str(src)})
        shard_tmp_dir = self._root
        hasher = hashlib.sha256()
        size = 0
        fd, tmp_name = tempfile.mkstemp(prefix=_TMP_PREFIX, dir=str(shard_tmp_dir))
        try:
            with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
                while True:
                    chunk = inp.read(_CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise ArtifactError("artifact exceeds size cap",
                                            details={"size_at_least": size, "max_bytes": self.max_bytes})
                    hasher.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            digest = hasher.hexdigest()
            dest = self._content_path(digest)
            if self._matches(dest, size, digest):
                os.unlink(tmp_name)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                self._replace(tmp_name, dest, size, digest)
            tmp_name = ""
        except OSError as exc:
            raise ArtifactError("failed to store file artifact", details={"path": str(src)}) from exc
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        return self._index(digest, kind, str(mime), size, meta_d)

    def _matches(self, dest: Path, size: int, digest: str) -> bool:
        """Is this content already there, undamaged? Reads the whole file if the size is right."""
        try:
            if not dest.is_file() or dest.stat().st_size != size:
                return False
            with open(dest, "rb") as fh:
                return hashlib.file_digest(fh, "sha256").hexdigest() == digest
        except OSError:
            return False

    def _atomic_write(self, dest: Path, data: bytes, digest: str) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=_TMP_PREFIX, dir=str(dest.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            self._replace(tmp_name, dest, len(data), digest)
            tmp_name = ""
        except OSError as exc:
            raise ArtifactError("failed to write artifact", details={"path": str(dest)}) from exc
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def _replace(self, tmp_name: str, dest: Path, size: int, digest: str) -> None:
        deadline = time.monotonic() + _REPLACE_WAIT_S
        while True:
            try:
                os.replace(tmp_name, dest)
                return
            except PermissionError:
                # Windows: a reader, or another writer, has the destination open. If the same content has
                # arrived there meanwhile, all is well. Otherwise the file must not be left as it is.
                if self._matches(dest, size, digest):
                    os.unlink(tmp_name)
                    return
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    # ------------------------------------------------------------- index
    def _index(self, digest: str, kind: str, mime: str, size: int, meta: Dict[str, Any]) -> ArtifactRef:
        with self._lock:
            created = now()
            existing = self._lookup(digest)
            if existing is not None:
                created = existing.created_at
            ref = ArtifactRef(id=digest, kind=kind, mime=mime, size=size,
                              path=str(self._content_path(digest)), created_at=created, meta=meta)
            if self._store is not None:
                try:
                    self._store.put_artifact(ref)
                except ForgeError:
                    raise
                except Exception as exc:
                    raise ArtifactError("artifact index write failed") from exc
            else:
                uses = self._sidecar_uses(digest) + [_use(ref, now())]
                payload = json.dumps(dict(ref.to_dict(), uses=uses), sort_keys=True).encode("utf-8")
                self._atomic_write(self._sidecar_path(digest), payload, hashlib.sha256(payload).hexdigest())
            return ref

    def _sidecar(self, artifact_id: str) -> Optional[Dict[str, Any]]:
        try:
            data = json.loads(self._sidecar_path(artifact_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("id") == artifact_id else None

    def _sidecar_uses(self, artifact_id: str) -> List[Dict[str, Any]]:
        data = self._sidecar(artifact_id)
        if data is None:
            return []
        uses = data.get("uses")
        # an older version kept only the last use
        return list(uses) if isinstance(uses, list) else [_use(ArtifactRef.from_dict(data), None)]

    def _lookup(self, artifact_id: str) -> Optional[ArtifactRef]:
        if self._store is not None:
            try:
                ref = self._store.get_artifact(artifact_id)
            except NotFound:
                return None
            except ForgeError:
                return None
            ref.path = str(self._content_path(artifact_id))
            return ref
        data = self._sidecar(artifact_id)
        if data is None:
            return None
        ref = ArtifactRef.from_dict(data)
        ref.path = str(self._content_path(artifact_id))
        return ref

    # ------------------------------------------------------------- reads
    def get(self, artifact_id: str) -> ArtifactRef:
        content = self._content_path(artifact_id)
        ref = self._lookup(artifact_id)
        if not content.is_file():
            raise NotFound("artifact not found", details={"id": artifact_id})
        if ref is None:  # content present but not indexed (e.g. index lost)
            ref = ArtifactRef(id=artifact_id, kind="unknown", size=content.stat().st_size,
                              path=str(content))
        return ref

    def uses(self, artifact_id: str) -> List[Dict[str, Any]]:
        """Every use of this content, oldest first: ``{"used_at", "kind", "mime", "meta"}``.

        ``get`` describes only the last one. ``used_at`` is None where an index from before uses were recorded, or
        one that cannot record them, knows only the last use. Uses in a ``Store`` outlive the content after ``gc``.
        """
        validate_id(artifact_id)
        if self._store is None:
            found = self._sidecar_uses(artifact_id)
        elif hasattr(self._store, "list_artifact_uses"):
            found = self._store.list_artifact_uses(artifact_id)
        else:
            found = []
        return found or [_use(self.get(artifact_id), None)]

    def read_bytes(self, artifact_id: str, *, verify: bool = True) -> bytes:
        content = self._content_path(artifact_id)
        deadline = time.monotonic() + _READ_WAIT_S
        while True:
            try:
                data = content.read_bytes()
                break
            except FileNotFoundError:
                raise NotFound("artifact not found", details={"id": artifact_id}) from None
            except OSError as exc:
                # Windows refuses access for a moment while the file is being replaced
                if isinstance(exc, PermissionError) and content.is_file() and time.monotonic() < deadline:
                    time.sleep(0.01)
                    continue
                raise ArtifactError("cannot read artifact", details={"id": artifact_id}) from exc
        if verify and hashlib.sha256(data).hexdigest() != artifact_id:
            raise ArtifactError("artifact content does not match its id (corrupted)",
                                details={"id": artifact_id})
        return data

    def path(self, artifact_id: str) -> str:
        content = self._content_path(artifact_id)
        if not content.is_file():
            raise NotFound("artifact not found", details={"id": artifact_id})
        return str(content)

    def exists(self, artifact_id: str) -> bool:
        try:
            return self._content_path(artifact_id).is_file()
        except ArtifactError:
            return False

    def ids(self) -> Iterator[str]:
        """Iterate ids of all stored content files."""
        for shard in sorted(self._root.iterdir()) if self._root.is_dir() else ():
            if not shard.is_dir() or len(shard.name) != 2:
                continue
            for f in sorted(shard.iterdir()):
                if _ID_RE.fullmatch(f.name) and f.name[:2] == shard.name:
                    yield f.name

    def gc(self, keep: Set[str]) -> int:
        """Delete content (and sidecars) whose id is not in ``keep``, plus stale temp files.

        Returns the number of artifacts removed. With a ``Store`` index, index rows are not
        removed (the Store protocol has no delete); ``get`` then raises NotFound for them.
        """
        keep = set(keep)
        removed = 0
        with self._lock:
            for artifact_id in list(self.ids()):
                if artifact_id in keep:
                    continue
                for p in (self._content_path(artifact_id), self._sidecar_path(artifact_id)):
                    try:
                        p.unlink()
                    except FileNotFoundError:
                        pass
                    except OSError:
                        continue
                removed += 1
            for tmp in self._root.rglob(_TMP_PREFIX + "*"):
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return removed

    def __repr__(self) -> str:  # pragma: no cover
        return "FileArtifactStore(%r)" % self.root
