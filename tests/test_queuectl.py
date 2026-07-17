"""Tests for queuectl.

Covers the five required scenarios:
  1. Basic job completes successfully              -> test_basic_job_completes
  2. Failed job retries with backoff, lands in DLQ -> test_failing_job_backs_off_then_dies
  3. Multiple workers process without overlap      -> test_concurrent_workers_no_duplicate_execution
  4. Invalid commands fail gracefully              -> test_invalid_command_fails_gracefully
  5. Job data survives restart                     -> test_jobs_survive_restart

Run with:  python -m pytest -v
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from queuectl.cli import main
from queuectl.executor import run_command
from queuectl.models import State
from queuectl.store import DuplicateJobError, Store
from queuectl.utils import iso_in, parse_iso
from queuectl.worker import Worker


class QueueTestCase(unittest.TestCase):
    """Base: an isolated queue directory per test, tuned for fast runs."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = self._tmp.name
        self.store = Store(self.data_dir)
        self.store.config.set("poll-interval", "0.05")
        self.store.config.set("heartbeat-interval", "0.2")

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def _force_runnable(self, job_id: str) -> None:
        """Pretend a job's backoff window has elapsed, so tests need not sleep.

        This only rewinds `run_at`; the retry/DLQ logic under test is untouched.
        """
        with self.store._write_tx() as conn:
            conn.execute("UPDATE jobs SET run_at = ? WHERE id = ?", (iso_in(-1), job_id))

    def drain(self, worker: Worker = None, max_seconds: float = 15.0) -> Worker:
        """Run a worker inline until every job has settled."""
        worker = worker or Worker(self.store, log_path=os.devnull)
        store = worker.store  # may differ from self.store (separate connection)
        deadline = time.monotonic() + max_seconds
        while time.monotonic() < deadline:
            job = store.claim(worker.id)
            if job is None:
                counts = store.counts_by_state()
                if counts[State.PENDING] == 0 and counts[State.FAILED] == 0:
                    break  # nothing runnable and nothing waiting on backoff
                time.sleep(0.05)
                continue
            worker._process(job)
        return worker


class TestBasicExecution(QueueTestCase):
    def test_basic_job_completes(self):
        """Scenario 1: a valid command runs and reaches `completed`."""
        job = self.store.enqueue(command="echo 'Hello World'", job_id="job1")
        self.assertEqual(job.state, State.PENDING)
        self.assertEqual(job.attempts, 0)

        self.drain()

        done = self.store.get("job1")
        self.assertEqual(done.state, State.COMPLETED)
        self.assertEqual(done.attempts, 1)
        self.assertEqual(done.exit_code, 0)
        self.assertIn("Hello World", done.stdout)
        self.assertIsNotNone(done.finished_at)
        self.assertIsNone(done.lease_expires_at)

    def test_exit_code_determines_success(self):
        self.store.enqueue(command="exit 0", job_id="ok", max_retries=0)
        self.store.enqueue(command="exit 3", job_id="bad", max_retries=0)
        self.drain()
        self.assertEqual(self.store.get("ok").state, State.COMPLETED)
        dead = self.store.get("bad")
        self.assertEqual(dead.state, State.DEAD)
        self.assertEqual(dead.exit_code, 3)

    def test_duplicate_job_id_rejected(self):
        self.store.enqueue(command="echo a", job_id="dup")
        with self.assertRaises(DuplicateJobError):
            self.store.enqueue(command="echo b", job_id="dup")

    def test_empty_command_rejected(self):
        with self.assertRaises(ValueError):
            self.store.enqueue(command="   ")


