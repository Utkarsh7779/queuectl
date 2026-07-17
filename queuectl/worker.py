"""Worker process: claim -> execute -> settle, with graceful shutdown.

Shutdown contract
-----------------
A stop request (SIGTERM/SIGINT, or the `stop_requested` flag set by
`queuectl worker stop`) only sets an event. The loop checks that event *between*
jobs, so an in-flight command always runs to completion before the process
exits. Since commands run in their own process group, the signal that stops the
worker never reaches the child.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from typing import List, Optional

from .executor import run_command
from .store import Store, process_alive


def _setup_logging(log_path: Optional[str], worker_id: str) -> logging.Logger:
    logger = logging.getLogger(f"queuectl.worker.{worker_id}")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = logging.FileHandler(log_path) if log_path else logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter(f"%(asctime)s [{worker_id}] %(levelname)s %(message)s")
    )
    logger.addHandler(handler)
    logger.propagate = False
    return logger


class Worker:
    """Single-threaded polling worker. One job at a time, by design."""

    def __init__(
        self,
        store: Store,
        worker_id: Optional[str] = None,
        log_path: Optional[str] = None,
    ):
        self.store = store
        self.id = worker_id or f"w-{uuid.uuid4().hex[:8]}"
        self.stop_event = threading.Event()
        self.log = _setup_logging(log_path, self.id)
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._current_job_id: Optional[str] = None
        self._last_reclaim = 0.0

    # ------------------------------------------------------------------ signals

    def install_signal_handlers(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, self._on_signal)

    def _on_signal(self, signum, _frame) -> None:
        name = signal.Signals(signum).name
        self.log.info("received %s; finishing current job then exiting", name)
        self.stop_event.set()

    # --------------------------------------------------------------- heartbeat

    def _heartbeat_loop(self) -> None:
        """Prove liveness, renew the current job's lease, and honour stop flags."""
        interval = self.store.config.get("heartbeat-interval")
        store = Store(self.store.data_dir)  # own thread => own connection
        try:
            while not self.stop_event.wait(interval):
                try:
                    if store.heartbeat(self.id):
                        self.log.info("stop requested via CLI")
                        self.stop_event.set()
                        break
                    job_id = self._current_job_id
                    if job_id:
                        store.renew_lease(job_id, self.id)
                except Exception as exc:
                    self.log.warning("heartbeat failed: %s", exc)
        finally:
            store.close()

    # -------------------------------------------------------------------- loop

    def run(self) -> None:
        self.store.register_worker(self.id, os.getpid())
        self.log.info("worker started (pid=%s)", os.getpid())

        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop, daemon=True, name=f"hb-{self.id}"
        )
        self._heartbeat_thread.start()

        try:
            while not self.stop_event.is_set():
                self._maybe_reclaim()
                job = self.store.claim(self.id)
                if job is None:
                    # No work: sleep, but wake immediately on a stop request.
                    self.stop_event.wait(self.store.config.get("poll-interval"))
                    continue
                self._process(job)
        except Exception:
            self.log.exception("worker crashed")
            raise
        finally:
            self.stop_event.set()
            self.store.set_worker_status(self.id, "stopped")
            self.store.remove_worker(self.id)
            self.log.info("worker stopped")

    def _maybe_reclaim(self) -> None:
        """Periodically rescue jobs orphaned by a killed worker."""
        now = time.monotonic()
        if now - self._last_reclaim < 5.0:
            return
        self._last_reclaim = now
        try:
            for job_id in self.store.reclaim_expired():
                self.log.warning("reclaimed job %s from expired lease", job_id)
        except Exception as exc:
            self.log.warning("reclaim failed: %s", exc)

    def _process(self, job) -> None:
        self._current_job_id = job.id
        self.log.info(
            "claimed job %s (attempt %s/%s): %s",
            job.id,
            job.attempts,
            job.max_retries + 1,
            job.command,
        )
        try:
            result = run_command(job.command, timeout=job.timeout or None)
            if result.ok:
                self.store.complete(
                    job.id,
                    self.id,
                    result.exit_code,
                    result.stdout,
                    result.stderr,
                    result.duration_ms,
                )
                self.log.info("job %s completed in %sms", job.id, result.duration_ms)
            else:
                state = self.store.fail(
                    job.id,
                    self.id,
                    error=result.error_message(),
                    exit_code=result.exit_code,
                    stdout=result.stdout,
                    stderr=result.stderr,
                    duration_ms=result.duration_ms,
                )
                if state == "dead":
                    self.log.error(
                        "job %s moved to DLQ after %s attempts", job.id, job.attempts
                    )
                else:
                    delay = self.store.next_backoff_delay(job.attempts)
                    self.log.warning(
                        "job %s failed (%s); retrying in %.1fs",
                        job.id,
                        result.error_message(),
                        delay,
                    )
        except Exception as exc:
            # Never let an infrastructure error strand a job in `processing`.
            self.log.exception("error settling job %s", job.id)
            try:
                self.store.fail(job.id, self.id, error=f"internal error: {exc}")
            except Exception:
                self.log.exception("could not mark job %s failed", job.id)
        finally:
            self._current_job_id = None


# --------------------------------------------------------------- supervision


def spawn_workers(store: Store, count: int, data_dir: str) -> List[dict]:
    """Fork detached worker processes that survive the CLI invocation."""
    spawned = []
    for _ in range(count):
        worker_id = f"w-{uuid.uuid4().hex[:8]}"
        log_path = os.path.join(store.log_dir, f"{worker_id}.log")
        cmd = [
            sys.executable,
            "-m",
            "queuectl",
            "--data-dir",
            data_dir,
            "worker",
            "run",
            "--id",
            worker_id,
            "--log-file",
            log_path,
        ]
        with open(log_path, "ab", buffering=0) as log_file:
            proc = subprocess.Popen(
                cmd,
                stdout=log_file,
                stderr=log_file,
                stdin=subprocess.DEVNULL,
                start_new_session=True,  # detach from the CLI's session
                cwd=os.getcwd(),
                env={**os.environ, "PYTHONUNBUFFERED": "1"},
            )
        spawned.append({"id": worker_id, "pid": proc.pid, "log": log_path})

    # Wait briefly for self-registration so `worker start` output is truthful.
    deadline = time.monotonic() + 5.0
    wanted = {w["id"] for w in spawned}
    while time.monotonic() < deadline:
        registered = {row["id"] for row in store.list_workers()}
        if wanted <= registered:
            break
        time.sleep(0.05)
    return spawned


def stop_workers(store: Store, worker_ids: List[str], grace: float) -> List[dict]:
    """Ask workers to stop, then wait for them to finish their current job."""
    rows = {row["id"]: row for row in store.list_workers()}
    targets = [wid for wid in worker_ids if wid in rows]
    store.request_stop(targets)

    for worker_id in targets:
        pid = rows[worker_id]["pid"]
        try:
            os.kill(pid, signal.SIGTERM)  # wakes an idle worker instantly
        except (ProcessLookupError, PermissionError, OSError):
            pass

    results = []
    deadline = time.monotonic() + grace
    pending = list(targets)
    while pending and time.monotonic() < deadline:
        pending = [wid for wid in pending if process_alive(rows[wid]["pid"])]
        if pending:
            time.sleep(0.1)

    for worker_id in targets:
        pid = rows[worker_id]["pid"]
        if process_alive(pid):
            results.append({"id": worker_id, "pid": pid, "result": "still running"})
        else:
            store.remove_worker(worker_id)
            results.append({"id": worker_id, "pid": pid, "result": "stopped"})
    return results
