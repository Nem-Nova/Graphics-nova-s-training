#!/usr/bin/env bash
# Pull the latest code and restart. Run: sudo bash /opt/nova-graphics/deploy/update.sh
set -euo pipefail
cd /opt/nova-graphics
git pull --ff-only origin main
.venv/bin/pip install -q -r requirements.txt
systemctl restart nova-graphics
echo "Updated to $(git rev-parse --short HEAD)."
