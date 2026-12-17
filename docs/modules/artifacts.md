# forge.artifacts (A4 GenExec)

A content-addressed store for screenshots, code, logs and reports.

```python
FileArtifactStore(root: str, *, store: Store | None = None, max_bytes: int = 32 * 2**20)  # ArtifactStore
  put_bytes(data, kind, mime="application/octet-stream", meta=None) -> ArtifactRef
  put_file(path, kind, mime=..., meta=None) -> ArtifactRef
  get(id) -> ArtifactRef; read_bytes(id, *, verify=True) -> bytes; path(id) -> str
  exists(id) -> bool; ids() -> iterator; gc(keep: set[str]) -> int
validate_id(id) -> str
```

## Design

* **Id** = sha256 hex of the content. Layout is `root/<id[:2]>/<id>`. Identical content is stored once:
  a second put does not rewrite the file and keeps the original `created_at`.
* **Id validation.** Every id from a caller must match `^[0-9a-f]{64}$` before it is used in a path.
  Anything else raises `ArtifactError`: uppercase, wrong length, `..`, separators, drive letters,
  newlines, non-strings. Traversal is therefore impossible. `kind` must match `[A-Za-z0-9_.-]{1,64}`;
  `meta` must be JSON-serialisable.
* **Atomic writes.** Content goes to a temp file in the destination directory, is fsynced, then moved
  with `os.replace`. On Windows, if the destination is held open by a concurrent reader, an existing
  file of the same size counts as the same content. `put_file` streams in 1 MiB chunks, hashing and
  enforcing the cap as it goes. A failure leaves no partial file and no temp file (tested).
* **Cap.** `max_bytes` per artifact; exceeding it raises `ArtifactError`.
* **Index.** With a `Store`, refs go through `store.put_artifact`; otherwise a `<id>.json` sidecar is
  written atomically. The index is last-writer-wins for `kind`/`mime`/`meta`. Content present without an
  index entry is returned with `kind="unknown"`.
* **Integrity.** By default `read_bytes` re-hashes the data and raises `ArtifactError` on mismatch.
* **Errors.** A missing artifact raises `NotFound`; an invalid id or I/O failure raises `ArtifactError`.

## Limitations

* `gc` deletes content and sidecars, but with a `Store` index the rows remain, because the protocol has
  no delete. `gc` also removes stale `.tmp-*` files, so do not run it while writes are in flight.
* No reference counting; callers decide what to `keep`.

## Tests

`tests/artifacts/test_artifact_store.py` has 28 tests. They cover protocol conformance, dedupe,
size caps (bytes and file), 15 malformed/traversal ids, NotFound, kind/meta validation, corruption
detection, sidecar vs Store index, concurrent puts from 6 threads, no partial file on `os.replace`
failure, and `gc`.
