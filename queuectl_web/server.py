"""HTTP server for the queuectl dashboard.

Stdlib only, deliberately: the queue core has zero dependencies and that is a
property worth keeping. This serves one operator on localhost or inside Docker
-- it is not a public-internet server, and `ThreadingHTTPServer` should not be
exposed as one.

On SSE honesty: the stream is genuine push toward the browser, but SQLite has
no cross-process change feed, so `EventBus` polls the database on an interval
and diffs. One poller thread serves every connected client; clients only hold a
queue. Calling this "real-time" would be a lie of omission -- it's fast polling
with a push-shaped API.
"""

from __future__ import annotations

import json
import mimetypes
import os
import queue
import re
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from queuectl.store import Store, default_data_dir

from . import resources
from .errors import ApiError, not_found, translate

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# (method, compiled path, handler, kind)
Route = Tuple[str, "re.Pattern[str]", Callable, str]


def _p(pattern: str) -> "re.Pattern[str]":
    return re.compile("^" + pattern + "$")


ROUTES: List[Route] = [
    ("GET", _p(r"/api/stats"), resources.get_stats, "query"),
    ("GET", _p(r"/api/jobs"), resources.list_jobs, "query"),
    ("POST", _p(r"/api/jobs"), resources.create_job, "body"),
    ("GET", _p(r"/api/jobs/([^/]+)"), resources.get_job, "path"),
    ("GET", _p(r"/api/dlq"), resources.list_dlq, "query"),
    ("POST", _p(r"/api/dlq/retry-all"), resources.retry_dlq_all, "body"),
    ("POST", _p(r"/api/dlq/([^/]+)/retry"), resources.retry_dlq_job, "path"),
    ("DELETE", _p(r"/api/dlq/([^/]+)"), resources.purge_dlq_job, "path"),
    ("GET", _p(r"/api/workers"), resources.list_workers, "query"),
    ("POST", _p(r"/api/workers/start"), resources.start_workers, "body"),
    ("POST", _p(r"/api/workers/stop"), resources.stop_all_workers, "body"),
    ("GET", _p(r"/api/config"), resources.get_config, "query"),
    ("PATCH", _p(r"/api/config"), resources.patch_config, "body"),
    ("GET", _p(r"/api/retries"), resources.get_retries, "query"),
]


class EventBus:
    """Polls the store, diffs, and fans changes out to SSE subscribers."""

    def __init__(self, data_dir: str, interval: float = 0.5):
        self.data_dir = data_dir
        self.interval = interval
        self._subscribers: List["queue.Queue[str]"] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True, name="eventbus")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def subscribe(self) -> "queue.Queue[str]":
        q: "queue.Queue[str]" = queue.Queue(maxsize=100)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: "queue.Queue[str]") -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _publish(self, event: str, data: Any) -> None:
        payload = f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"
        with self._lock:
            targets = list(self._subscribers)
        for q in targets:
            try:
                q.put_nowait(payload)
            except queue.Full:
                # A stalled client must never slow the bus or the workers.
                pass

    def _loop(self) -> None:
        store = Store(self.data_dir)  # own thread => own connection
        jobs_seen: Dict[str, str] = {}
        workers_seen: Dict[str, str] = {}
        config_seen: Optional[str] = None
        first_pass = True
        try:
            while not self._stop.wait(self.interval):
                try:
                    # --- jobs: fingerprint = updated_at, so any transition fires
                    rows = store.conn.execute(
                        "SELECT id, state, updated_at FROM jobs "
                        "ORDER BY updated_at DESC LIMIT 500"
                    ).fetchall()
                    current = {r["id"]: r["updated_at"] for r in rows}
                    if not first_pass:
                        for row in rows:
                            if jobs_seen.get(row["id"]) != row["updated_at"]:
                                self._publish(
                                    "job.updated",
                                    {"id": row["id"], "state": row["state"]},
                                )
                        for job_id in set(jobs_seen) - set(current):
                            self._publish("job.removed", {"id": job_id})
                    jobs_seen = current

                    # --- workers
                    wrows = store.list_workers()
                    wcurrent = {
                        r["id"]: f"{r['status']}:{r['current_job_id']}:"
                        f"{r['jobs_processed']}"
                        for r in wrows
                    }
                    if not first_pass and wcurrent != workers_seen:
                        self._publish("worker.updated", {"count": len(wrows)})
                    workers_seen = wcurrent

                    # --- config
                    cfg = json.dumps(store.all_config_values(), sort_keys=True)
                    if not first_pass and cfg != config_seen:
                        self._publish("config.updated", {})
                    config_seen = cfg

                    first_pass = False
                except Exception:
                    # A transient DB hiccup must not kill the stream.
                    pass
        finally:
            store.close()


