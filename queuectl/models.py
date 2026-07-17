"""Job model and lifecycle states."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict, Optional


class State:
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    DEAD = "dead"

    ALL = (PENDING, PROCESSING, COMPLETED, FAILED, DEAD)
    # States a worker is allowed to claim from. `failed` is retryable and
    # becomes claimable again once its backoff `run_at` has elapsed.
    CLAIMABLE = (PENDING, FAILED)
    TERMINAL = (COMPLETED, DEAD)


@dataclass
class Job:
    id: str
    command: str
    state: str = State.PENDING
    attempts: int = 0
    max_retries: int = 3
    priority: int = 0
    timeout: int = 0
    run_at: str = ""
    created_at: str = ""
    updated_at: str = ""
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    worker_id: Optional[str] = None
    lease_expires_at: Optional[str] = None
    exit_code: Optional[int] = None
    last_error: Optional[str] = None
    duration_ms: Optional[int] = None
    stdout: str = ""
    stderr: str = ""

    @staticmethod
    def from_row(row) -> "Job":
        return Job(**{key: row[key] for key in row.keys()})

    def to_dict(self, include_output: bool = True) -> Dict[str, Any]:
        data = asdict(self)
        if not include_output:
            data.pop("stdout", None)
            data.pop("stderr", None)
        return data

    @property
    def attempts_remaining(self) -> int:
        return max(self.max_retries - self.attempts + 1, 0)
