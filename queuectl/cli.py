"""queuectl command line interface."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import List, Optional

from . import __version__
from .config import SETTINGS, UnknownSettingError
from .models import State
from .store import DuplicateJobError, JobNotFoundError, Store, default_data_dir
from .utils import humanize_age
from .worker import Worker, spawn_workers, stop_workers

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2


# ------------------------------------------------------------------ rendering


def render_table(headers: List[str], rows: List[List[str]]) -> str:
    if not rows:
        return "(none)"
    widths = [len(h) for h in headers]
    str_rows = [[("" if c is None else str(c)) for c in row] for row in rows]
    for row in str_rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    line = "  ".join(h.upper().ljust(widths[i]) for i, h in enumerate(headers))
    sep = "  ".join("-" * widths[i] for i in range(len(headers)))
    body = [
        "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row))
        for row in str_rows
    ]
    return "\n".join([line, sep, *body])


def print_json(payload) -> None:
    print(json.dumps(payload, indent=2, default=str))


def short(text: str, width: int = 40) -> str:
    text = (text or "").replace("\n", " ")
    return text if len(text) <= width else text[: width - 1] + "…"


def job_rows(jobs) -> List[List[str]]:
    return [
        [
            job.id,
            job.state,
            f"{job.attempts}/{job.max_retries + 1}",
            job.priority,
            short(job.command),
            humanize_age(job.created_at),
            short(job.last_error or "", 30) or "-",
        ]
        for job in jobs
    ]


JOB_HEADERS = ["id", "state", "attempts", "prio", "command", "age", "last error"]


# ------------------------------------------------------------------- commands


def cmd_enqueue(args, store: Store) -> int:
    payload = {}
    if args.job:
        try:
            payload = json.loads(args.job)
        except json.JSONDecodeError as exc:
            print(f"error: job argument is not valid JSON: {exc}", file=sys.stderr)
            return EXIT_USAGE
        if not isinstance(payload, dict):
            print("error: job JSON must be an object", file=sys.stderr)
            return EXIT_USAGE

    command = args.command or payload.get("command")
    if not command:
        print(
            "error: a command is required (in JSON as \"command\", or via --command)",
            file=sys.stderr,
        )
        return EXIT_USAGE

    unknown = set(payload) - {
        "id",
        "command",
        "max_retries",
        "priority",
        "timeout",
        "run_at",
        "delay",
    }
    if unknown:
        print(f"error: unknown job fields: {', '.join(sorted(unknown))}", file=sys.stderr)
        return EXIT_USAGE

    # Explicit flags win over fields inside the JSON payload.
    def pick(flag, key, cast=None):
        value = flag if flag is not None else payload.get(key)
        return cast(value) if (cast and value is not None) else value

    try:
        job = store.enqueue(
            command=command,
            job_id=pick(args.id, "id"),
            max_retries=pick(args.max_retries, "max_retries", int),
            priority=pick(args.priority, "priority", int) or 0,
            timeout=pick(args.timeout, "timeout", int),
            run_at=pick(args.run_at, "run_at"),
            delay=pick(args.delay, "delay", float) or 0.0,
        )
    except DuplicateJobError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    if args.json:
        print_json(job.to_dict(include_output=False))
    else:
        when = "now" if not (args.delay or args.run_at) else f"at {job.run_at}"
        print(f"enqueued job {job.id} ({when})")
        print(f"  command     : {job.command}")
        print(f"  max_retries : {job.max_retries}")
        if job.priority:
            print(f"  priority    : {job.priority}")
    return EXIT_OK


def cmd_status(args, store: Store) -> int:
    def snapshot():
        store.prune_dead_workers()
        counts = store.counts_by_state()
        workers = store.live_workers()
        return counts, workers, store.metrics()

    while True:
        counts, workers, metrics = snapshot()
        if args.json:
            print_json(
                {
                    "jobs": counts,
                    "workers": [dict(row) for row in workers],
                    "metrics": metrics,
                    "data_dir": store.data_dir,
                }
            )
            return EXIT_OK

        if args.watch:
            os.system("clear" if os.name != "nt" else "cls")
        print(f"queuectl status  ({store.data_dir})")
        print()
        print(
            render_table(
                ["state", "jobs"], [[state, counts[state]] for state in State.ALL]
            )
        )
        print()
        print(f"workers: {len(workers)} active")
        if workers:
            print(
                render_table(
                    ["id", "pid", "status", "current job", "done", "heartbeat"],
                    [
                        [
                            row["id"],
                            row["pid"],
                            row["status"],
                            row["current_job_id"] or "-",
                            row["jobs_processed"],
                            humanize_age(row["last_heartbeat"]) + " ago",
                        ]
                        for row in workers
                    ],
                )
            )
        print()
        rate = metrics["success_rate"]
        print(
            "metrics: "
            f"{metrics['total_jobs']} jobs, "
            f"{metrics['total_attempts']} attempts, "
            f"success rate {rate if rate is not None else '-'}%, "
            f"avg {metrics['avg_duration_ms'] or '-'}ms"
        )

        if not args.watch:
            return EXIT_OK
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            return EXIT_OK


def cmd_list(args, store: Store) -> int:
    if args.state and args.state not in State.ALL:
        print(
            f"error: invalid state '{args.state}'. Valid: {', '.join(State.ALL)}",
            file=sys.stderr,
        )
        return EXIT_USAGE
    jobs = store.list_jobs(state=args.state, limit=args.limit)
    if args.json:
        print_json([job.to_dict(include_output=False) for job in jobs])
        return EXIT_OK
    print(render_table(JOB_HEADERS, job_rows(jobs)))
    return EXIT_OK


def cmd_show(args, store: Store) -> int:
    try:
        job = store.get(args.job_id)
    except JobNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        print_json(job.to_dict())
        return EXIT_OK
    data = job.to_dict(include_output=False)
    for key, value in data.items():
        print(f"{key:<17}: {value if value not in (None, '') else '-'}")
    return EXIT_OK


def cmd_logs(args, store: Store) -> int:
    try:
        job = store.get(args.job_id)
    except JobNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        print_json({"id": job.id, "stdout": job.stdout, "stderr": job.stderr})
        return EXIT_OK
    print(f"--- stdout ({job.id}) ---")
    print(job.stdout or "(empty)")
    print(f"--- stderr ({job.id}) ---")
    print(job.stderr or "(empty)")
    return EXIT_OK


def cmd_worker_start(args, store: Store) -> int:
    if args.count < 1:
        print("error: --count must be at least 1", file=sys.stderr)
        return EXIT_USAGE

    if args.foreground:
        if args.count != 1:
            print("error: --foreground supports only --count 1", file=sys.stderr)
            return EXIT_USAGE
        worker = Worker(store)
        worker.install_signal_handlers()
        print(f"worker {worker.id} running in foreground (Ctrl-C to stop gracefully)")
        worker.run()
        return EXIT_OK

    spawned = spawn_workers(store, args.count, store.data_dir)
    if args.json:
        print_json(spawned)
        return EXIT_OK
    print(f"started {len(spawned)} worker(s)")
    print(
        render_table(
            ["id", "pid", "log"], [[w["id"], w["pid"], w["log"]] for w in spawned]
        )
    )
    return EXIT_OK


def cmd_worker_stop(args, store: Store) -> int:
    rows = store.list_workers()
    if not rows:
        print("no registered workers")
        return EXIT_OK

    if args.id:
        known = {row["id"] for row in rows}
        missing = [wid for wid in args.id if wid not in known]
        if missing:
            print(f"error: unknown worker(s): {', '.join(missing)}", file=sys.stderr)
            return EXIT_ERROR
        targets = list(args.id)
    else:
        targets = [row["id"] for row in rows]

    grace = args.timeout if args.timeout is not None else store.config.get(
        "shutdown-grace"
    )
    print(f"stopping {len(targets)} worker(s), waiting up to {grace}s for current jobs…")
    results = stop_workers(store, targets, float(grace))
    if args.json:
        print_json(results)
        return EXIT_OK
    print(
        render_table(
            ["id", "pid", "result"],
            [[r["id"], r["pid"], r["result"]] for r in results],
        )
    )
    return EXIT_OK if all(r["result"] == "stopped" for r in results) else EXIT_ERROR


def cmd_worker_list(args, store: Store) -> int:
    store.prune_dead_workers()
    rows = store.list_workers()
    if args.json:
        print_json([dict(row) for row in rows])
        return EXIT_OK
    print(
        render_table(
            ["id", "pid", "status", "current job", "done", "started", "heartbeat"],
            [
                [
                    row["id"],
                    row["pid"],
                    row["status"],
                    row["current_job_id"] or "-",
                    row["jobs_processed"],
                    humanize_age(row["started_at"]) + " ago",
                    humanize_age(row["last_heartbeat"]) + " ago",
                ]
                for row in rows
            ],
        )
    )
    return EXIT_OK


def cmd_worker_run(args, store: Store) -> int:
    """Internal: the process body spawned by `worker start`."""
    worker = Worker(store, worker_id=args.id, log_path=args.log_file)
    worker.install_signal_handlers()
    worker.run()
    return EXIT_OK


def cmd_dlq_list(args, store: Store) -> int:
    jobs = store.dlq_list(limit=args.limit)
    if args.json:
        print_json([job.to_dict(include_output=False) for job in jobs])
        return EXIT_OK
    if not jobs:
        print("dead letter queue is empty")
        return EXIT_OK
    print(render_table(JOB_HEADERS, job_rows(jobs)))
    return EXIT_OK


def cmd_dlq_retry(args, store: Store) -> int:
    if not args.job_id and not args.all:
        print("error: provide a job id or --all", file=sys.stderr)
        return EXIT_USAGE
    reset = not args.keep_attempts
    try:
        if args.all:
            ids = store.dlq_retry_all(reset_attempts=reset)
            print(f"requeued {len(ids)} job(s) from the DLQ")
            for job_id in ids:
                print(f"  {job_id}")
        else:
            job = store.dlq_retry(args.job_id, reset_attempts=reset)
            print(f"requeued {job.id} (state={job.state}, attempts={job.attempts})")
    except (JobNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    return EXIT_OK


def cmd_dlq_purge(args, store: Store) -> int:
    if not args.yes:
        reply = input("permanently delete all DLQ jobs? [y/N] ").strip().lower()
        if reply not in ("y", "yes"):
            print("aborted")
            return EXIT_OK
    print(f"deleted {store.dlq_purge()} job(s) from the DLQ")
    return EXIT_OK


def cmd_config_set(args, store: Store) -> int:
    try:
        value = store.config.set(args.key, args.value)
    except UnknownSettingError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except ValueError as exc:
        print(f"error: invalid value for {args.key}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(f"{args.key} = {value}")
    return EXIT_OK


def cmd_config_get(args, store: Store) -> int:
    try:
        value = store.config.get(args.key)
    except UnknownSettingError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(value)
    return EXIT_OK


def cmd_config_unset(args, store: Store) -> int:
    try:
        store.config.unset(args.key)
    except UnknownSettingError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(f"{args.key} reset to default ({SETTINGS[args.key].default})")
    return EXIT_OK


def cmd_config_list(args, store: Store) -> int:
    settings = store.config.all()
    if args.json:
        print_json(settings)
        return EXIT_OK
    print(
        render_table(
            ["key", "value", "source", "default", "description"],
            [
                [key, meta["value"], meta["source"], meta["default"], meta["description"]]
                for key, meta in settings.items()
            ],
        )
    )
    return EXIT_OK


# --------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="queuectl",
        description="A CLI background job queue with workers, retries and a DLQ.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  queuectl enqueue '{\"id\":\"job1\",\"command\":\"sleep 2\"}'\n"
            "  queuectl worker start --count 3\n"
            "  queuectl status\n"
            "  queuectl list --state pending\n"
            "  queuectl dlq list\n"
            "  queuectl dlq retry job1\n"
            "  queuectl config set max-retries 5\n"
            "  queuectl worker stop\n"
        ),
    )
    parser.add_argument("--version", action="version", version=f"queuectl {__version__}")
    parser.add_argument(
        "--data-dir",
        default=None,
        help=f"queue data directory (default: $QUEUECTL_HOME or {default_data_dir()})",
    )
    sub = parser.add_subparsers(dest="command_name", metavar="<command>")

    # enqueue
    p = sub.add_parser(
        "enqueue", help="add a job to the queue", description="Add a job to the queue."
    )
    p.add_argument("job", nargs="?", help='job as JSON, e.g. \'{"command":"echo hi"}\'')
    p.add_argument("--command", "-c", help="command to run (alternative to JSON)")
    p.add_argument("--id", help="explicit job id (default: generated)")
    p.add_argument("--max-retries", type=int, help="override the configured retry count")
    p.add_argument("--priority", type=int, help="higher runs first (default: 0)")
    p.add_argument("--timeout", type=int, help="kill the command after N seconds")
    p.add_argument("--delay", type=float, help="delay execution by N seconds")
    p.add_argument("--run-at", help="ISO-8601 UTC time to run at, e.g. 2026-01-01T10:00:00Z")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=cmd_enqueue)

    # status
    p = sub.add_parser("status", help="summary of job states and active workers")
    p.add_argument("--watch", "-w", action="store_true", help="refresh continuously")
    p.add_argument("--interval", type=float, default=1.0, help="watch interval seconds")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=cmd_status)

    # list
    p = sub.add_parser("list", help="list jobs, optionally filtered by state")
    p.add_argument("--state", help=f"one of: {', '.join(State.ALL)}")
    p.add_argument("--limit", type=int, default=50, help="max rows (default: 50)")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=cmd_list)

    # show / logs
    p = sub.add_parser("show", help="show one job in detail")
    p.add_argument("job_id")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("logs", help="show captured stdout/stderr for a job")
    p.add_argument("job_id")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.set_defaults(func=cmd_logs)

    # worker
    p = sub.add_parser("worker", help="manage worker processes")
    wsub = p.add_subparsers(dest="worker_command", metavar="<subcommand>")

    w = wsub.add_parser("start", help="start one or more workers")
    w.add_argument("--count", "-n", type=int, default=1, help="workers to start")
    w.add_argument(
        "--foreground",
        "-f",
        action="store_true",
        help="run a single worker in this terminal (useful for debugging)",
    )
    w.add_argument("--json", action="store_true", help="output JSON")
    w.set_defaults(func=cmd_worker_start)

    w = wsub.add_parser("stop", help="gracefully stop workers")
    w.add_argument("--id", action="append", help="stop a specific worker (repeatable)")
    w.add_argument("--timeout", type=float, help="seconds to wait (default: config)")
    w.add_argument("--json", action="store_true", help="output JSON")
    w.set_defaults(func=cmd_worker_stop)

    w = wsub.add_parser("list", help="list registered workers")
    w.add_argument("--json", action="store_true", help="output JSON")
    w.set_defaults(func=cmd_worker_list)

    w = wsub.add_parser("run", help=argparse.SUPPRESS)  # internal
    w.add_argument("--id", required=True)
    w.add_argument("--log-file")
    w.set_defaults(func=cmd_worker_run)

    # dlq
    p = sub.add_parser("dlq", help="inspect and replay the dead letter queue")
    dsub = p.add_subparsers(dest="dlq_command", metavar="<subcommand>")

    d = dsub.add_parser("list", help="list dead jobs")
    d.add_argument("--limit", type=int, default=50)
    d.add_argument("--json", action="store_true", help="output JSON")
    d.set_defaults(func=cmd_dlq_list)

    d = dsub.add_parser("retry", help="move dead jobs back to pending")
    d.add_argument("job_id", nargs="?")
    d.add_argument("--all", action="store_true", help="retry every dead job")
    d.add_argument(
        "--keep-attempts",
        action="store_true",
        help="do not reset the attempt counter (job may die again immediately)",
    )
    d.set_defaults(func=cmd_dlq_retry)

    d = dsub.add_parser("purge", help="delete all dead jobs")
    d.add_argument("--yes", "-y", action="store_true", help="skip confirmation")
    d.set_defaults(func=cmd_dlq_purge)

    # config
    p = sub.add_parser("config", help="manage configuration")
    csub = p.add_subparsers(dest="config_command", metavar="<subcommand>")

    c = csub.add_parser("set", help="set a value")
    c.add_argument("key", choices=sorted(SETTINGS), metavar="key")
    c.add_argument("value")
    c.set_defaults(func=cmd_config_set)

    c = csub.add_parser("get", help="print one value")
    c.add_argument("key", choices=sorted(SETTINGS), metavar="key")
    c.set_defaults(func=cmd_config_get)

    c = csub.add_parser("unset", help="reset a value to its default")
    c.add_argument("key", choices=sorted(SETTINGS), metavar="key")
    c.set_defaults(func=cmd_config_unset)

    c = csub.add_parser("list", help="show all settings")
    c.add_argument("--json", action="store_true", help="output JSON")
    c.set_defaults(func=cmd_config_list)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not getattr(args, "func", None):
        # A bare group like `queuectl worker` should print that group's help.
        parser.parse_args((argv or sys.argv[1:])[:1] + ["--help"])
        return EXIT_USAGE

    store = None
    try:
        store = Store(args.data_dir)
        return args.func(args, store)
    except BrokenPipeError:
        # `queuectl list | head` closes our stdout. Exit quietly like a good
        # unix citizen: redirect stdout to devnull so interpreter shutdown
        # cannot re-raise while flushing.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        return 141  # 128 + SIGPIPE
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except UnknownSettingError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    sys.exit(main())
