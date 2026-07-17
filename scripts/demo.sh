#!/usr/bin/env bash
# End-to-end demo: walks through the five required scenarios against a real,
# throwaway queue using only the public CLI. Also doubles as the script used to
# record the CLI demo video.
#
#   ./scripts/demo.sh
#
# Every scenario asserts its outcome; the script exits non-zero on any failure.

set -uo pipefail

# SQLite needs real POSIX locks, so keep the demo queue off any network/FUSE
# mount. Override with DEMO_HOME=/path ./scripts/demo.sh if you want it local.
DEMO_HOME="${DEMO_HOME:-${TMPDIR:-/tmp}/queuectl-demo}"
export QUEUECTL_HOME="$DEMO_HOME"
QC="${QC:-queuectl}"
if ! command -v "$QC" >/dev/null 2>&1; then
    QC="python3 -m queuectl"   # works without `pip install -e .`
fi

FAILURES=0
BOLD=$(tput bold 2>/dev/null || echo "")
RESET=$(tput sgr0 2>/dev/null || echo "")

step()  { echo; echo "${BOLD}=== $* ===${RESET}"; }
run()   { echo "\$ $QC $*"; $QC "$@"; }
pass()  { echo "  ✅ PASS: $*"; }
fail()  { echo "  ❌ FAIL: $*"; FAILURES=$((FAILURES + 1)); }

# assert_state <job-id> <expected-state>
assert_state() {
    local actual
    actual=$($QC show "$1" --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])')
    [ "$actual" = "$2" ] && pass "$1 is '$2'" || fail "$1 is '$actual', expected '$2'"
}

cleanup() { $QC worker stop >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM

step "Setup: fresh queue at $DEMO_HOME"
cleanup
rm -rf "$DEMO_HOME"
run config set max-retries 2
run config set backoff-base 2
run config list

# --------------------------------------------------------------------------
step "Scenario 1: a basic job completes successfully"
run enqueue '{"id":"job1","command":"echo Hello World"}'
run enqueue --command "sleep 1" --id job2
run enqueue --command "echo high priority" --id job3 --priority 10

step "Scenario 3: start 3 workers; they share the queue without overlap"
run worker start --count 3
for i in $(seq 1 20); do
    pending=$($QC status --json | python3 -c 'import json,sys; d=json.load(sys.stdin)["jobs"]; print(d["pending"]+d["processing"])')
    [ "$pending" = "0" ] && break
    sleep 0.5
done
run status
assert_state job1 completed
assert_state job3 completed
echo "\$ $QC logs job1"; $QC logs job1

# Each job must have run exactly once: attempts == 1 for every completed job.
overlap=$($QC list --state completed --json | python3 -c '
import json, sys
bad = [j["id"] for j in json.load(sys.stdin) if j["attempts"] != 1]
print(",".join(bad))')
[ -z "$overlap" ] && pass "no job executed more than once" \
                  || fail "jobs executed multiple times: $overlap"

# --------------------------------------------------------------------------
step "Scenario 2 + 4: an invalid command retries with backoff, then hits the DLQ"
echo "(max-retries=2, backoff-base=2 -> retry after 2s, then 4s, then dead)"
run enqueue '{"id":"bad1","command":"this-command-does-not-exist"}'
sleep 2
run list --state failed
echo "  … waiting out the exponential backoff …"
for i in $(seq 1 30); do
    dead=$($QC status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["jobs"]["dead"])')
    [ "$dead" != "0" ] && break
    sleep 1
done

step "Scenario 4: the failure was graceful (recorded, not crashed)"
assert_state bad1 dead
run dlq list
run show bad1
echo "\$ $QC logs bad1"; $QC logs bad1
echo "--- worker log shows the backoff schedule ---"
grep -h "bad1" "$DEMO_HOME"/logs/*.log || true

attempts=$($QC show bad1 --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["attempts"])')
[ "$attempts" = "3" ] && pass "bad1 made 3 attempts (1 initial + 2 retries)" \
                      || fail "bad1 made $attempts attempts, expected 3"

# --------------------------------------------------------------------------
step "Bonus: job timeout handling"
run enqueue --command "sleep 30" --id slowjob --timeout 2 --max-retries 0
for i in $(seq 1 20); do
    state=$($QC show slowjob --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])')
    [ "$state" = "dead" ] && break
    sleep 1
done
assert_state slowjob dead
run show slowjob | grep -E "last_error|exit_code"

# --------------------------------------------------------------------------
step "Graceful shutdown: workers finish the job in hand before exiting"
run enqueue --command "sleep 5 && echo SURVIVED_SHUTDOWN" --id graceful
sleep 1
run list --state processing
echo "\$ $QC worker stop   (blocks until the in-flight job is done)"
$QC worker stop
assert_state graceful completed
# Capture first: piping into `grep -q` would SIGPIPE queuectl, and `pipefail`
# would then report the pipeline as failed even on a match.
graceful_out=$($QC logs graceful)
case "$graceful_out" in
    *SURVIVED_SHUTDOWN*) pass "in-flight job ran to completion during shutdown" ;;
    *)                   fail "in-flight job was killed by shutdown" ;;
esac

# --------------------------------------------------------------------------
step "Scenario 5: job data survives a full restart (no workers alive now)"
run worker list
echo "on-disk state:"; ls -la "$DEMO_HOME"/queue.db*
run status

step "DLQ retry after restart: requeue bad1 and let a fresh worker pick it up"
run dlq retry bad1
assert_state bad1 pending
run enqueue --command "echo after restart" --id job4
run worker start --count 1
sleep 3
assert_state job4 completed
$QC worker stop >/dev/null
completed_before_restart=$($QC show job1 --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])')
[ "$completed_before_restart" = "completed" ] \
    && pass "jobs from before the restart are still intact" \
    || fail "pre-restart job state was lost"

# --------------------------------------------------------------------------
step "Final status"
run status

echo
if [ "$FAILURES" -eq 0 ]; then
    echo "${BOLD}🎉 All demo scenarios passed.${RESET}"
    exit 0
else
    echo "${BOLD}💥 $FAILURES check(s) failed.${RESET}"
    exit 1
fi
