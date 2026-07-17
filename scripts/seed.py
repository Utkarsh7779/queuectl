#!/usr/bin/env python3
"""Seed a queue with ~40 jobs across all five states.

Imports Store directly -- no shelling out, no hand-written SQL. Everything here
goes through the same methods the CLI and the API use, so the seeded database is
indistinguishable from one produced by real work.

    python3 scripts/seed.py                 # uses $QUEUECTL_HOME
    python3 scripts/seed.py --data-dir /tmp/demo --reset

The point is the dashboard should look alive in a screen recording, which means
the interesting states have to be populated: jobs mid-backoff with staggered
`run_at` values (the retry rack has nothing to count otherwise) and a DLQ with
*varied* errors (uniform failures look fake).
"""

from __future__ import annotations

import argparse
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from queuectl.models import State  # noqa: E402
from queuectl.store import Store  # noqa: E402
from queuectl.utils import iso_in, now_iso  # noqa: E402

COMPLETED_JOBS = [
    ("echo 'Hello World'", "Hello World\n", 12),
    ("./bin/rotate-logs --keep 7", "rotated 7 archives\n", 340),
    ("psql -c 'VACUUM ANALYZE'", "VACUUM\n", 4120),
    ("aws s3 sync ./reports s3://acme-reports", "upload: 14 files\n", 2870),
    ("python manage.py sendmail --digest", "queued 1,204 messages\n", 1650),
    ("curl -sf https://api.acme.io/health", '{"status":"ok"}\n', 88),
    ("./bin/thumbnail --batch 200", "200 thumbnails\n", 5510),
    ("redis-cli BGSAVE", "Background saving started\n", 45),
    ("node scripts/reindex.js --shard 3", "reindexed 84,102 docs\n", 9240),
    ("tar -czf backup.tgz /var/data", "", 7300),
    ("./bin/settle-invoices --day 2026-07-14", "settled 96 invoices\n", 2210),
    ("dbt run --select marts.finance", "Completed successfully\n", 15400),
    ("./bin/prune-artifacts --older-than 30d", "freed 4.2 GB\n", 1180),
    ("kubectl rollout restart deploy/api", "deployment.apps/api restarted\n", 620),
    ("./bin/sync-crm --since 1h", "upserted 318 contacts\n", 3040),
    ("python -m pytest tests/smoke -q", "24 passed in 6.1s\n", 6140),
    ("./bin/refresh-materialized-views", "REFRESH 6\n", 8800),
    ("gh release create v2.4.1 --notes-file CHANGELOG.md", "https://github.com/…\n", 970),
]

PENDING_JOBS = [
    ("./bin/nightly-rollup --window 24h", 0),
    ("python manage.py clearsessions", 0),
    ("./bin/reconcile --ledger primary", 10),  # priority 10
    ("ffmpeg -i input.mov -vcodec h264 out.mp4", 0),
    ("./bin/warm-cache --region eu-west-1", 5),
    ("rsync -az /srv/data backup:/srv/data", 0),
]

# (command, exit_code, stderr, error) -- varied on purpose
FAILING_JOBS = [
    (
        "./bin/sync-inventory --vendor acme",
        7,
        "connect ETIMEDOUT 10.4.2.11:5432\n",
        "command exited with code 7: connect ETIMEDOUT 10.4.2.11:5432",
    ),
    (
        "curl -sf https://payments.acme.io/settle",
        22,
        "curl: (22) The requested URL returned error: 503\n",
        "command exited with code 22: curl: (22) returned error: 503",
    ),
    (
        "python manage.py migrate --database replica",
        1,
        "django.db.utils.OperationalError: could not connect\n",
        "command exited with code 1: OperationalError: could not connect",
    ),
    (
        "./bin/export-ledger --quarter Q3",
        2,
        "fatal: lock held by pid 4471\n",
        "command exited with code 2: fatal: lock held by pid 4471",
    ),
    (
        "node scripts/webhook-replay.js",
        1,
        "Error: socket hang up\n",
        "command exited with code 1: Error: socket hang up",
    ),
]

DEAD_JOBS = [
    (
        "generate-quarterly-report --format pdf",
        127,
        "/bin/sh: 1: generate-quarterly-report: not found\n",
        "command exited with code 127: generate-quarterly-report: not found",
    ),
    (
        "sleep 300",
        124,
        "\n[queuectl] killed after 30s timeout\n",
        "command timed out after 30.0s",
    ),
    (
        "./bin/charge-cards --batch 2026-07-14",
        1,
        "StripeError: card_declined (4 of 812)\n",
        "command exited with code 1: StripeError: card_declined (4 of 812)",
    ),
    (
        "psql -f migrations/0042_add_index.sql",
        3,
        'ERROR:  relation "orders_pkey" already exists\n',
        'command exited with code 3: relation "orders_pkey" already exists',
    ),
    (
        "./bin/notify-slack --channel #ops",
        1,
        "invalid_auth\n",
        "command exited with code 1: invalid_auth",
    ),
    (
        "aws s3 cp ledger.csv s3://acme-archive/",
        1,
        "An error occurred (AccessDenied)\n",
        "command exited with code 1: An error occurred (AccessDenied)",
    ),
]


