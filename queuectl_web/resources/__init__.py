"""Resource handlers.

Every function here is a translation layer: parse the request, call exactly one
`Store` / `worker` method, shape the result. No SQL, no retry math, no second
lock. If a handler needs a query the core doesn't expose, the query goes on
`Store` as a tested method -- not inline here.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from queuectl.models import State
from queuectl.store import Store
from queuectl.utils import now_iso, parse_iso, utcnow
from queuectl.worker import spawn_workers, stop_workers

from ..errors import bad_request, not_found

MAX_LIMIT = 200


def _job_dict(job) -> Dict[str, Any]:
    """Wire shape for a job. Output is omitted from list views (it's large)."""
    return job.to_dict(include_output=False)


# ----------------------------------------------------------------------- stats


def get_stats(store: Store, query: Dict[str, List[str]]) -> Dict[str, Any]:
    workers = store.live_workers()
    counts = store.counts_by_state()
    return {
        "jobs": counts,
        "workers": {
            "active": len(workers),
            "busy": len([w for w in workers if w["current_job_id"]]),
            "stopping": len([w for w in workers if w["status"] == "stopping"]),
        },
        "throughput": {
            "5m": store.throughput(300),
            "1h": store.throughput(3600),
        },
        "metrics": store.metrics(),
        "backlog": counts[State.PENDING] + counts[State.FAILED],
        "server_time": now_iso(),
    }


# ------------------------------------------------------------------------ jobs


def list_jobs(store: Store, query: Dict[str, List[str]]) -> Dict[str, Any]:
    state = _one(query, "state")
    if state and state not in State.ALL:
        raise bad_request(
            f"unknown state '{state}'. Valid: {', '.join(State.ALL)}", "invalid_state"
        )
    limit = _int(query, "limit", default=50, low=1, high=MAX_LIMIT)
    q = _one(query, "q")
    cursor = _one(query, "cursor")

    # Fetch one extra row to learn whether another page exists, without a count.
    jobs = store.list_jobs(state=state, limit=limit + 1, q=q, cursor=cursor)
    has_more = len(jobs) > limit
    jobs = jobs[:limit]
    return {
        "jobs": [_job_dict(j) for j in jobs],
        "next_cursor": store.cursor_for(jobs[-1]) if (jobs and has_more) else None,
        "total": store.count_jobs(state=state, q=q),
        "server_time": now_iso(),
    }


def get_job(store: Store, job_id: str) -> Dict[str, Any]:
    job = store.get(job_id)  # raises JobNotFoundError -> 404
    data = job.to_dict(include_output=True)
    data["attempts_history"] = store.attempt_history(job_id)
    data["next_backoff_seconds"] = (
        store.next_backoff_delay(job.attempts) if job.state == State.FAILED else None
    )
    data["server_time"] = now_iso()
    return data


def create_job(store: Store, body: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise bad_request("body must be a JSON object", "invalid_job")

    known = {"id", "command", "max_retries", "priority", "timeout", "run_at", "delay"}
    unknown = set(body) - known
    if unknown:
        raise bad_request(
            f"unknown fields: {', '.join(sorted(unknown))}", "invalid_job"
        )

    command = body.get("command")
    if not command or not str(command).strip():
        raise bad_request("command is required and cannot be empty", "invalid_job")

    run_at = body.get("run_at")
    if run_at:
        try:
            parse_iso(str(run_at))
        except Exception:
            raise bad_request(
                "run_at must be an ISO-8601 UTC timestamp, e.g. 2026-07-20T10:00:00Z",
                "invalid_job",
            )

    # Store.enqueue validates the rest and raises DuplicateJobError / ValueError,
    # which errors.translate turns into 409 / 400.
    job = store.enqueue(
        command=str(command),
        job_id=body.get("id") or None,
        max_retries=_maybe_int(body, "max_retries"),
        priority=_maybe_int(body, "priority") or 0,
        timeout=_maybe_int(body, "timeout"),
        run_at=run_at or None,
        delay=float(body.get("delay") or 0),
    )
    return _job_dict(job)


# ------------------------------------------------------------------------- dlq


def list_dlq(store: Store, query: Dict[str, List[str]]) -> Dict[str, Any]:
    limit = _int(query, "limit", default=50, low=1, high=MAX_LIMIT)
    jobs = store.dlq_list(limit=limit)
    return {
        "jobs": [_job_dict(j) for j in jobs],
        "total": store.count_jobs(state=State.DEAD),
        "server_time": now_iso(),
    }


def retry_dlq_job(store: Store, job_id: str) -> Dict[str, Any]:
    job = store.dlq_retry(job_id)
    return {"job": _job_dict(job), "retried": [job_id]}


def retry_dlq_all(store: Store, body: Dict[str, Any]) -> Dict[str, Any]:
    ids = store.dlq_retry_all()
    return {"retried": ids, "count": len(ids)}


def purge_dlq_job(store: Store, job_id: str) -> Dict[str, Any]:
    store.dlq_purge(job_id=job_id)
    return {"purged": [job_id]}


# --------------------------------------------------------------------- workers


def list_workers(store: Store, query: Dict[str, List[str]]) -> Dict[str, Any]:
    store.prune_dead_workers()
    now = utcnow()
    rows = []
    for row in store.list_workers():
        started = parse_iso(row["started_at"])
        heartbeat = parse_iso(row["last_heartbeat"])
        rows.append(
            {
                "id": row["id"],
                "pid": row["pid"],
                "host": row["host"],
                "status": row["status"],
                "current_job_id": row["current_job_id"],
                "jobs_processed": row["jobs_processed"],
                "stop_requested": bool(row["stop_requested"]),
                "started_at": row["started_at"],
                "uptime_seconds": round((now - started).total_seconds(), 1),
                "heartbeat_age_seconds": round((now - heartbeat).total_seconds(), 1),
            }
        )
    return {"workers": rows, "server_time": now_iso()}


def start_workers(store: Store, body: Dict[str, Any]) -> Dict[str, Any]:
    count = _maybe_int(body, "count")
    if count is None:
        count = 1
    if count < 1 or count > 32:
        raise bad_request("count must be between 1 and 32", "invalid_worker_count")
    # spawn_workers blocks until the workers self-register (up to 5s), so the
    # response is truthful rather than optimistic.
    spawned = spawn_workers(store, count, store.data_dir)
    return {"started": spawned, "count": len(spawned)}


def stop_all_workers(store: Store, body: Dict[str, Any]) -> Dict[str, Any]:
    ids = body.get("ids") if isinstance(body, dict) else None
    known = [row["id"] for row in store.list_workers()]
    targets = list(ids) if ids else known
    missing = [w for w in targets if w not in known]
    if missing:
        raise not_found(f"unknown worker(s): {', '.join(missing)}", "worker_not_found")
    grace = float(store.config.get("shutdown-grace"))
    results = stop_workers(store, targets, grace)
    return {"stopped": results, "count": len(results)}


# ---------------------------------------------------------------------- config


def get_config(store: Store, query: Dict[str, List[str]]) -> Dict[str, Any]:
    return {"config": store.config.all(), "server_time": now_iso()}


def patch_config(store: Store, body: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(body, dict) or not body:
        raise bad_request("body must be a non-empty JSON object", "invalid_request")
    updated = {}
    for key, value in body.items():
        # Config.set does the validation and raises UnknownSettingError /
        # ValueError. Bounds checking lives in config.py, not here.
        updated[key] = store.config.set(key, str(value))
    return {"updated": updated, "config": store.config.all()}


# ----------------------------------------------------------------- retry rack


def get_retries(store: Store, query: Dict[str, List[str]]) -> Dict[str, Any]:
    limit = _int(query, "limit", default=20, low=1, high=100)
    jobs = store.upcoming_retries(limit=limit)
    return {
        "jobs": [_job_dict(j) for j in jobs],
        "total": store.count_jobs(state=State.FAILED),
        "server_time": now_iso(),
    }


# ----------------------------------------------------------------------- utils


def _one(query: Dict[str, List[str]], key: str) -> Optional[str]:
    values = query.get(key)
    if not values or not values[0].strip():
        return None
    return values[0].strip()


def _int(
    query: Dict[str, List[str]], key: str, default: int, low: int, high: int
) -> int:
    raw = _one(query, key)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise bad_request(f"{key} must be an integer", "invalid_request")
    return max(low, min(high, value))


def _maybe_int(body: Dict[str, Any], key: str) -> Optional[int]:
    if body.get(key) is None:
        return None
    try:
        return int(body[key])
    except (TypeError, ValueError):
        raise bad_request(f"{key} must be an integer", "invalid_job")
