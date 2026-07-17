"""Command execution.

Commands run via the system shell, in their own process group. The separate
group matters twice over:

* on timeout we can kill the whole tree (`sleep 30 & wait` leaves orphans
  otherwise);
* a SIGTERM sent to the worker for graceful shutdown does *not* propagate to
  the running child, so the current job finishes as intended.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import Optional

# Convention borrowed from POSIX shells: 127 = command not found.
EXIT_SPAWN_FAILURE = 127
EXIT_TIMEOUT = 124


@dataclass
class ExecutionResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def error_message(self) -> str:
        if self.timed_out:
            return f"command timed out after {self.duration_ms / 1000:.1f}s"
        tail = (self.stderr or self.stdout or "").strip().splitlines()
        detail = f": {tail[-1][:200]}" if tail else ""
        return f"command exited with code {self.exit_code}{detail}"


def run_command(command: str, timeout: Optional[float] = None) -> ExecutionResult:
    """Run `command`, never raising: a failure to spawn is just a failed job."""
    started = time.monotonic()
    timeout = timeout if timeout and timeout > 0 else None

    try:
        proc = subprocess.Popen(
            command,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except Exception as exc:  # e.g. no shell available, fork limits
        return ExecutionResult(
            exit_code=EXIT_SPAWN_FAILURE,
            stdout="",
            stderr=f"failed to start command: {exc}",
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate_group(proc)
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""

    duration_ms = int((time.monotonic() - started) * 1000)
    exit_code = EXIT_TIMEOUT if timed_out else (proc.returncode or 0)
    if timed_out:
        stderr = (stderr or "") + f"\n[queuectl] killed after {timeout}s timeout"

    return ExecutionResult(
        exit_code=exit_code,
        stdout=stdout or "",
        stderr=stderr or "",
        duration_ms=duration_ms,
        timed_out=timed_out,
    )


def _terminate_group(proc: subprocess.Popen) -> None:
    """SIGTERM the child's process group, escalating to SIGKILL if needed."""
    try:
        pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, OSError):
        return

    for sig, grace in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 0.0)):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            return
        if grace:
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    return
                time.sleep(0.05)
        else:
            return
