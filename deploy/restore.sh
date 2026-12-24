#!/usr/bin/env bash
# Restore the tactile graphics data from a backup made by app/backup.py.
#   sudo bash /opt/nova-graphics/deploy/restore.sh /path/to/nova-graphics-YYYYMMDD-HHMMSS.tar.gz
#   sudo bash /opt/nova-graphics/deploy/restore.sh /path/to/file.tar.gz.enc ENCRYPTION_KEY   (off-site copy)
# The current data is moved aside first (to DATA_DIR.before-restore-<time>), never deleted.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run it with sudo."; exit 1; }
SRC="${1:?give the backup file}"; KEY="${2:-}"
DATA_DIR=$(grep -s '^DATA_DIR=' /etc/nova-graphics.env | cut -d= -f2-); DATA_DIR=${DATA_DIR:-/var/lib/nova-graphics}
PY=/opt/nova-graphics/.venv/bin/python
WORK=$(mktemp -d)
if [[ "$SRC" == *.enc ]]; then
  [ -n "$KEY" ] || { echo "An off-site copy needs the encryption key from the admin Backups page."; exit 1; }
  ( cd /opt/nova-graphics && "$PY" -c 'import sys; from app import backup; backup.decrypt(sys.argv[1], sys.argv[2], sys.argv[3])' \
      "$SRC" "$KEY" "$WORK/backup.tar.gz" )
  SRC="$WORK/backup.tar.gz"
fi
systemctl stop nova-graphics
STAMP=$(date +%Y%m%d-%H%M%S)
cp -a "$DATA_DIR" "$DATA_DIR.before-restore-$STAMP"
( cd /opt/nova-graphics && "$PY" -c 'import sys; from app import backup; backup.restore(sys.argv[1], sys.argv[2])' "$SRC" "$DATA_DIR" )
"$PY" - "$DATA_DIR/graphics.db" <<'PY'
import sqlite3, sys
print("integrity:", sqlite3.connect(sys.argv[1]).execute("PRAGMA integrity_check").fetchone()[0])
PY
chown -R nova-graphics:nova-graphics "$DATA_DIR"; chmod -R go-rwx "$DATA_DIR"
systemctl start nova-graphics
rm -rf "$WORK"
echo "Restored. The data from before is in $DATA_DIR.before-restore-$STAMP"
