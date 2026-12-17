"""forge.artifacts — sha256 content-addressed artifact store (A4 GenExec)."""
from ._store import FileArtifactStore, validate_id

__all__ = ["FileArtifactStore", "validate_id"]
