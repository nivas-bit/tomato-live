#!/usr/bin/env bash
# Starts everything in one container: migrations and demo accounts,
# then worker + web server.
set -e

python -m app.migrate
python -m app.seed

python -m app.worker &
uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" \
  --timeout-keep-alive 75 --timeout-graceful-shutdown 5 &

# When the platform asks us to stop, pass the signal on to both processes.
trap 'kill $(jobs -p) 2>/dev/null' TERM INT

# If either process exits, stop the other one too and exit with an error,
# so the platform restarts the container instead of running half an app.
wait -n || true
kill $(jobs -p) 2>/dev/null || true
wait || true
exit 1