class TestRetryAndDLQ(QueueTestCase):
    def test_failing_job_backs_off_then_dies(self):
        """Scenario 2: retries use exponential backoff, then the job hits the DLQ."""
        self.store.config.set("backoff-base", "2")
        self.store.config.set("max-retries", "2")
        self.store.enqueue(command="exit 1", job_id="flaky")
        worker = Worker(self.store, log_path=os.devnull)

        # Attempt 1 -> failed, retry scheduled ~2^1 = 2s out.
        worker._process(self.store.claim(worker.id))
        job = self.store.get("flaky")
        self.assertEqual(job.state, State.FAILED)
        self.assertEqual(job.attempts, 1)
        delay = (parse_iso(job.run_at) - parse_iso(job.updated_at)).total_seconds()
        self.assertAlmostEqual(delay, 2.0, delta=0.5)

        # It is not claimable until the backoff elapses.
        self.assertIsNone(self.store.claim(worker.id))

        # Attempt 2 -> failed, next delay ~2^2 = 4s (grows exponentially).
        self._force_runnable("flaky")
        worker._process(self.store.claim(worker.id))
        job = self.store.get("flaky")
        self.assertEqual(job.state, State.FAILED)
        self.assertEqual(job.attempts, 2)
        delay2 = (parse_iso(job.run_at) - parse_iso(job.updated_at)).total_seconds()
        self.assertAlmostEqual(delay2, 4.0, delta=0.5)
        self.assertGreater(delay2, delay)

        # Attempt 3 (the last retry) -> DLQ.
        self._force_runnable("flaky")
        worker._process(self.store.claim(worker.id))
        job = self.store.get("flaky")
        self.assertEqual(job.state, State.DEAD)
        self.assertEqual(job.attempts, 3)  # 1 initial + 2 retries
        self.assertIn("exit", (job.last_error or "").lower())

        self.assertEqual([j.id for j in self.store.dlq_list()], ["flaky"])

    def test_backoff_respects_max_backoff_cap(self):
        self.store.config.set("backoff-base", "10")
        self.store.config.set("max-backoff", "5")
        self.assertEqual(self.store.next_backoff_delay(3), 5.0)

    def test_dlq_retry_resets_job(self):
        self.store.config.set("max-retries", "0")
        self.store.enqueue(command="exit 1", job_id="revive")
        self.drain()
        self.assertEqual(self.store.get("revive").state, State.DEAD)

        job = self.store.dlq_retry("revive")
        self.assertEqual(job.state, State.PENDING)
        self.assertEqual(job.attempts, 0)
        self.assertEqual(self.store.counts_by_state()[State.DEAD], 0)

    def test_dlq_retry_rejects_live_job(self):
        self.store.enqueue(command="echo hi", job_id="alive")
        with self.assertRaises(ValueError):
            self.store.dlq_retry("alive")

    def test_max_retries_snapshotted_at_enqueue(self):
        """Changing config later must not alter an in-flight job's budget."""
        self.store.config.set("max-retries", "5")
        job = self.store.enqueue(command="echo hi")
        self.store.config.set("max-retries", "0")
        self.assertEqual(self.store.get(job.id).max_retries, 5)


