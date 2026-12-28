# forge.artifacts (A4 GenExec)

A content-addressed store for screenshots, code, logs and reports.

```python
FileArtifactStore(root: str, *, store: Store | None = None, max_bytes: int = 32 * 2**20)  # ArtifactStore
  put_bytes(data, kind, mime="application/octet-stream", meta=None) -> ArtifactRef
  put_file(path, kind, mime=..., meta=None) -> ArtifactRef
  get(id) -> ArtifactRef; read_bytes(id, *, verify=True) -> bytes; path(id) -> str
  uses(id) -> list[dict]          # every use: used_at, kind, mime, meta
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
  with `os.replace`. `put_file` streams in 1 MiB chunks, hashing and
  enforcing the cap as it goes. A failure leaves no partial file and no temp file (tested).
* **Repair** (audit F8). Before a put reuses an existing file it compares the size and then the SHA-256 of the
  file. A damaged file is replaced atomically, so storing the content again repairs it. An intact file is not
  rewritten. The price is one full read of the existing file per duplicate put, at most `max_bytes`, in small
  steps. Nothing is cached, because file times do not reveal every kind of damage.
  On Windows a file that another program has open cannot be replaced: the put waits up to 2 s, accepts the file if
  someone else repaired it meanwhile, and otherwise raises `ArtifactError`. Reads that Windows refuses during a
  replacement are tried again for up to 0.5 s.
* **Cap.** `max_bytes` per artifact; exceeding it raises `ArtifactError`.
* **Index.** With a `Store`, refs go through `store.put_artifact`; otherwise a `<id>.json` sidecar is
  written atomically. The index is last-writer-wins for `kind`/`mime`/`meta`. Content present without an
  index entry is returned with `kind="unknown"`.
* **Uses** (audit F9). Equal content has one id, so equal screenshots of two seeds share one file and one index entry.
  `get` describes the last put, as before. `uses(id)` returns every put, oldest first, with its own metadata, so no seed is
  lost. A `Store` with `list_artifact_uses` keeps them in its own table; the sidecar keeps them under `uses`. With another
  store, or for artifacts from before this change, only the last use is known and its `used_at` is `None`.
* **Integrity.** By default `read_bytes` re-hashes the data and raises `ArtifactError` on mismatch.
* **Errors.** A missing artifact raises `NotFound`; an invalid id or I/O failure raises `ArtifactError`.

## Limitations

* `gc` deletes content and sidecars, but with a `Store` index the rows remain, because the protocol has
  no delete. `gc` also removes stale `.tmp-*` files, so do not run it while writes are in flight.
* Damage is repaired only when the same content is stored again; nothing scans the store for it.
* The list of uses in a sidecar is safe for threads of one store object, not for several processes. `Forge` always uses the
  database, which is safe for both.
* No reference counting; callers decide what to `keep`.

## Tests

`tests/artifacts/test_artifact_store.py` has 28 tests. They cover protocol conformance, dedupe,
size caps (bytes and file), 15 malformed/traversal ids, NotFound, kind/meta validation, corruption
detection, sidecar vs Store index, concurrent puts from 6 threads, no partial file on `os.replace`
failure, and `gc`. `test_artifact_repair.py` covers repair, open files, and concurrent writers and readers in threads and
processes.
