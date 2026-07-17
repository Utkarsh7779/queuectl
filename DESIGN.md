# Design notes

Supplements the architecture section of the [README](README.md) with the reasoning behind the decisions that mattered.

## Goals

1. **Correctness under concurrency.** No job runs twice; no job is silently lost.
2. **Durability.** State survives worker crashes, `kill -9`, and full restarts.
3. **Zero setup.** `pip install -e .` and go — no broker, no daemon, no dependencies.
4. **Separation of concerns.** The CLI never runs jobs; workers never parse arguments; only `Store` speaks SQL.

## Why SQLite

The queue needs cross-process mutual exclusion and durable state. The candidates:

| Option | Verdict |
| --- | --- |
| JSON file + `flock` | Whole-file locking serialises everything, and a crash mid-rewrite can corrupt the file. Every update rewrites all jobs — O(n) per state change. |
| Redis | Excellent fit (`BRPOPLPUSH`), but requires a running server. Violates the zero-setup goal for a CLI tool. |
| Postgres | `SELECT … FOR UPDATE SKIP LOCKED` is the textbook answer, but it's a server. Overkill for a single node. |
| **SQLite** | ✅ ACID transactions, cross-process locking via the OS, one file, in the standard library. |

The hard requirement SQLite imposes is a **filesystem that honours both its locking and its write patterns**, which in practice means a local disk. This surfaced during development: the demo failed on an rclone FUSE mount with `sqlite3.OperationalError: disk I/O error`, and a job was reported claimed and then read back as `pending` — the write never landed. The same code passed against `/tmp`.

The instructive part is that the mount passed a lock probe *and* a small commit-and-read-back probe before failing under real traffic. A synthetic check would have cleared it. That's why `scripts/doctor.py` runs an actual job through an actual `Store` in the actual data directory instead of testing a proxy for the thing it cares about.

SQLite's reputation for "not handling concurrency" refers to *write throughput* — writers are serialised. That is exactly what a job claim needs, and job execution (spawning subprocesses) dwarfs the microseconds a claim transaction holds the lock.

## The claim transaction

The core correctness problem: two workers must never claim the same job.

The naive version has a race window between the read and the write:

```python
job = conn.execute("SELECT … WHERE state='pending' LIMIT 1").fetchone()   # both see job1
conn.execute("UPDATE jobs SET state='processing' WHERE id=?", job["id"])  # both "claim" it
```

Python's `sqlite3` makes this worse by default: with the implicit transaction mode, a `SELECT` does not open a transaction at all, so the read is unprotected.

The fix is two-fold:

```python
conn = sqlite3.connect(path, isolation_level=None)  # disable implicit transactions
...
conn.execute("BEGIN IMMEDIATE")                     # take RESERVED lock up front
row = conn.execute("SELECT … LIMIT 1").fetchone()
cur = conn.execute("UPDATE jobs SET state='processing' … WHERE id=? AND state IN (…)")
if cur.rowcount == 0:
    return None                                     # lost the race; poll again
conn.execute("COMMIT")
```

`BEGIN IMMEDIATE` acquires the RESERVED lock *before* the `SELECT`, so the read-modify-write is atomic against other processes. A plain `BEGIN` (DEFERRED) would take the lock only at the `UPDATE` — too late, and a recipe for `SQLITE_BUSY` deadlocks between two upgrading readers.

Belt and braces:

- The `UPDATE` re-asserts `state IN ('pending','failed')`, so even a logic bug upstream cannot double-claim.
- `rowcount == 0` is handled as a normal lost race, not an error.
- `busy_timeout=30000` makes contending processes wait rather than fail.

`tests/test_queuectl.py::test_claim_is_exclusive_under_contention` fires 8 threads at a single job through a barrier and asserts exactly one wins. The 150-job / 8-process stress run in the README is the end-to-end version.

## Attempt accounting

`attempts` is incremented **inside the claim transaction**, not after execution. If it were incremented on failure, a worker killed mid-job would leave the count untouched and that job could retry forever. Incrementing at claim time means the field always answers "how many executions were started", which is the number that bounds the retry loop.

Consequence: `attempts` is the source of truth for both the DLQ decision (`attempts > max_retries`) and the backoff exponent (`base ** attempts`), so a reclaimed job's backoff grows correctly even though no worker reported its failure.

## Leases: the crash case

