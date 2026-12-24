#!/usr/bin/env bash
# Pull the latest code and go live only after it has been tested in a separate copy (version 2, Dec 2026).
# Runs every 5 minutes from nova-graphics-update.timer as a fixed copy in /usr/local/sbin (installed by
# deploy/upgrade-2027.sh, never run from the repo as root).
#
#   1. fetch origin/main; nothing new -> stop
#   2. check out the new commit in a separate staging folder; install its requirements into a staging venv and
#      run the full test suite there. The live site is untouched while this runs.
#   3. tests fail -> record it, alert, stop (the live site never saw the code)
#   4. back up the database, wait for a moment with no conversion running, then switch the live folder to the
#      new commit, install the same requirements into the live venv, restart
#   5. deep health check (database and converter); failing -> roll back code and restart, record it, alert
# Everything is inside main(), so bash reads the whole file before running it.
main() {
set -uo pipefail
LIVE=/opt/nova-graphics
STAGE=/opt/nova-graphics/.stage
LOG=/var/log/nova-graphics-update.log
[ -f "$LOG" ] && [ "$(stat -c %s "$LOG")" -gt 5000000 ] && mv -f "$LOG" "$LOG.1"
exec >>"$LOG" 2>&1
cd "$LIVE" || exit 1
OWNER=$(stat -c %U "$LIVE")                    # git runs as the user who owns the GitHub key
G() { runuser -u "$OWNER" -- git -C "$LIVE" "$@"; }
TESTER=$OWNER; [ "$TESTER" = root ] && TESTER=nova-graphics
T() { runuser -u "$TESTER" -- env HOME=/tmp PYTHONDONTWRITEBYTECODE=1 "$@"; }
DATA_DIR=$(grep -s '^DATA_DIR=' /etc/nova-graphics.env | cut -d= -f2-); DATA_DIR=${DATA_DIR:-/var/lib/nova-graphics}
STATUS="$DATA_DIR/deploy-status.json"
busy() {
  python3 - "$DATA_DIR" <<'PY' 2>/dev/null
import sqlite3, sys, time, os
p = os.path.join(sys.argv[1], "graphics.db")
c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
print(c.execute("SELECT COUNT(*) FROM orders WHERE status IN ('processing','revising') AND updated > ?",
                (time.time() - 1800,)).fetchone()[0])
PY
}
record() {   # result commit message: read by the site (admin page, phone alert)
  python3 - "$STATUS" "$1" "$2" "$3" <<'PY'
import json, sys, time, os
path, result, commit, msg = sys.argv[1:]
json.dump({"result": result, "commit": commit, "message": msg[-1500:], "when": time.time(), "alerted": False},
          open(path, "w"))
PY
  chown nova-graphics:nova-graphics "$STATUS" 2>/dev/null; chmod 640 "$STATUS"
}
healthy() {
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12; do
    sleep 3
    if curl -sS -m 10 http://127.0.0.1:8010/healthz 2>/dev/null | python3 -c '
import json, sys
c = json.load(sys.stdin).get("checks", {})
sys.exit(0 if c.get("database") == "ok" and c.get("converter") == "ok" else 1)'; then return 0; fi
  done
  return 1
}
OLD=$(G rev-parse HEAD)
G fetch -q origin main || { echo "$(date -Is) fetch failed"; exit 0; }
NEW=$(G rev-parse origin/main)
[ "$OLD" = "$NEW" ] && { [ -s VERSION ] || G rev-parse --short HEAD > VERSION; exit 0; }
if [ -f "$STATUS" ] && grep -q "\"commit\": \"$NEW\"" "$STATUS" && grep -q '"result": "tests failed"' "$STATUS"; then
  exit 0                                       # already tried this commit and its tests failed; wait for a new one
fi
echo "$(date -Is) testing $NEW (live is $OLD)"
# 2. staging copy: a git worktree sharing the repo's objects, with its own venv
G worktree prune
if [ ! -d "$STAGE" ]; then G worktree add -q --detach "$STAGE" "$NEW" || { echo "worktree failed"; exit 1; }
else runuser -u "$OWNER" -- git -C "$STAGE" checkout -q --detach --force "$NEW"; runuser -u "$OWNER" -- git -C "$STAGE" clean -qfdx -e .venv; fi
chown -R "$TESTER": "$STAGE" 2>/dev/null
if [ ! -x "$STAGE/.venv/bin/python" ]; then T python3 -m venv "$STAGE/.venv"; fi
T "$STAGE/.venv/bin/pip" install -q --no-cache-dir -r "$STAGE/requirements.txt" >/tmp/nova-graphics-pip.log 2>&1 \
  || { record "tests failed" "$NEW" "pip install failed: $(tail -5 /tmp/nova-graphics-pip.log)"; echo "pip failed"; exit 1; }
( cd "$STAGE" && T env DATA_DIR=/tmp/nova-graphics-test-data MATHCAT_BIN="$LIVE/mathcat-cli/target/release/mathcat-cli" \
    MATHCAT_RULES="$LIVE/mathcat-cli/Rules" "$STAGE/.venv/bin/python" -m pytest -q -p no:cacheprovider tests/ \
    >/tmp/nova-graphics-tests.log 2>&1 ); RC=$?
if [ "$RC" != 0 ]; then
  echo "$(date -Is) tests FAILED on $NEW; live site unchanged"; tail -20 /tmp/nova-graphics-tests.log
  record "tests failed" "$NEW" "$(tail -15 /tmp/nova-graphics-tests.log)"; exit 1
fi
# 4. back up, wait for a quiet moment (never restart in the middle of a conversion), switch
python3 - "$DATA_DIR" <<'PY' || echo "pre-update backup failed (continuing)"
import sqlite3, sys, os, time, glob
d = os.path.join(sys.argv[1], "backups"); os.makedirs(d, exist_ok=True)
dst = os.path.join(d, time.strftime("pre-update-%Y%m%d-%H%M%S.db"))
s = sqlite3.connect(os.path.join(sys.argv[1], "graphics.db")); t = sqlite3.connect(dst)
with t: s.backup(t)
t.close(); s.close(); os.chmod(dst, 0o600)
for old in sorted(glob.glob(os.path.join(d, "pre-update-*.db")))[:-3]: os.remove(old)
PY
chown -R nova-graphics:nova-graphics "$DATA_DIR/backups" 2>/dev/null
for _ in $(seq 1 30); do B=$(busy); [ "${B:-0}" = "0" ] && break; sleep 20; done
if [ "${B:-0}" != "0" ]; then echo "$(date -Is) still converting after 10 minutes; trying again next run"; exit 0; fi
echo "$(date -Is) switching live to $NEW"
G reset -q --hard "$NEW"
T .venv/bin/pip install -q --no-cache-dir -r requirements.txt >/tmp/nova-graphics-pip.log 2>&1 || echo "live pip warning"
G rev-parse --short HEAD > VERSION
systemctl restart nova-graphics
if ! healthy; then
  echo "$(date -Is) site not healthy on $NEW, rolling back to $OLD"
  G reset -q --hard "$OLD"; G rev-parse --short HEAD > VERSION; systemctl restart nova-graphics
  record "rolled back" "$NEW" "The new version did not pass the health check after restart, so $OLD is live again."
  exit 1
fi
record "live" "$NEW" ""
echo "$(date -Is) live on $NEW"
# Keep nginx's upload limit in step with the app (the installed file also has certbot's HTTPS lines, so edit in place).
CONF=$(grep -lE 'server_name[^;]*graphics\.novastraining\.com' /etc/nginx/sites-enabled/* 2>/dev/null | head -1)
[ -n "$CONF" ] && CONF=$(readlink -f "$CONF")
WANT=$(grep -o 'client_max_body_size [0-9]*m;' deploy/nginx-graphics.conf | head -1)
if [ -n "$WANT" ] && [ -f "$CONF" ] && ! grep -q "$WANT" "$CONF"; then
  cp "$CONF" /tmp/nginx-graphics.bak
  sed -i "s/client_max_body_size [0-9]*m;/$WANT/" "$CONF"
  if nginx -t 2>/dev/null; then systemctl reload nginx; echo "$(date -Is) nginx upload limit now $WANT"
  else cp /tmp/nginx-graphics.bak "$CONF"; echo "$(date -Is) nginx change failed, restored"; fi
fi
}
main "$@"; exit $?