def seed(store: Store, reset: bool = False) -> None:
    if reset:
        with store._write_tx() as conn:
            conn.execute("DELETE FROM jobs")
            conn.execute("DELETE FROM job_attempts")
            conn.execute("DELETE FROM workers")
        print("cleared existing jobs")

    store.config.set("max-retries", "3")
    store.config.set("backoff-base", "2")

    random.seed(20260715)  # stable screenshots
    created = {state: 0 for state in State.ALL}

    # --- completed: claim then complete, so attempts + history are real -----
    for command, stdout, duration in COMPLETED_JOBS:
        job = store.enqueue(command=command)
        worker = f"w-seed{random.randint(1000, 9999):04d}"
        store.claim(worker)
        store.complete(job.id, worker, 0, stdout, "", duration)
        created[State.COMPLETED] += 1

    # --- dead: fail repeatedly until the core moves them to the DLQ ---------
    for command, exit_code, stderr, error in DEAD_JOBS:
        job = store.enqueue(command=command, max_retries=2)
        worker = f"w-seed{random.randint(1000, 9999):04d}"
        state = None
        # Let the real retry logic decide when it dies. Rewind run_at between
        # attempts so we don't sit through the actual backoff.
        while state != State.DEAD:
            claimed = store.claim(worker)
            if claimed is None:
                with store._write_tx() as conn:
                    conn.execute(
                        "UPDATE jobs SET run_at = ? WHERE id = ?", (iso_in(-1), job.id)
                    )
                continue
            state = store.fail(
                job.id,
                worker,
                error=error,
                exit_code=exit_code,
                stdout="",
                stderr=stderr,
                duration_ms=random.randint(40, 900),
            )
        created[State.DEAD] += 1

    # --- failed, mid-backoff: the retry rack's whole reason to exist --------
    # Staggered run_at so the countdown has a queue to render, not one bar.
    for offset, (command, exit_code, stderr, error) in zip(
        [8, 21, 47, 96, 184], FAILING_JOBS
    ):
        job = store.enqueue(command=command, max_retries=3)
        worker = f"w-seed{random.randint(1000, 9999):04d}"
        store.claim(worker)
        store.fail(
            job.id,
            worker,
            error=error,
            exit_code=exit_code,
            stdout="",
            stderr=stderr,
            duration_ms=random.randint(60, 1200),
        )
        # Place the retry deadline at a readable distance instead of the
        # 2s the real backoff would give us.
        with store._write_tx() as conn:
            conn.execute(
                "UPDATE jobs SET run_at = ? WHERE id = ?", (iso_in(offset), job.id)
            )
        created[State.FAILED] += 1

    # --- processing: claimed, holding a live lease --------------------------
    for command in ["./bin/rebuild-search-index --full", "dbt build --select +orders"]:
        store.enqueue(command=command)
    live_worker = "w-seedlive"
    store.register_worker(live_worker, os.getpid())
    for _ in range(2):
        claimed = store.claim(live_worker)
        if claimed:
            created[State.PROCESSING] += 1

    # --- pending ------------------------------------------------------------
    for command, priority in PENDING_JOBS:
        store.enqueue(command=command, priority=priority)
        created[State.PENDING] += 1

    # A couple of scheduled jobs, to prove run_at isn't only about retries.
    store.enqueue(command="./bin/monthly-close --period 2026-07", delay=3600)
    store.enqueue(command="./bin/send-invoices --batch august", delay=7200)
    created[State.PENDING] += 2

    total = sum(created.values())
    print(f"seeded {total} jobs into {store.data_dir}")
    for state in State.ALL:
        print(f"  {state:<11} {created[state]}")
    print(f"\n{created[State.FAILED]} jobs are mid-backoff — the retry rack is live.")
    print(f"{created[State.DEAD]} jobs in the DLQ with distinct failure reasons.")
    print(f"server time: {now_iso()}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--data-dir", default=None, help="queue data directory")
    parser.add_argument(
        "--reset", action="store_true", help="delete existing jobs first"
    )
    args = parser.parse_args()

    store = Store(args.data_dir)
    try:
        seed(store, reset=args.reset)
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
