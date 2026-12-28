"""How a job ended, kept until the store has accepted it.

While the database refuses the write, the outcome is held in memory by the ``Runtime`` that ran the job and, for
file stores, in ``<home>/unsaved-jobs/<hash of the job id>.json``. The next recovery applies the file instead of
running the job again. The files hold what the job record would hold; they are deleted once the store has it.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..contracts.types import JobState

log = logging.getLogger("forge.runtime")

FINISH, RETRY, INTERRUPT = "finish", "retry", "interrupt"
FOLDER = "unsaved-jobs"


@dataclass
class Outcome:
    attempt: int
    action: str                                   # FINISH, RETRY (run again if allowed) or INTERRUPT (shutdown)
    state: JobState = JobState.FAILED             # the final state for FINISH
    result: Optional[Dict[str, Any]] = None
    error: Optional[Dict[str, Any]] = None
    # bookkeeping, not written to the file
    since: float = field(default_factory=time.monotonic)
    failures: int = 0
    problem: str = ""                             # why the last write failed
    replaced: bool = False                        # the store can never accept the original outcome
    given_up: bool = False                        # nobody is retrying: the runtime was stopped

    @property
    def label(self) -> str:
        return self.state.value if self.action == FINISH else self.action


class OutcomeFiles:
    """The files of one home; ``folder=None`` (in-memory store) keeps nothing."""

    def __init__(self, folder: Optional[Path]) -> None:
        self.folder = folder

    def _path(self, job_id: str) -> Path:
        assert self.folder is not None
        # job ids are chosen by callers, so they are not used as file names
        return self.folder / (hashlib.sha256(job_id.encode("utf-8", "surrogatepass")).hexdigest() + ".json")

    def write(self, job_id: str, o: Outcome) -> bool:
        if self.folder is None:
            return False
        path = self._path(job_id)
        tmp = path.with_suffix(".tmp")
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"job_id": job_id, "attempt": o.attempt, "action": o.action, "state": o.state.value,
                           "result": o.result, "error": o.error}, fh, allow_nan=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            return True
        except (OSError, TypeError, ValueError):
            log.warning("runtime: could not write %s", path, exc_info=True)
            return False

    def remove(self, job_id: str) -> None:
        if self.folder is None:
            return
        try:
            self._path(job_id).unlink(missing_ok=True)
        except OSError:                           # harmless: a file that no longer fits its job is ignored
            log.warning("runtime: could not delete the saved outcome of job %s", job_id, exc_info=True)

    def load(self) -> List[Tuple[str, Outcome]]:
        """Readable outcomes. A damaged file is renamed to ``*.damaged`` and its job is recovered as usual."""
        out: List[Tuple[str, Outcome]] = []
        if self.folder is None or not self.folder.is_dir():
            return out
        for path in sorted(self.folder.glob("*.json")):
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
                if d["action"] not in (FINISH, RETRY, INTERRUPT):
                    raise ValueError("unknown action")
                o = Outcome(attempt=int(d["attempt"]), action=d["action"], state=JobState(d["state"]))
                for key in ("result", "error"):
                    if d[key] is not None and not isinstance(d[key], dict):
                        raise ValueError("%s is not an object" % key)
                    setattr(o, key, d[key])
                if o.action == FINISH and not o.state.terminal:
                    raise ValueError("%s is not a final state" % o.state.value)
                job_id = d["job_id"]
                if path != self._path(job_id):
                    raise ValueError("the file name does not belong to the job")
                out.append((job_id, o))
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                log.warning("runtime: ignoring the damaged outcome file %s (%s)", path, exc)
                try:
                    os.replace(path, path.with_suffix(".damaged"))
                except OSError:
                    pass
        return out
