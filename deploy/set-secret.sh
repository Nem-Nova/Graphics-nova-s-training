#!/usr/bin/env bash
# Store one secret in /etc/nova-graphics.env without an editor and without echoing it.
# Usage: sudo /opt/nova-graphics/deploy/set-secret.sh ANTHROPIC_API_KEY
set -euo pipefail
NAME="${1:?usage: set-secret.sh NAME}"
ENV=/etc/nova-graphics.env
[[ "$NAME" =~ ^[A-Z_]+$ ]] || { echo "bad name"; exit 1; }
read -rsp "Paste the value for $NAME, then press Enter: " VALUE; echo
[ -n "$VALUE" ] || { echo "Nothing entered; unchanged."; exit 1; }
TMP=$(mktemp)
grep -v "^${NAME}=" "$ENV" > "$TMP" || true
printf '%s=%s\n' "$NAME" "$VALUE" >> "$TMP"
install -m 640 -o root -g nova-graphics "$TMP" "$ENV"; rm -f "$TMP"
systemctl restart nova-graphics 2>/dev/null || true
echo "$NAME saved. Service restarted."