class TestConcurrency(QueueTestCase):
    def test_concurrent_workers_no_duplicate_execution(self):
        """Scenario 3: N workers over M jobs => each job runs exactly once."""
        marker_dir = os.path.join(self.data_dir, "markers")
        os.makedirs(marker_dir, exist_ok=True)
        job_count = 24
        for i in range(job_count):
            # `>>` appends: a second execution would leave a second line.
            self.store.enqueue(
                command=f"echo run >> {marker_dir}/job{i}.txt", job_id=f"job{i}"
            )

        def run_worker():
            store = Store(self.data_dir)  # separate connection, like a real process
            try:
                self.drain(Worker(store, log_path=os.devnull), max_seconds=20)
            finally:
                store.close()

        threads = [threading.Thread(target=run_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        counts = self.store.counts_by_state()
        self.assertEqual(counts[State.COMPLETED], job_count)
        self.assertEqual(counts[State.PROCESSING], 0)

        for i in range(job_count):
            with open(f"{marker_dir}/job{i}.txt") as fh:
                lines = [line for line in fh.read().splitlines() if line.strip()]
            self.assertEqual(lines, ["run"], f"job{i} executed {len(lines)} times")

        for i in range(job_count):
            self.assertEqual(self.store.get(f"job{i}").attempts, 1)

    def test_claim_is_exclusive_under_contention(self):
        """A single job offered to many threads is claimed exactly once."""
        self.store.enqueue(command="echo hi", job_id="only")
        claims, errors = [], []
        barrier = threading.Barrier(8)

        def attempt(n):
            store = Store(self.data_dir)
            try:
                barrier.wait()
                job = store.claim(f"racer-{n}")
                if job:
                    claims.append(job.id)
            except Exception as exc:
                errors.append(exc)
            finally:
                store.close()

        threads = [threading.Thread(target=attempt, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(errors, [])
        self.assertEqual(claims, ["only"])

    def test_priority_ordering(self):
        self.store.enqueue(command="echo low", job_id="low", priority=0)
        self.store.enqueue(command="echo high", job_id="high", priority=10)
        self.assertEqual(self.store.claim("w1").id, "high")


class TestRecovery(QueueTestCase):
    def test_expired_lease_is_reclaimed(self):
        """A job orphaned by a dead worker returns to the queue, not limbo."""
        self.store.config.set("lease-seconds", "60")
        self.store.enqueue(command="echo hi", job_id="orphan")
        claimed = self.store.claim("ghost-worker")
        self.assertEqual(claimed.state, State.PROCESSING)

        # Simulate the worker dying: force the lease into the past.
        with self.store._write_tx() as conn:
            conn.execute(
                "UPDATE jobs SET lease_expires_at = ? WHERE id = ?",
                (iso_in(-120), "orphan"),
            )

        self.assertEqual(self.store.reclaim_expired(), ["orphan"])
        job = self.store.get("orphan")
        self.assertIn(job.state, (State.FAILED, State.DEAD))
        self.assertIn("lease expired", job.last_error)

    def test_renew_lease_fails_for_foreign_worker(self):
        self.store.enqueue(command="echo hi", job_id="mine")
        self.store.claim("worker-a")
        self.assertTrue(self.store.renew_lease("mine", "worker-a"))
        self.assertFalse(self.store.renew_lease("mine", "worker-b"))


class TestFailureHandling(QueueTestCase):
    def test_invalid_command_fails_gracefully(self):
        """Scenario 4: a nonexistent binary is a normal failure, not a crash."""
        self.store.config.set("max-retries", "0")
        self.store.enqueue(
            command="this-command-definitely-does-not-exist-xyz", job_id="bogus"
        )
        self.drain()

        job = self.store.get("bogus")
        self.assertEqual(job.state, State.DEAD)
        self.assertEqual(job.exit_code, 127)  # shell: command not found
        self.assertTrue(job.stderr.strip())

    def test_job_timeout_is_enforced(self):
        self.store.config.set("max-retries", "0")
        self.store.enqueue(command="sleep 30", job_id="slow", timeout=1)
        started = time.monotonic()
        self.drain()
        elapsed = time.monotonic() - started

        job = self.store.get("slow")
        self.assertEqual(job.state, State.DEAD)
        self.assertEqual(job.exit_code, 124)
        self.assertIn("timed out", job.last_error)
        self.assertLess(elapsed, 10, "timeout did not kill the command promptly")

    def test_output_is_captured_and_truncated(self):
        self.store.config.set("max-output-bytes", "50")
        self.store.enqueue(command="printf 'x%.0s' $(seq 1 500)", job_id="noisy")
        self.drain()
        job = self.store.get("noisy")
        self.assertEqual(job.state, State.COMPLETED)
        self.assertIn("truncated", job.stdout)
        self.assertLess(len(job.stdout), 200)

    def test_run_command_never_raises(self):
        result = run_command("exit 42")
        self.assertEqual(result.exit_code, 42)
        self.assertFalse(result.ok)


class TestScheduling(QueueTestCase):
    def test_delayed_job_not_claimable_yet(self):
        self.store.enqueue(command="echo later", job_id="later", delay=60)
        self.assertIsNone(self.store.claim("w1"))

    def test_delayed_job_claimable_once_due(self):
        self.store.enqueue(command="echo now", job_id="now", run_at=iso_in(-1))
        self.assertIsNotNone(self.store.claim("w1"))


class TestPersistence(QueueTestCase):
    def test_jobs_survive_restart(self):
        """Scenario 5: state outlives the process that created it."""
        self.store.enqueue(command="echo persisted", job_id="keep")
        self.store.enqueue(command="exit 1", job_id="willfail", max_retries=0)
        self.store.config.set("backoff-base", "3")
        self.drain()
        self.store.close()
        del self.store

        # A brand-new Store on the same directory = a fresh process.
        reopened = Store(self.data_dir)
        try:
            self.assertEqual(reopened.get("keep").state, State.COMPLETED)
            self.assertIn("persisted", reopened.get("keep").stdout)
            self.assertEqual(reopened.get("willfail").state, State.DEAD)
            self.assertEqual(reopened.config.get("backoff-base"), 3.0)
            self.assertEqual(len(reopened.dlq_list()), 1)
        finally:
            reopened.close()
        self.store = Store(self.data_dir)  # restore for tearDown

    def test_pending_job_survives_restart(self):
        self.store.enqueue(command="sleep 1", job_id="waiting")
        self.store.close()
        reopened = Store(self.data_dir)
        try:
            job = reopened.get("waiting")
            self.assertEqual(job.state, State.PENDING)
            self.assertEqual(job.command, "sleep 1")
        finally:
            reopened.close()
        self.store = Store(self.data_dir)


class TestConfig(QueueTestCase):
    def test_defaults_and_overrides(self):
        self.assertEqual(self.store.config.get("max-retries"), 3)
        self.store.config.set("max-retries", "7")
        self.assertEqual(self.store.config.get("max-retries"), 7)
        self.store.config.unset("max-retries")
        self.assertEqual(self.store.config.get("max-retries"), 3)

    def test_invalid_values_rejected(self):
        with self.assertRaises(ValueError):
            self.store.config.set("max-retries", "-1")
        with self.assertRaises(ValueError):
            self.store.config.set("backoff-base", "0")
        with self.assertRaises(ValueError):
            self.store.config.set("backoff-base", "abc")

    def test_unknown_key_rejected(self):
        with self.assertRaises(KeyError):
            self.store.config.set("not-a-key", "1")


class TestCLI(QueueTestCase):
    """End-to-end checks through the real argument parser."""

    def run_cli(self, *argv) -> int:
        return main(["--data-dir", self.data_dir, *argv])

    def test_enqueue_json_form(self):
        code = self.run_cli("enqueue", '{"id":"cli1","command":"sleep 0"}')
        self.assertEqual(code, 0)
        self.assertEqual(self.store.get("cli1").command, "sleep 0")

    def test_enqueue_flag_form(self):
        self.assertEqual(self.run_cli("enqueue", "--command", "echo hi", "--id", "cli2"), 0)
        self.assertEqual(self.store.get("cli2").state, State.PENDING)

    def test_enqueue_rejects_bad_json(self):
        self.assertEqual(self.run_cli("enqueue", "{not json"), 2)

    def test_enqueue_requires_command(self):
        self.assertEqual(self.run_cli("enqueue", '{"id":"x"}'), 2)

    def test_list_rejects_bad_state(self):
        self.assertEqual(self.run_cli("list", "--state", "banana"), 2)

    def test_status_and_list_and_config(self):
        self.run_cli("enqueue", "--command", "echo hi", "--id", "s1")
        self.assertEqual(self.run_cli("status"), 0)
        self.assertEqual(self.run_cli("status", "--json"), 0)
        self.assertEqual(self.run_cli("list", "--state", "pending"), 0)
        self.assertEqual(self.run_cli("config", "set", "max-retries", "4"), 0)
        self.assertEqual(self.store.config.get("max-retries"), 4)
        self.assertEqual(self.run_cli("config", "list"), 0)

    def test_show_missing_job_returns_error(self):
        self.assertEqual(self.run_cli("show", "nope"), 1)

    def test_dlq_commands(self):
        self.run_cli("config", "set", "max-retries", "0")
        self.run_cli("enqueue", "--command", "exit 1", "--id", "d1")
        self.drain()
        self.assertEqual(self.run_cli("dlq", "list"), 0)
        self.assertEqual(self.run_cli("dlq", "retry", "d1"), 0)
        self.assertEqual(self.store.get("d1").state, State.PENDING)
        self.assertEqual(self.run_cli("dlq", "retry", "ghost"), 1)


class TestWorkerLifecycle(QueueTestCase):
    """Exercises real spawned worker processes via the CLI."""

    def _cli(self, *argv) -> subprocess.CompletedProcess:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return subprocess.run(
            [sys.executable, "-m", "queuectl", "--data-dir", self.data_dir, *argv],
            capture_output=True,
            text=True,
            cwd=root,
            timeout=60,
            env={**os.environ, "PYTHONPATH": root},
        )

    def test_workers_start_process_and_stop_gracefully(self):
        marker = os.path.join(self.data_dir, "done.txt")
        self.store.enqueue(command=f"sleep 1 && touch {marker}", job_id="graceful")

        proc = self._cli("worker", "start", "--count", "2")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.store.live_workers()), 2)

        # Stop while the job is still running: it must finish, not be dropped.
        time.sleep(0.3)
        proc = self._cli("worker", "stop")
        self.assertEqual(proc.returncode, 0, proc.stderr)

        self.assertTrue(os.path.exists(marker), "worker abandoned its in-flight job")
        self.assertEqual(self.store.get("graceful").state, State.COMPLETED)
        self.assertEqual(self.store.live_workers(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