class Handler(BaseHTTPRequestHandler):
    server_version = "queuectl-web"
    protocol_version = "HTTP/1.1"

    # Injected by serve()
    store: Store
    bus: EventBus

    def log_message(self, fmt: str, *args) -> None:
        if os.environ.get("QUEUECTL_WEB_VERBOSE"):
            super().log_message(fmt, *args)

    # ---------------------------------------------------------------- helpers

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_payload(self, err: ApiError) -> None:
        self._send_json(err.to_dict(), status=err.status)

    def _read_body(self) -> Any:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode() or "{}")
        except json.JSONDecodeError as exc:
            raise ApiError(400, "invalid_json", f"body is not valid JSON: {exc}")

    # ----------------------------------------------------------------- verbs

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/events":
            return self._serve_sse()
        if parsed.path.startswith("/api/"):
            return self._dispatch("GET", parsed)
        return self._serve_static(parsed.path)

    def do_POST(self) -> None:
        self._dispatch("POST", urlparse(self.path))

    def do_PATCH(self) -> None:
        self._dispatch("PATCH", urlparse(self.path))

    def do_DELETE(self) -> None:
        self._dispatch("DELETE", urlparse(self.path))

    # -------------------------------------------------------------- dispatch

    def _dispatch(self, method: str, parsed) -> None:
        try:
            for route_method, pattern, handler, kind in ROUTES:
                match = pattern.match(parsed.path)
                if not match:
                    continue
                if route_method != method:
                    continue
                if kind == "query":
                    result = handler(self.store, parse_qs(parsed.query))
                elif kind == "body":
                    result = handler(self.store, self._read_body())
                else:
                    result = handler(self.store, *match.groups())
                status = 201 if (method == "POST" and parsed.path == "/api/jobs") else 200
                return self._send_json(result, status=status)

            allowed = [
                m for m, p, _, _ in ROUTES if p.match(parsed.path) and m != method
            ]
            if allowed:
                raise ApiError(
                    405,
                    "method_not_allowed",
                    f"{method} not allowed here; try {', '.join(allowed)}",
                )
            raise not_found(f"no route for {method} {parsed.path}", "route_not_found")
        except Exception as exc:
            err = translate(exc)
            if err.status >= 500:
                traceback.print_exc()
            self._send_error_payload(err)

    # ------------------------------------------------------------------- sse

    def _serve_sse(self) -> None:
        q = self.bus.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(b"retry: 2000\n\n")
            self.wfile.flush()

            last_ping = time.monotonic()
            while True:
                try:
                    payload = q.get(timeout=1.0)
                    self.wfile.write(payload.encode())
                    self.wfile.flush()
                except queue.Empty:
                    # Comment frames keep proxies and the client from timing out.
                    if time.monotonic() - last_ping > 15:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        last_ping = time.monotonic()
        except (BrokenPipeError, ConnectionResetError):
            pass  # client navigated away; normal
        finally:
            self.bus.unsubscribe(q)

    # ---------------------------------------------------------------- static

    def _serve_static(self, path: str) -> None:
        if path in ("/", ""):
            path = "/index.html"
        # The dashboard is a hash-router SPA, so any unknown non-asset path is
        # the app itself.
        candidate = os.path.normpath(os.path.join(STATIC_DIR, path.lstrip("/")))
        if not candidate.startswith(STATIC_DIR):
            return self._send_error_payload(not_found("nope", "not_found"))
        if not os.path.isfile(candidate):
            candidate = os.path.join(STATIC_DIR, "index.html")
        if not os.path.isfile(candidate):
            return self._send_error_payload(
                not_found("dashboard assets are missing", "static_missing")
            )

        ctype = mimetypes.guess_type(candidate)[0] or "application/octet-stream"
        with open(candidate, "rb") as fh:
            body = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)


def build_server(
    host: str, port: int, data_dir: Optional[str] = None, interval: float = 0.5
) -> Tuple[ThreadingHTTPServer, EventBus]:
    resolved = os.path.abspath(data_dir or default_data_dir())
    store = Store(resolved)
    bus = EventBus(resolved, interval=interval)

    handler = type("BoundHandler", (Handler,), {"store": store, "bus": bus})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd, bus


def serve(host: str = "127.0.0.1", port: int = 8787, data_dir: Optional[str] = None):
    httpd, bus = build_server(host, port, data_dir)
    bus.start()
    print(f"queuectl dashboard  http://{host}:{port}")
    print(f"queue data          {os.path.abspath(data_dir or default_data_dir())}")
    print("Ctrl-C to stop")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping")
    finally:
        bus.stop()
        httpd.shutdown()
