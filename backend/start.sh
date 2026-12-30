#!/bin/bash
# backend/start.sh

# FIRST THING - prove the script runs at all
echo "SCRIPT STARTED AT $(date)"
# Never print the environment or a connection string: DATABASE_URL and REDIS_URL carry
# their passwords, and this output goes to the deploy logs. Below, only whether each is set.

set -e

# This script stays the container's first process, the only one a stop signal reaches (BUG-993). It
# passes the signal on to what it has started, and ends once all of that has ended. How long that may
# take: workers/supervisor.py.
STOPPING=""
STEP="" SUPERVISOR="" API=""  # process ids

pass_on() {
    for pid in $STEP $SUPERVISOR $API; do
        kill -TERM "$pid" 2>/dev/null || true
    done
}

# Twice, because dash drops a signal that reaches a child it has only just forked.
stop() {
    STOPPING="yes" SIGNALLED="yes"
    pass_on
    sleep 1 || true
    pass_on
}
trap stop TERM INT

# Waits until process $1 has ended, and sets CODE to its exit code. A signal cuts "wait" short.
wait_for() {
    while :; do
        SIGNALLED="" CODE=0
        wait "$1" || CODE=$?
        [ -n "$SIGNALLED" ] && [ "$CODE" -gt 128 ] || return 0
    done
}

# Ends the script after the supervisor, with exit code $1. When it was told to stop, 143 (ended by
# SIGTERM) becomes 0: Railway takes every other code for a crash.
finish() {
    EXIT=$1
    [ -z "$STOPPING" ] || [ "$EXIT" != 143 ] || EXIT=0
    pass_on
    [ -z "$SUPERVISOR" ] || wait_for "$SUPERVISOR"
    exit "$EXIT"
}

# Runs a command that ends before the next line of the script starts. In the background, because the
# shell looks at a signal only when a command in the foreground has ended.
step() {
    [ -z "$STOPPING" ] || finish 143
    "$@" &
    STEP=$!
    [ -z "$STOPPING" ] || stop  # it came before STEP was set
    wait_for "$STEP"
    STEP=""
    [ -z "$STOPPING" ] || finish 143
    return "$CODE"
}

echo "=== SSP Backend Starting ==="
echo "Timestamp: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "PORT: ${PORT:-NOT SET}"
echo "ENVIRONMENT: ${ENVIRONMENT:-NOT SET}"
echo "DATABASE_URL set: $([ -n "$DATABASE_URL" ] && echo 'yes' || echo 'NO')"
echo "REDIS_URL set: $([ -n "$REDIS_URL" ] && echo 'yes' || echo 'NO')"
echo "==============================="

# Set up the tables of a new database, which the migrations cannot do (init_db.py says why).
# Every other database is left as it is.
cd /app && step python init_db.py || echo "WARNING: Database check failed, continuing with the migrations..."

# Run database migrations. A run that fails is tried again: the version that still runs may have held a
# table just then, and without its new columns this one cannot even sign anybody in (BUG-1116).
echo "Running Alembic migrations..."
MIGRATED=""
for attempt in 1 2 3; do
    cd /app && step python -m alembic upgrade head && MIGRATED="yes" && break
    echo "WARNING: Migration attempt $attempt failed"
    [ "$attempt" = 3 ] || step sleep 5
done
[ -n "$MIGRATED" ] && echo "Migrations complete." || echo "WARNING: Migration failed, continuing startup..."

# Clear stale Celery beat schedule
echo "Clearing stale celerybeat-schedule files..."
rm -f celerybeat-schedule /app/celerybeat-schedule 2>/dev/null || true

# Only start Celery if Redis is available
if [ -n "$REDIS_URL" ]; then
    # It starts the worker and beat (the commands are in workers/supervisor.py), and starts them
    # again when they end or get stuck. Never start either of them here too: with two beats,
    # every scheduled job is sent twice.
    echo "Starting the Celery supervisor (worker and beat)..."
    [ -z "$STOPPING" ] || finish 143
    python -m workers.supervisor &
    SUPERVISOR=$!
    [ -z "$STOPPING" ] || stop
    echo "Celery supervisor PID: $SUPERVISOR"

    # Give Celery a moment to initialize
    step sleep 2
else
    echo "WARNING: REDIS_URL not set, skipping Celery workers..."
fi

# Validate PORT is set
if [ -z "$PORT" ]; then
    echo "ERROR: PORT environment variable is not set!"
    echo "Defaulting to 8080 for local testing..."
    PORT=8080
fi

# Start Uvicorn API server
[ -z "$STOPPING" ] || finish 143
echo "Starting Uvicorn API server on port ${PORT}..."
uvicorn main:app \
    --host 0.0.0.0 \
    --port "${PORT}" \
    --workers 1 \
    --timeout-graceful-shutdown 30 \
    --log-level info &
API=$!
[ -z "$STOPPING" ] || stop
wait_for "$API"
echo "The API has ended (exit code $CODE)"
finish "$CODE"
