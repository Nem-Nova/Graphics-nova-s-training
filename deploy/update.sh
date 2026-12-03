#!/usr/bin/env bash
# Pull the latest code; only go live if tests pass and the site answers, otherwise roll back.
# Run by hand (sudo bash deploy/update.sh) or every 5 minutes by nova-graphics-update.timer.
set -uo pipefail
cd /opt/nova-graphics
LOG=/var/log/nova-graphics-update.log
exec >>"$LOG" 2>&1
OLD=$(git rev-parse HEAD)
git fetch -q origin main || { echo "$(date -Is) fetch failed"; exit 0; }
NEW=$(git rev-parse origin/main)
[ "$OLD" = "$NEW" ] && exit 0
echo "$(date -Is) updating $OLD -> $NEW"
git reset -q --hard "$NEW"
.venv/bin/pip install -q -r requirements.txt
if ! .venv/bin/python -m pytest -q tests/ >/tmp/nova-graphics-tests.log 2>&1; then
  echo "$(date -Is) tests FAILED on $NEW, rolling back"; tail -20 /tmp/nova-graphics-tests.log
  git reset -q --hard "$OLD"; exit 1
fi
systemctl restart nova-graphics; sleep 4
if ! curl -fsS -o /dev/null http://127.0.0.1:8010/; then
  echo "$(date -Is) site not answering on $NEW, rolling back"
  git reset -q --hard "$OLD"; systemctl restart nova-graphics; exit 1
fi
echo "$(date -Is) live on $NEW"
