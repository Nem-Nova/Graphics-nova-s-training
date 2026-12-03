#!/usr/bin/env bash
# One-time install on the Linode (Ubuntu). Safe to re-run. Run from the repo: sudo bash deploy/setup.sh
set -euo pipefail
APP=/opt/nova-graphics
cd "$(dirname "$0")/.."
[ "$(pwd)" = "$APP" ] || { echo "Clone the repo to $APP first."; exit 1; }
git config --global --add safe.directory "$APP"   # root may read the repo owned by the deploy user

apt-get update -q
apt-get install -y -q python3-venv python3-louis liblouis-data poppler-utils nginx certbot python3-certbot-nginx build-essential curl

id nova-graphics >/dev/null 2>&1 || useradd --system --home /var/lib/nova-graphics --shell /usr/sbin/nologin nova-graphics
mkdir -p /var/lib/nova-graphics && chown nova-graphics:nova-graphics /var/lib/nova-graphics && chmod 750 /var/lib/nova-graphics

# Python environment (system site packages so the liblouis bindings are visible)
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

# Math braille helper (MathCAT), built with Rust
if [ ! -x mathcat-cli/target/release/mathcat-cli ]; then
  command -v cargo >/dev/null || { curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal; }
  export PATH="$HOME/.cargo/bin:$PATH"
  (cd mathcat-cli && cargo build --release -q)
  RULES=$(find "$HOME/.cargo/registry/src" -maxdepth 2 -type d -name 'mathcat-*' | sort | tail -1)/Rules
  rm -rf mathcat-cli/Rules && cp -r "$RULES" mathcat-cli/Rules
fi

# Settings file (secrets are filled in later with deploy/set-secret.sh)
if [ ! -f /etc/nova-graphics.env ]; then
  install -m 640 -o root -g nova-graphics deploy/graphics.env.example /etc/nova-graphics.env
fi
chmod +x deploy/set-secret.sh

install -m 644 deploy/nova-graphics.service /etc/systemd/system/nova-graphics.service
install -m 644 deploy/nova-graphics-update.service /etc/systemd/system/nova-graphics-update.service
install -m 644 deploy/nova-graphics-update.timer /etc/systemd/system/nova-graphics-update.timer
systemctl daemon-reload
systemctl enable --now nova-graphics
systemctl enable --now nova-graphics-update.timer   # auto-deploys new commits that pass the tests

install -m 644 deploy/nginx-graphics.conf /etc/nginx/sites-available/graphics.novastraining.com
ln -sf /etc/nginx/sites-available/graphics.novastraining.com /etc/nginx/sites-enabled/graphics.novastraining.com
nginx -t && systemctl reload nginx
certbot --nginx -d graphics.novastraining.com --non-interactive --agree-tos -m Nem@novakovic.biz --redirect || \
  echo "Certificate step failed; re-run: sudo certbot --nginx -d graphics.novastraining.com"

# Self-check
.venv/bin/python -m pytest -q tests/ && echo "Tests passed."
curl -fsS -o /dev/null -w "Local site answers: HTTP %{http_code}\n" http://127.0.0.1:8010/
