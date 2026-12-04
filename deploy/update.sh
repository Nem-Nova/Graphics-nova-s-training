#!/usr/bin/env bash
# Pull the latest code; only go live if tests pass and the site answers, otherwise roll back.
# Run by hand (sudo bash deploy/update.sh) or every 5 minutes by nova-graphics-update.timer.
# Everything is inside main(), so bash reads the whole file before running it: git replaces this very
# file during an update, and bash would otherwise carry on reading the new version mid-run.
main() {
set -uo pipefail
cd /opt/nova-graphics
LOG=/var/log/nova-graphics-update.log
exec >>"$LOG" 2>&1
OWNER=$(stat -c %U /opt/nova-graphics)       # git runs as the user who owns the GitHub key
G() { runuser -u "$OWNER" -- git "$@"; }
OLD=$(G rev-parse HEAD)
G fetch -q origin main || { echo "$(date -Is) fetch failed"; exit 0; }
NEW=$(G rev-parse origin/main)
[ "$OLD" = "$NEW" ] && { [ -s VERSION ] || G rev-parse --short HEAD > VERSION; exit 0; }
# Don't restart in the middle of a conversion (it would be redone and its AI reading paid for twice).
# Wait for a quiet moment, but never more than 30 minutes.
DATA_DIR=$(grep -s '^DATA_DIR=' /etc/nova-graphics.env | cut -d= -f2-); DATA_DIR=${DATA_DIR:-/var/lib/nova-graphics}
BUSY=$(python3 - "$DATA_DIR" <<'PY' 2>/dev/null
import sqlite3, sys, time, os
p = os.path.join(sys.argv[1], "graphics.db")
c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
print(c.execute("SELECT COUNT(*) FROM orders WHERE status IN ('processing','revising') AND updated > ?",
                (time.time() - 1800,)).fetchone()[0])
PY
)
if [ "${BUSY:-0}" != "0" ]; then echo "$(date -Is) $BUSY order(s) converting; update waits"; exit 0; fi
echo "$(date -Is) updating $OLD -> $NEW"
G reset -q --hard "$NEW"
.venv/bin/pip install -q -r requirements.txt
if ! .venv/bin/python -m pytest -q tests/ >/tmp/nova-graphics-tests.log 2>&1; then
  echo "$(date -Is) tests FAILED on $NEW, rolling back"; tail -20 /tmp/nova-graphics-tests.log
  G reset -q --hard "$OLD"; exit 1
fi
G rev-parse --short HEAD > VERSION
systemctl restart nova-graphics; sleep 4
if ! curl -fsS -o /dev/null http://127.0.0.1:8010/; then
  echo "$(date -Is) site not answering on $NEW, rolling back"
  G reset -q --hard "$OLD"; G rev-parse --short HEAD > VERSION; systemctl restart nova-graphics; exit 1
fi
echo "$(date -Is) live on $NEW"
# Keep nginx's upload limit in step with the app (the installed file also has certbot's HTTPS lines, so edit in place).
CONF=/etc/nginx/sites-available/graphics.novastraining.com
WANT=$(grep -o 'client_max_body_size [0-9]*m;' deploy/nginx-graphics.conf | head -1)
if [ -n "$WANT" ] && [ -f "$CONF" ] && ! grep -q "$WANT" "$CONF"; then
  cp "$CONF" /tmp/nginx-graphics.bak
  sed -i "s/client_max_body_size [0-9]*m;/$WANT/" "$CONF"
  if nginx -t 2>/dev/null; then systemctl reload nginx; echo "$(date -Is) nginx upload limit now $WANT"
  else cp /tmp/nginx-graphics.bak "$CONF"; echo "$(date -Is) nginx change failed, restored"; fi
fi
}
main "$@"; exit $?