Graceful shutdown covers `worker stop` and Ctrl-C. It cannot cover `kill -9`, OOM kills, or power loss — and without a further mechanism, a job would sit in `processing` forever, invisible to every other worker.

So a claim grants a lease (`lease_expires_at = now + lease-seconds`), renewed by the owning worker's heartbeat thread every `heartbeat-interval`. Any worker periodically calls `reclaim_expired()`, which routes expired jobs through the normal failure path — they retry with backoff and eventually reach the DLQ, exactly like a command that exited non-zero.

This is why `lease-seconds` (60s) must exceed `heartbeat-interval` (5s) by a healthy margin: a slow or briefly-stalled worker must not have its own job stolen. Renewal only succeeds while the worker still owns the job (`WHERE worker_id = ? AND state = 'processing'`), so a worker that *does* lose its lease cannot resurrect its claim and cause the duplicate execution the lease exists to prevent.

## Process model

```
queuectl worker start --count 3
        │
        └─ Popen(python -m queuectl worker run --id w-xxx, start_new_session=True)
                 │
                 ├─ main thread : claim → execute → settle
                 └─ heartbeat thread : liveness, lease renewal, stop-flag polling
```

`start_new_session=True` detaches workers from the CLI's session, so closing the terminal doesn't take them down. `worker start` then waits for each worker to self-register in the database before printing, so the reported state is true rather than optimistic.

Each thread gets its own SQLite connection via `threading.local()` — connections are not thread-safe, and sharing one is a classic source of intermittent corruption.

## Graceful shutdown

Two channels, deliberately:

1. **`stop_requested` flag in the database** — the authoritative signal, seen by the heartbeat thread.
2. **`SIGTERM`** — wakes an *idle* worker immediately instead of leaving it asleep on `stop_event.wait(poll_interval)`.

Both merely set an in-process `threading.Event`. The run loop checks it only *between* jobs, which is what makes shutdown graceful rather than abortive.

The subtlety: if the worker's child inherited its process group, a `SIGTERM` to the worker would also kill the running command — the exact opposite of the requirement. `start_new_session=True` on the job subprocess puts it in its own group, so the signal stops the worker and leaves the job alone. The same isolation lets timeouts kill an entire process tree with `killpg`, so `sleep 30 & wait` doesn't leak orphans.

`stop_workers()` then polls for process exit rather than sleeping a fixed interval, and reports `still running` for any worker that outlasts `shutdown-grace` instead of escalating to `SIGKILL` — killing a job to enforce a shutdown timeout would defeat the purpose. Escalation is left to the operator.

## Timestamps

Stored as fixed-width ISO-8601 UTC (`2026-07-15T18:07:35.075064Z`). Fixed width is the point: lexicographic ordering equals chronological ordering, so `WHERE run_at <= ?` is a plain indexed string comparison. Unix floats would work too but are unreadable in `queuectl show` output — and this table is meant to be inspected by humans debugging a stuck queue.

## Schema

```sql
CREATE TABLE jobs (
    id TEXT PRIMARY KEY, command TEXT NOT NULL, state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, max_retries INTEGER NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0, timeout INTEGER NOT NULL DEFAULT 0,
    run_at TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    started_at TEXT, finished_at TEXT, worker_id TEXT, lease_expires_at TEXT,
    exit_code INTEGER, last_error TEXT, duration_ms INTEGER,
    stdout TEXT NOT NULL DEFAULT '', stderr TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_jobs_claim ON jobs (state, run_at, priority);
```

`idx_jobs_claim` matches the claim query's `WHERE state IN (…) AND run_at <= ?` + `ORDER BY priority DESC`, keeping the hot path off a full scan as the table grows. A `meta` table carries `schema_version` so a future migration has something to branch on.

There is no separate DLQ table. "Dead" is a state, which means a DLQ job keeps its full history — attempts, last error, captured output — and `dlq retry` is a state transition rather than a cross-table move. One less thing to keep consistent.

## What I'd add next

- **Archival.** `completed` jobs accumulate forever; production needs a TTL or an `archive` command.
- **Multi-host.** The SQLite claim is single-node by construction. Distributing means Postgres (`FOR UPDATE SKIP LOCKED`) or Redis — one new `Store` implementation, no changes above it.
- **Streaming output** to files instead of buffering in memory, lifting the truncation limit.
- **Structured job payloads** beyond shell strings (e.g. a handler name + JSON args), which would also remove the `shell=True` trade-off.
- **A web dashboard** — `status --json` already exposes everything it would need.
