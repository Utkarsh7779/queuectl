"""Core exception -> HTTP status mapping.

`cli.py` turns core exceptions into exit codes; this turns the same exceptions
into status codes. Same boundary, different rendering. There is deliberately no
parallel exception taxonomy: the core's errors are the contract.
"""

from __future__ import annotations

from queuectl.config import UnknownSettingError
from queuectl.store import DuplicateJobError, JobNotFoundError


class ApiError(Exception):
    """An error already shaped for the wire."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message}}


def bad_request(message: str, code: str = "invalid_request") -> ApiError:
    return ApiError(400, code, message)


def not_found(message: str, code: str = "not_found") -> ApiError:
    return ApiError(404, code, message)


def translate(exc: Exception) -> ApiError:
    """Map a core exception onto the wire format. Unknown errors stay 500."""
    if isinstance(exc, ApiError):
        return exc
    if isinstance(exc, DuplicateJobError):
        return ApiError(409, "duplicate_job_id", str(exc))
    if isinstance(exc, JobNotFoundError):
        return ApiError(404, "job_not_found", str(exc))
    if isinstance(exc, UnknownSettingError):
        return ApiError(400, "unknown_setting", str(exc))
    if isinstance(exc, ValueError):
        # Covers empty command, bad max_retries, dlq_retry on a live job, and
        # Config.set's own validation. The message from the core is already
        # operator-readable, so it goes straight through.
        message = str(exc)
        if "is in state" in message:
            return ApiError(409, "job_not_dead", message)
        if "setting" in message or "must be" in message:
            return ApiError(400, "invalid_setting_value", message)
        return ApiError(400, "invalid_job", message)
    return ApiError(500, "internal_error", str(exc) or exc.__class__.__name__)
