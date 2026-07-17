#!/usr/bin/env python3
"""Check that this machine can actually run queuectl, and say why if not.

    python3 scripts/doctor.py

Every check here corresponds to a real way this project can fail on a machine
that isn't the one it was written on. Each failure prints what to do about it,
not just that something went wrong.
"""

from __future__ import annotations

import os
import platform
import shutil
import sqlite3
import sys

OK, WARN, FAIL = "PASS", "WARN", "FAIL"
results = []

BAD_FS = (
    "queuectl could not run a job in its own data directory.\n"
    "     If that is a network or FUSE mount (rclone, sshfs, NFS, SMB, or a\n"
    "     Docker bind mount on macOS/Windows), SQLite cannot write reliably\n"
    "     there -- jobs appear to be claimed and then silently vanish.\n"
    "     Fix: put the queue on a real local disk:\n"
    "       export QUEUECTL_HOME=$HOME/.queuectl"
)


def check(name, status, detail, fix=None):
    results.append((name, status, detail, fix))


# --------------------------------------------------------------- 1. python
v = sys.version_info
if v >= (3, 9):
    check("Python version", OK, f"{platform.python_version()}")
else:
    check(
        "Python version",
        FAIL,
        f"{platform.python_version()} — too old",
        "queuectl needs Python 3.9 or newer. Install it and re-select your interpreter.",
    )

# --------------------------------------------------------------- 2. platform
# The big one. Workers isolate each job in its own process group so a SIGTERM
# to the worker doesn't kill the running job. Windows has none of that.
if os.name == "posix":
    check("Operating system", OK, f"{platform.system()} — POSIX, supported")
else:
    check(
        "Operating system",
        FAIL,
        f"{platform.system()} — not supported natively",
        "Workers need POSIX process groups (os.killpg / SIGKILL), which Windows\n"
        "     lacks. Install WSL, then run this project inside it:\n"
        "       wsl --install\n"
        "     In VS Code: Ctrl+Shift+P -> 'WSL: Connect to WSL', reopen the folder.",
    )

for attr in ("killpg", "getpgid"):
    if not hasattr(os, attr):
        check(f"os.{attr}", FAIL, "missing", "Use WSL (see above).")
        break
else:
    if os.name == "posix":
        check("Process groups", OK, "os.killpg / os.getpgid available")

# --------------------------------------------------------------- 3. shell
if os.name == "posix":
    sh = shutil.which("sh")
    if sh:
        check("Shell", OK, f"{sh} — jobs run through it")
    else:
        check("Shell", FAIL, "no /bin/sh found", "Jobs are shell commands; a shell is required.")

# --------------------------------------------------------------- 4. sqlite
check("SQLite", OK, f"{sqlite3.sqlite_version} — bundled with Python")

# --------------------------------------------------------------- 5. data dir
# Rather than guess at how a filesystem might misbehave, run the real thing
# against the real directory. Synthetic probes lie: an rclone mount passed a
# lock test and a small write test here, then failed with "disk I/O error" the
# moment actual queuectl traffic hit it.
probe_dir = os.environ.get("QUEUECTL_HOME") or os.path.join(
    os.path.expanduser("~"), ".queuectl"
)

# --------------------------------------------------------------- 6. import
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    from queuectl.store import Store
    from queuectl import __version__

    check("queuectl package", OK, f"importable, v{__version__}")
except Exception as exc:
    check(
        "queuectl package",
        FAIL,
        str(exc),
        "Run from the project root:  pip install -e \".[dev]\"",
    )
    Store = None

# --------------------------------------------------------------- 7. real job
# The only check that proves the thing actually works: enqueue a job, claim it,
# run it, and confirm the output came back.
if Store is not None:
    probe = os.path.join(probe_dir, ".doctor-probe")
    try:
        os.makedirs(probe, exist_ok=True)
        try:
            from queuectl.worker import Worker

            store = Store(probe)
            store.enqueue(command="echo doctor-ok", job_id="doctor")
            worker = Worker(store, log_path=os.devnull)
            worker._process(store.claim(worker.id))
            job = store.get("doctor")
            store.close()
            if job.state == "completed" and "doctor-ok" in job.stdout:
                check(
                    "End-to-end job",
                    OK,
                    f"ran in {probe_dir} — claimed, executed, output captured",
                )
            else:
                # The tell-tale of a bad filesystem: the write looked fine and
                # then wasn't there.
                check(
                    "End-to-end job",
                    FAIL,
                    f"job ended as state={job.state!r}, attempts={job.attempts} — writes are not sticking",
                    BAD_FS,
                )
        finally:
            shutil.rmtree(probe, ignore_errors=True)
    except Exception as exc:
        check("End-to-end job", FAIL, f"{type(exc).__name__}: {exc}", BAD_FS)

# --------------------------------------------------------------- 8. dashboard
try:
    import queuectl_web  # noqa: F401

    check("Dashboard package", OK, "importable — python3 -m queuectl_web")
except Exception as exc:
    check("Dashboard package", WARN, str(exc), "The CLI works without it; the dashboard is a bonus.")

try:
    import pytest  # noqa: F401

    check("pytest", OK, "installed — python -m pytest tests/ -q")
except ImportError:
    check("pytest", WARN, "not installed", "Optional:  pip install -e \".[dev]\"")

# --------------------------------------------------------------- report
width = max(len(n) for n, _, _, _ in results)
print("\nqueuectl doctor\n" + "=" * (width + 34))
for name, status, detail, _ in results:
    icon = {OK: "  ok  ", WARN: " warn ", FAIL: " FAIL "}[status]
    print(f"[{icon}] {name.ljust(width)}  {detail}")

fails = [r for r in results if r[1] == FAIL]
warns = [r for r in results if r[1] == WARN]

if fails or warns:
    print("\nwhat to do\n" + "-" * (width + 34))
    for name, status, _, fix in fails + warns:
        if fix:
            print(f"\n{name}:\n     {fix}")

print()
if fails:
    print(f"{len(fails)} check(s) failed — queuectl will not run correctly here yet.")
    sys.exit(1)
print("Everything works. Try:  python3 scripts/seed.py --reset && python3 -m queuectl_web")
sys.exit(0)
