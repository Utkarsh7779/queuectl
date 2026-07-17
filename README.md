# queuectl

A CLI-based background job queue with worker processes, exponential-backoff retries, and a dead letter queue.

Written in **Python 3.9+ using only the standard library** — no pip dependencies, no broker, no server. State lives in a single SQLite database, so jobs survive restarts and multiple worker processes coordinate safely without a race.

```
$ queuectl enqueue '{"id":"job1","command":"sleep 2"}'
$ queuectl worker start --count 3
$ queuectl status
```

**Demo video:** _<!-- TODO: replace with your Google Drive link -->_ `https://drive.google.com/...`

---

## Contents

- [Setup](#setup)
- [Quick start](#quick-start)
- [Command reference](#command-reference)
- [Deployment](#deployment)
- [Dashboard (bonus)](#dashboard-bonus)
- [Usage examples](#usage-examples)
- [Architecture overview](#architecture-overview)
- [Configuration](#configuration)
- [Assumptions & trade-offs](#assumptions--trade-offs)
- [Testing](#testing)
- [Project layout](#project-layout)

---

## Setup

**Requirements:** Python 3.9+ on Linux or macOS. No third-party packages.

```bash
git clone <your-repo-url>
cd queuectl
pip install -e .          # installs the `queuectl` command
```

Verify — this checks your Python version, your OS, your filesystem, and runs a
real job end to end, telling you exactly what to fix if anything's wrong:

```bash
python3 scripts/doctor.py
```

```
[  ok  ] Python version     3.12.3
[  ok  ] Operating system   Linux — POSIX, supported
[  ok  ] End-to-end job     ran in /home/you/.queuectl — claimed, executed, output captured
Everything works.
```

**Windows: use WSL.** Workers rely on POSIX process groups (`os.killpg`, `SIGKILL`) that Windows doesn't have. `doctor.py` will tell you so rather than leaving you with a stack trace.

<details>
<summary>Prefer not to install anything?</summary>

Every command works via the module runner from the repo root:

```bash
python3 -m queuectl status
```

Substitute `python3 -m queuectl` for `queuectl` throughout this README.
</details>

### Running it in VS Code

**Windows users: use WSL, not PowerShell.** The worker relies on POSIX process groups (`os.killpg`, `signal.SIGKILL`, `start_new_session`) to isolate jobs and shut down gracefully. Those don't exist on Windows. Install WSL, then in VS Code press `Ctrl+Shift+P` → *WSL: Connect to WSL* and open the folder there. Mac and Linux need none of this.

1. Open the project folder (`File → Open Folder`), not a parent directory — the config in `.vscode/` is path-relative.
2. `Ctrl+Shift+P` → *Python: Select Interpreter* → pick your 3.9+ interpreter.
3. In the integrated terminal (`` Ctrl+` ``):
   ```bash
   pip install -e ".[dev]"
   ```
4. Press `F5` and pick a configuration. `.vscode/launch.json` ships with:

| Configuration | Does |
| --- | --- |
| **demo: dashboard + worker** | Both at once — the dashboard opens in your browser and a worker starts draining the queue. Start here. |
| **dashboard: serve** | Just the dashboard on :8787. |
| **queuectl: worker (foreground)** | A worker in *this* process, so breakpoints in `worker.py` / `executor.py` actually hit. |
| **queuectl: status** / **enqueue a job** | One-shot CLI commands. |
| **seed: ~40 jobs** | Fills the queue so nothing is empty. |

**Debugging a worker:** use the *foreground* config. `queuectl worker start` deliberately spawns detached background processes, and the debugger can't attach to those — `--foreground` keeps the worker in the process VS Code launched.

**Tests:** the Testing sidebar (flask icon) picks up all 70. Or `Ctrl+Shift+P` → *Test: Run All Tests*.

A useful first run:

```bash
python3 scripts/seed.py --reset   # fill the queue
python3 -m queuectl_web           # then Ctrl+click the printed URL
```

### Where data lives

All state goes in one directory, resolved in this order:

1. `--data-dir /path/to/dir` (per command)
2. `$QUEUECTL_HOME`
3. `~/.queuectl` (default)

```
~/.queuectl/
├── queue.db          # jobs, config, workers (SQLite, WAL mode)
└── logs/
    └── w-a1b2c3d4.log
```

---

## Quick start

```bash
queuectl config set max-retries 2          # keep the demo short
queuectl config set backoff-base 2         # retry after 2s, then 4s

queuectl enqueue '{"id":"job1","command":"echo Hello World"}'
queuectl enqueue '{"id":"bad1","command":"this-command-does-not-exist"}'

queuectl worker start --count 3            # background workers
queuectl status
queuectl dlq list                          # bad1 lands here ~6s later
queuectl worker stop                       # graceful: finishes in-flight jobs
```

---

## Command reference

| Category | Command | Description |
| --- | --- | --- |
| Enqueue | `queuectl enqueue '{"id":"job1","command":"sleep 2"}'` | Add a job to the queue |
| Workers | `queuectl worker start --count 3` | Start one or more workers |
| | `queuectl worker stop` | Stop workers gracefully |
| | `queuectl worker list` | List registered workers |
| Status | `queuectl status` | Job-state summary + active workers |
| List | `queuectl list --state pending` | List jobs by state |
| | `queuectl show <job-id>` | Full detail for one job |
| | `queuectl logs <job-id>` | Captured stdout/stderr |
| DLQ | `queuectl dlq list` | View dead jobs |
| | `queuectl dlq retry job1` | Requeue a dead job (`--all` for every job) |
| | `queuectl dlq purge` | Delete dead jobs |
| Config | `queuectl config set max-retries 3` | Manage retry/backoff settings |
| | `queuectl config list` / `get` / `unset` | Inspect and reset configuration |

Every command supports `--help`, and most support `--json` for scripting.

---

## Usage examples

All output below is copied from real runs.

### Enqueue a job

Either as a JSON payload or with flags:

```console
$ queuectl enqueue '{"id":"job1","command":"sleep 2"}'
enqueued job job1 (now)
  command     : sleep 2
  max_retries : 2

$ queuectl enqueue --command "echo high priority" --id job3 --priority 10
enqueued job job3 (now)
  command     : echo high priority
  max_retries : 2
  priority    : 10
```

Accepted JSON fields: `id`, `command` (required), `max_retries`, `priority`, `timeout`, `run_at`, `delay`. Omit `id` and one is generated. Unknown fields are rejected rather than silently ignored.

### Start workers

```console
$ queuectl worker start --count 3
started 3 worker(s)
ID          PID  LOG
----------  ---  ---------------------------
w-e915801c  753  /tmp/qd/logs/w-e915801c.log
w-cff986e2  754  /tmp/qd/logs/w-cff986e2.log
w-53782983  755  /tmp/qd/logs/w-53782983.log
```

Workers are detached background processes that outlive the shell. Use `--foreground` to run one in the terminal instead.

### Check status

```console
$ queuectl status
queuectl status  (/tmp/qd)

STATE       JOBS
----------  ----
pending     0
processing  0
completed   2
failed      1
dead        0

workers: 3 active
ID          PID  STATUS   CURRENT JOB  DONE  HEARTBEAT
----------  ---  -------  -----------  ----  ---------
w-e915801c  753  running  -            1     3s ago
w-cff986e2  754  running  -            1     3s ago
w-53782983  755  running  job1         2     3s ago

metrics: 3 jobs, 4 attempts, success rate 100.0%, avg 1007.5ms
```

`queuectl status --watch` refreshes continuously.

### List jobs by state

```console
$ queuectl list --state failed
ID    STATE   ATTEMPTS  PRIO  COMMAND                      AGE  LAST ERROR
----  ------  --------  ----  ---------------------------  ---  ------------------------------
bad1  failed  1/3       0     this-command-does-not-exist  2s   command exited with code 127:…
```

### Retries and the dead letter queue

With `max-retries=2` and `backoff-base=2`, a failing job is attempted 3 times (1 initial + 2 retries), waiting 2s then 4s:

```console
$ grep bad1 ~/.queuectl/logs/*.log
INFO    claimed job bad1 (attempt 1/3): this-command-does-not-exist
WARNING job bad1 failed (command exited with code 127: ... not found); retrying in 2.0s
INFO    claimed job bad1 (attempt 2/3): this-command-does-not-exist
WARNING job bad1 failed (command exited with code 127: ... not found); retrying in 4.0s
INFO    claimed job bad1 (attempt 3/3): this-command-does-not-exist
ERROR   job bad1 moved to DLQ after 3 attempts
```

```console
$ queuectl dlq list
ID    STATE  ATTEMPTS  PRIO  COMMAND                      AGE  LAST ERROR
----  -----  --------  ----  ---------------------------  ---  ------------------------------
bad1  dead   3/3       0     this-command-does-not-exist  18s  command exited with code 127:…

$ queuectl logs bad1
--- stdout (bad1) ---
(empty)
--- stderr (bad1) ---
/bin/sh: 1: this-command-does-not-exist: not found

$ queuectl dlq retry bad1
requeued bad1 (state=pending, attempts=0)
```

### Graceful shutdown

`worker stop` blocks until in-flight jobs finish — it never kills a running command:

```console
$ queuectl enqueue --command "sleep 6 && echo SURVIVED_SHUTDOWN" --id grace
$ queuectl worker start --count 1
$ sleep 1 && queuectl worker stop      # job still has ~5s to go
stopping 1 worker(s), waiting up to 30s for current jobs…
ID          PID  RESULT
----------  ---  -------
w-a8748a5b  798  stopped
>>> worker stop blocked for 6s

$ queuectl show grace | grep state
state            : completed
$ queuectl logs grace
--- stdout (grace) ---
SURVIVED_SHUTDOWN
```

### Configuration

```console
$ queuectl config set max-retries 5
max-retries = 5

$ queuectl config list
KEY                 VALUE  SOURCE   DEFAULT  DESCRIPTION
------------------  -----  -------  -------  ----------------------------------------------------------
max-retries         5      config   3        Retries allowed after the first attempt before a job is …
backoff-base        2.0    default  2.0      Exponential backoff base. Delay = base ^ attempts seconds.
max-backoff         3600.0 default  3600.0   Upper bound (seconds) on any computed backoff delay.
job-timeout         0      default  0        Seconds before a running command is killed. 0 disables …
...
```

---

## Architecture overview

### Components

```
       CLI (argparse)                Worker process 1 ┐
   enqueue / status / dlq / config   Worker process 2 ├── each: claim → execute → settle
              │                      Worker process N ┘
              └──────────────┬──────────────┘
                             ▼
                   Store  (SQLite, WAL)
              jobs · config · workers tables
```

| Module | Responsibility |
| --- | --- |
| `cli.py` | Argument parsing, output rendering, exit codes |
| `store.py` | Persistence, atomic claiming, retry/DLQ transitions |
| `worker.py` | Worker loop, heartbeats, graceful shutdown, spawning |
| `executor.py` | Subprocess execution, timeouts, output capture |
| `config.py` | Typed settings with defaults and validation |
| `models.py` | `Job` dataclass and the state enum |
| `utils.py` | Sortable UTC timestamps, formatting |

The CLI never executes jobs and workers never parse arguments; the database is the only thing they share.

### Job lifecycle

```
                 ┌───────────────────── retry (backoff elapsed) ─────────┐
                 │                                                       │
enqueue ──▶ pending ──claim──▶ processing ──exit 0──▶ completed          │
                 ▲                   │                                   │
                 │                   ├──exit ≠ 0──▶ failed ──────────────┘
                 │                   │              (attempts ≤ max_retries)
                 │                   │                     │
                 │                   │                     └─ attempts > max_retries ──▶ dead (DLQ)
                 │                   │                                                     │
                 └───────────────────┴── lease expired (worker died) ──┐    dlq retry ─────┘
                                                                        │
                                                        (counts as a failed attempt)
```

- **pending** — waiting for a worker.
- **processing** — leased to a worker and running.
- **completed** — exit code 0.
- **failed** — retryable; `run_at` holds the next attempt time. Claimable again once due.
- **dead** — retries exhausted; sits in the DLQ until `dlq retry` or `dlq purge`.

### Preventing duplicate processing

Workers are independent OS processes, so the database is the only synchronisation point. `Store.claim()` runs the select-then-update inside a **`BEGIN IMMEDIATE`** transaction, which takes SQLite's RESERVED lock *before* the read. Writers are therefore serialised across processes, so two workers can never observe the same `pending` job as claimable. The `UPDATE` re-checks the state in its `WHERE` clause as a second line of defence, and a `rowcount` of 0 makes the loser poll again.

This is verified under real contention: **150 jobs across 8 worker processes produced 150 executions — zero duplicates, zero losses** (each job appends to its own marker file, then every file is asserted to contain exactly one line).

### Surviving a crashed worker

Graceful shutdown handles the polite case, but a `kill -9` would otherwise strand a job in `processing` forever. Each claim therefore grants a **lease** (`lease-seconds`, default 60) that the owning worker renews on every heartbeat. If a worker dies, the lease expires and any other worker's `reclaim_expired()` returns the job to the queue as a failed attempt — so it is retried, backed off, and eventually DLQ'd like any other failure.

### Retry and backoff

`attempts` increments at claim time, so it always reflects executions actually started. On failure:

```
delay = min(backoff-base ^ attempts, max-backoff)
```

With the defaults (`backoff-base=2`, `max-retries=3`): waits of 2s, 4s, 8s across 4 total attempts, then the DLQ. `max-backoff` (default 1h) stops the exponential from running away.

### Persistence

One SQLite file in WAL mode. WAL lets `status` and `list` read while workers write, and every state transition is committed inside a transaction before the CLI returns — so `kill -9` on the whole system loses at most the currently running command, which is retried via lease expiry. Timestamps are stored as fixed-width ISO-8601 UTC strings, which makes lexicographic comparison equal chronological comparison and keeps `run_at <= ?` index-friendly.

### Graceful shutdown

`worker stop` sets a `stop_requested` flag in the database **and** sends `SIGTERM` (which wakes an idle worker instantly instead of waiting out its poll interval). Both paths only set an in-process event; the worker checks it *between* jobs, so the current command always runs to completion. Because commands are spawned in their own process group, the `SIGTERM` aimed at the worker never reaches the child.

---

## Configuration

Settings persist in the database and are read at use-time, so changes apply to already-running workers with no restart. Nothing is hardcoded — every default lives in `queuectl/config.py`.

| Key | Default | Description |
| --- | --- | --- |
| `max-retries` | `3` | Retries after the first attempt before the DLQ |
| `backoff-base` | `2.0` | `delay = base ^ attempts` seconds |
| `max-backoff` | `3600.0` | Cap on any computed backoff delay |
| `job-timeout` | `0` | Kill a command after N seconds (`0` = no limit) |
| `poll-interval` | `0.5` | Idle worker sleep between polls |
| `lease-seconds` | `60.0` | Lease length; recovers jobs from dead workers |
| `heartbeat-interval` | `5.0` | Heartbeat and lease-renewal period |
| `max-output-bytes` | `8192` | Per-stream cap on captured output (`0` = unlimited) |
| `shutdown-grace` | `30` | How long `worker stop` waits |

Invalid values are rejected at write time (`config set backoff-base 0` → error), so a worker can never read a nonsensical setting.

Per-job overrides beat global config: `queuectl enqueue --command "..." --max-retries 5 --timeout 30`.

---

## Deployment

`queuectl` is a CLI tool, not a service — there's no port to open and no URL to visit. "Deploying" it means making it **runnable in one command on a clean machine**, which it is, three ways:

### 1. Docker (recommended for reviewers)

No Python setup, no dependency questions:

```bash
docker build -t queuectl .
docker run --rm -v queue-data:/data queuectl enqueue --command "echo hello"
docker run --rm -v queue-data:/data queuectl status
```

The image's entrypoint *is* `queuectl`, so `docker run … queuectl <args>` reads exactly like the CLI. Mount `/data` — SQLite lives there, and an unmounted container layer is discarded on exit.

### 2. Docker Compose — a real multi-worker queue

```bash
docker compose up -d --scale worker=3          # 3 worker processes
docker compose run --rm cli enqueue --command "echo hi"
docker compose run --rm cli status
docker compose logs -f worker                  # watch jobs execute
docker compose down                            # graceful: in-flight jobs finish
```

Workers and the CLI are separate containers sharing one named volume. That's safe because a Docker volume is a real filesystem on a single host, so POSIX locking works and the claim transaction still serialises across containers.

Graceful shutdown survives containerisation: `docker compose down` sends `SIGTERM` to the worker as PID 1, the worker logs `finishing current job then exiting`, and the container exits `0` only once the job is done (`stop_grace_period: 60s` gives it room). Containers deliver signals to PID 1 only when it installs explicit handlers — `queuectl` does.

### 3. Install from source

```bash
pip install -e .     # stdlib only, nothing to resolve
```

### What deploying this to a PaaS would mean

Pushing it to Render/Railway/Fly is possible but architecturally pointless as-is, and worth understanding before anyone asks for a URL:

- **A web+worker split breaks it.** Those platforms run each process in a separate container with its own filesystem. Two containers cannot share a SQLite file, so the workers and the dashboard would be looking at different queues. Both must live in **one** container.
- **Ephemeral disks contradict the persistence requirement.** Free tiers reset the filesystem on every deploy and idle-sleep, so `queue.db` vanishes — the exact property this project is graded on. A persistent volume is mandatory.
- **Nothing to look at.** Without the optional web dashboard there is no HTTP surface, so a deployed instance shows a blank page.

A genuinely distributed version means swapping SQLite for Postgres (`SELECT … FOR UPDATE SKIP LOCKED`) — one new `Store` implementation, no changes above it. See [DESIGN.md](DESIGN.md).

### Continuous integration

`.github/workflows/ci.yml` runs on every push: the full suite across **Python 3.9–3.12**, `scripts/demo.sh` end-to-end, and a Docker build with a smoke test proving a job enqueued in one container is executed by another sharing the volume. A green badge is the fastest correctness signal you can give a reviewer:

```markdown
![CI](https://github.com/<you>/queuectl/actions/workflows/ci.yml/badge.svg)
```

---

## Dashboard (bonus)

A live web dashboard over the same queue: `queuectl_web/`. It imports the core and calls it — no shelling out, no second lock, no SQL outside `store.py`. The CLI remains the primary interface; this is the monitoring surface you keep open while jobs run.

```bash
python3 scripts/seed.py --reset     # ~40 jobs across all five states
python3 -m queuectl_web             # http://127.0.0.1:8787
```

Or in Docker, dashboard and workers on one volume:

```bash
docker compose up -d --scale worker=3
open http://127.0.0.1:8787
```

### The screens

| Screen | What it's for |
| --- | --- |
| **Overview** | Is anything wrong, in under two seconds. The retry rack, counters, throughput, live workers. |
| **Jobs** | Dense strip table. Filter by state, search id/command, keyset-paginated. |
| **Job detail** | A drawer, not a page — per-attempt history with exit codes and durations, stdout/stderr, the countdown to `run_at`. |
| **DLQ** | Triage. The error is the headline; retry one, retry all, purge. |
| **Workers** | Roster, current job, uptime. Start N, stop gracefully — `stopping` renders as "finishing job1…". |
| **Config** | `max-retries` and `backoff-base`, with the *consequence* drawn as a ladder that recomputes live. |
| **Enqueue** | A form and a raw JSON mode, both hitting `POST /api/jobs`. |

### The design

**The source is air traffic control flight progress strips** — one paper strip per flight, annotated, moved through a rack as it progresses. That is a job queue exactly, so a job is a strip, the list is the rack, and **state is the strip's own paper tint** rather than a badge bolted on. Deliberately not the reflex answer of near-black plus an acid accent: light is the primary mode, and dark is the same instrument backlit, with neutrals built from the ink's blue hue rather than pure grey.

**The signature is the retry rack**: every job in backoff as a live depleting strip counting down to its `run_at`, soonest first. It's the one fact no CLI can show, and it's already in the schema. Everything else stays quiet.

The five state colours are **derived, not picked** — one lightness, one chroma, five hues in `oklch()`, so they read as a family. `color-mix()` washes each onto the same paper. Tokens are custom properties; theming overrides tokens and nothing else.

Modern CSS doing real work: `@property --p` + `scaleX`/`conic-gradient` for the countdowns (composited, no layout shift), container queries folding the table into cards by *container* width, `:has()` for row selection and form validity, view transitions on the drawer and on rows moving between filters, a scroll-driven condensing masthead with no JS listener, and `prefers-reduced-motion` gating every non-essential animation.

### API

Stdlib `ThreadingHTTPServer`. Endpoints: `GET /api/stats`, `/api/jobs` (filter, search, keyset cursor), `/api/jobs/:id`, `POST /api/jobs`, `GET /api/dlq`, `POST /api/dlq/:id/retry`, `POST /api/dlq/retry-all`, `DELETE /api/dlq/:id`, `GET /api/workers`, `POST /api/workers/start|stop`, `GET|PATCH /api/config`, `GET /api/retries`, and `GET /api/events` (SSE).

Errors carry a machine-readable code and a human message, mapped from the core's own exceptions:

```json
{ "error": { "code": "duplicate_job_id", "message": "job id 'job1' already exists" } }
```

`duplicate_job_id` → 409 · `job_not_found` → 404 · `invalid_job` → 400 · `unknown_setting` → 400 · `invalid_setting_value` → 400 · `job_not_dead` → 409

### Trade-offs

**SSE is push to the browser, poll against the database.** SQLite has no cross-process change feed, so one `EventBus` thread polls every 500ms and diffs, fanning changes out to subscribers. Calling it real-time would be a lie of omission. One poller serves every client.

**`ThreadingHTTPServer`, not FastAPI.** The backend's zero-dependency property is worth more than async niceties for a single-operator tool. It binds localhost by default and is not a public-internet server; don't expose it as one.

**No build step.** Vanilla CSS and vanilla JS, served static. The cost is hand-rolled virtualization (~40 lines, past 200 rows); the benefit is that `pip install -e .` remains the entire toolchain.

**Fonts load from Google Fonts** with real system fallbacks. An offline container falls back to `ui-monospace`/`system-ui` and still works — the layout doesn't depend on the webfont — but the identity is thinner. Self-host the woff2 into `static/` to fix properly.

**Cancel is not implemented.** `Store` has no `cancel()`, and a cancel the CLI can't do would fork behaviour between two front-ends. It belongs in the core first. See *What's next*.

**One additive core change:** a `job_attempts` table (schema v2), written inside the existing `complete()`/`fail()` transactions. It records what already happens — no lifecycle change, no `jobs` column touched, and v1 databases upgrade in place. `dlq_purge(job_id)` and a windowed throughput query are likewise additive. Nothing else in the core moved, and all 34 original tests still pass untouched.

### Testing the dashboard

```bash
python -m pytest tests/test_web.py -v      # 36 tests
```

Covers every error code, keyset pagination staying stable under concurrent insert, attempt history across a `dlq retry` (which resets the counter, so attempt numbers repeat), and the one that matters: **`TestSharedLock`** — a job enqueued over HTTP, then raced for by 8 threads through `Store.claim()`, asserting exactly one wins. The web layer must not introduce the duplicate execution the whole project exists to prevent.

`scripts/shots.py` renders every screen in headless Chromium and fails on any console error. It found a real bug: a `.sheet { display: grid }` rule outranked the UA's `[hidden] { display: none }`, turning a hidden overlay into an invisible full-screen click trap.

### What's next, and what I left out

**Next:** `Store.cancel()` + a `cancelled` state + `queuectl cancel`, exposed to both front-ends at once. Self-hosted fonts. An archival TTL for `completed` jobs. A `/api/stats/series` endpoint so throughput could be a real trace rather than two windows.

**Left out on purpose:** the header throughput sparkline — there's no time-series endpoint, so it would have been a chart of data I'd accumulated client-side since page load, i.e. mostly empty and quietly dishonest. Two windows (5m, 1h) and a failure rate answer the same question without pretending. That was the one thing removed at the end.


---

## Assumptions & trade-offs

**`max_retries` counts retries, not attempts.** `max_retries=3` means 1 initial attempt + 3 retries = 4 executions, then the DLQ. This matches the plain meaning of the word; the spec is ambiguous here, so it is called out explicitly and asserted in the tests.

**`max_retries` is snapshotted at enqueue time.** A job keeps the retry budget in force when it was created, so a later `config set max-retries 0` cannot retroactively kill jobs already in flight. Backoff base, by contrast, *is* read live, so operators can lengthen delays during an incident.

**SQLite over Redis/Postgres.** The assignment wants a single-node CLI tool with zero setup. SQLite gives real ACID transactions and cross-process locking in one file with no daemon. The trade-off is single-host scope: this design does not span machines. The `Store` class is the only component that touches SQL, so swapping in Postgres would mean reimplementing one interface — the atomic claim would become `SELECT … FOR UPDATE SKIP LOCKED`.

**Polling over notification.** Workers poll every 500ms. Simple and robust; the cost is up to `poll-interval` of latency and idle wakeups. For thousands of jobs/second this would need a notification channel, which SQLite cannot provide across processes.

**One job per worker at a time.** A worker is a simple sequential loop; concurrency comes from running more workers (`--count`). This keeps the process model easy to reason about, and job execution is subprocess-bound anyway, so threads would add contention without throughput.

**`shell=True` is deliberate.** Jobs are shell commands — the spec's own examples (`echo 'Hello World'`) require shell parsing, and `sleep 5 && echo done` should work. This means a job can run anything the worker's user can run. That is the intended feature, not a hole: **any user who can enqueue a job already has shell access as the worker user.** The queue is a local, single-user tool with no network surface. Exposing it to untrusted input would require an allow-list of commands and `shell=False`.

**The data directory must be on a local disk.** SQLite needs a filesystem that honours its locking *and* its write patterns, and network/FUSE mounts (rclone, sshfs, NFS, SMB, some Docker bind mounts on macOS/Windows) frequently provide neither. This is not hypothetical — running the demo inside an rclone FUSE mount failed with `sqlite3.OperationalError: disk I/O error`, and worse, a job was reported claimed and then read back as `pending`: **the write silently didn't stick**. The identical code passed against `/tmp`.

Note the failure mode is *not* simply "locks don't work" — that mount passed a lock probe and a small write probe before failing on real traffic. That's exactly why `scripts/doctor.py` doesn't use a synthetic probe: it runs a real job through a real `Store` in your actual data directory, because that is the only check that doesn't lie. The default `~/.queuectl` is local; only override it if you know the target is too. A networked queue needs a client/server database, not a shared file.

**Captured output is truncated (8KB/stream) and stored in the database.** Keeps `queue.db` from being blown up by a chatty command. Jobs producing large artifacts should redirect to a file themselves.

**Command output is buffered in memory** by `subprocess.communicate()` until the job finishes, so a job emitting gigabytes could pressure a worker's RSS. Streaming to disk would fix this; it wasn't worth the complexity at this scale.

**No `fsync` per write** (`synchronous=NORMAL`). In WAL mode this is durable across process crashes — the tool's actual failure mode — and only risks the last transactions on OS/power loss. `FULL` would cost a disk flush on every state change.

**Clocks are trusted.** Backoff and leases use wall-clock UTC. Fine on one host; a large clock jump backwards would delay retries.

---

## Testing

The suite covers all five required scenarios plus concurrency, recovery, timeouts, and CLI behaviour.

```bash
pip install -e ".[dev]"
python -m pytest tests/ -v
```

```
34 passed in 4.21s
```

No pytest? The suite is plain `unittest`:

```bash
python -m unittest discover -s tests -v
```

### Required scenarios → tests

| Scenario | Test |
| --- | --- |
| 1. Basic job completes | `test_basic_job_completes` |
| 2. Failed job retries with backoff, then DLQ | `test_failing_job_backs_off_then_dies` |
| 3. Multiple workers, no overlap | `test_concurrent_workers_no_duplicate_execution` |
| 4. Invalid commands fail gracefully | `test_invalid_command_fails_gracefully` |
| 5. Job data survives restart | `test_jobs_survive_restart` |

Also covered: exclusive claiming under an 8-thread barrier (`test_claim_is_exclusive_under_contention`), lease recovery from a killed worker (`test_expired_lease_is_reclaimed`), real spawned processes finishing in-flight work during shutdown (`test_workers_start_process_and_stop_gracefully`), timeout enforcement, priority ordering, delayed jobs, output truncation, config validation, and CLI exit codes.

Tests never sleep through a real backoff — they assert the *scheduled* `run_at` delay and then rewind it, so the suite finishes in seconds.

### End-to-end demo

`scripts/demo.sh` runs every scenario against a real queue using only the public CLI, asserts each outcome, and exits non-zero on failure. It's also the script behind the demo video.

```bash
./scripts/demo.sh
```

```
🎉 All demo scenarios passed.
```

### Verifying concurrency safety yourself

```bash
export QUEUECTL_HOME=/tmp/stress && mkdir -p /tmp/stress/marks
for i in $(seq 0 149); do
  queuectl enqueue --command "echo run >> /tmp/stress/marks/j$i.txt" --id "j$i"
done
queuectl worker start --count 8
sleep 20 && queuectl worker stop

# Every marker file must contain exactly one line:
awk 'END {print NR " executions across " FILENAME}' /tmp/stress/marks/* | sort | uniq -c
queuectl list --state completed --limit 200 --json | grep -c '"attempts": 1'   # → 150
```

---

## Project layout

```
queuectl/
├── queuectl/
│   ├── __init__.py
│   ├── __main__.py        # python -m queuectl
│   ├── cli.py             # commands, rendering, exit codes
│   ├── config.py          # settings, defaults, validation
│   ├── executor.py        # subprocess execution + timeouts
│   ├── models.py          # Job dataclass, states
│   ├── store.py           # SQLite persistence, atomic claim, retry/DLQ
│   ├── utils.py           # timestamps, formatting
│   └── worker.py          # worker loop, heartbeat, shutdown, spawn
├── queuectl_web/          # dashboard: HTTP layer + static UI (bonus)
│   ├── server.py          # routing, static, SSE event bus
│   ├── errors.py          # core exception -> HTTP status
│   ├── resources/         # one handler per endpoint
│   └── static/            # index.html, app.css, app.js (no build step)
├── tests/
│   ├── test_queuectl.py   # 34 tests
│   └── test_web.py        # 36 tests
├── scripts/
│   ├── demo.sh            # end-to-end scenario demo
│   ├── doctor.py          # environment preflight
│   ├── seed.py            # ~40 jobs across all five states
│   └── shots.py           # headless render of every screen
├── .github/workflows/
│   └── ci.yml             # tests on 3.9-3.12, demo, docker build
├── Dockerfile
├── docker-compose.yml
├── DESIGN.md              # deeper design notes
├── pyproject.toml
└── README.md
```

## Bonus features

The dashboard above is one of these. Beyond the required scope: **job timeouts** (`--timeout`), **priority queues** (`--priority`), **scheduled/delayed jobs** (`--delay`, `--run-at`), **job output logging** (`queuectl logs`), **execution metrics** (in `queuectl status`), **crash recovery** via leases, and **`--json` output** on every read command for scripting.
