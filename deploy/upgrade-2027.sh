#!/usr/bin/env bash
# One-time server upgrade for launch (Dec 2026 audit). Run once as root:
#   sudo bash /opt/nova-graphics/deploy/upgrade-2027.sh
# Safe to run again. Each step checks itself and undoes its change if it fails. It does not touch SSH logins,
# High Card Room's files, or any secret. Prints a short report at the end and saves it to /root/upgrade-2027.txt.
set -uo pipefail
[ "$(id -u)" = 0 ] || { echo "Run it with sudo."; exit 1; }
REPORT=/root/upgrade-2027.txt
: > "$REPORT"
say() { echo "$*" | tee -a "$REPORT"; }
LIVE=/opt/nova-graphics

# 1. The new updater: tests each update in a separate copy before the live site sees it, backs up first,
#    checks health after the restart, rolls back and records the result for the admin page and phone alert.
step_updater() {
  install -m 700 -o root -g root "$LIVE/deploy/update.sh" /usr/local/sbin/nova-graphics-update.new &&
  bash -n /usr/local/sbin/nova-graphics-update.new &&
  mv -f /usr/local/sbin/nova-graphics-update.new /usr/local/sbin/nova-graphics-update &&
  mkdir -p /etc/systemd/system/nova-graphics-update.service.d &&
  printf '[Service]\nExecStart=\nExecStart=/bin/bash /usr/local/sbin/nova-graphics-update\nTimeoutStartSec=45min\n' \
    > /etc/systemd/system/nova-graphics-update.service.d/10-fixed.conf &&
  systemctl daemon-reload && say "OK  updater: tests in a separate copy, backup first, health check, rollback"
}

# 2. Memory and CPU limits, so one large order can never take down High Card Room on the same server.
step_limits() {
  local mem_kb; mem_kb=$(awk '/MemTotal/{print $2}' /proc/meminfo)
  local max=$(( mem_kb * 45 / 100 / 1024 )) high=$(( mem_kb * 35 / 100 / 1024 ))
  local cpus; cpus=$(nproc)
  mkdir -p /etc/systemd/system/nova-graphics.service.d
  printf '[Service]\nMemoryHigh=%sM\nMemoryMax=%sM\nCPUQuota=%s%%\nOOMPolicy=continue\n' "$high" "$max" $(( cpus * 75 )) \
    > /etc/systemd/system/nova-graphics.service.d/80-limits.conf
  systemctl daemon-reload && systemctl restart nova-graphics
  sleep 6
  if curl -fsS -m 10 -o /dev/null http://127.0.0.1:8010/; then
    say "OK  limits: tactile site may use up to ${max} MB memory and $(( cpus * 75 ))% CPU"
  else
    rm -f /etc/systemd/system/nova-graphics.service.d/80-limits.conf; systemctl daemon-reload; systemctl restart nova-graphics
    say "SKIPPED limits: the site didn't start with them, so they were removed"
  fi
}

# 3. nginx: longer upload timeout (big PDFs), HTTP/2, caching for static files, no order links in the error log.
step_nginx() {
  local conf; conf=$(grep -lE 'server_name[^;]*graphics\.novastraining\.com' /etc/nginx/sites-enabled/* 2>/dev/null | head -1)
  [ -n "$conf" ] || { say "SKIPPED nginx: config not found"; return; }
  conf=$(readlink -f "$conf"); cp "$conf" /root/nginx-graphics.before-2027
  sed -i 's/proxy_read_timeout [0-9]*s;/proxy_read_timeout 300s;/' "$conf"
  grep -q 'proxy_send_timeout' "$conf" || sed -i 's/proxy_read_timeout 300s;/proxy_read_timeout 300s;\n        proxy_send_timeout 300s;/' "$conf"
  if ! grep -q 'location /static/' "$conf"; then
    sed -i '0,/location \/ {/s//location \/static\/ {\n        proxy_pass http:\/\/127.0.0.1:8010;\n        proxy_set_header Host $host;\n        expires 7d;\n        add_header Cache-Control "public";\n    }\n    location \/ {/' "$conf"
  fi
  grep -q 'error_log /var/log/nginx/graphics-error.log' "$conf" || \
    sed -i '0,/server_name[^;]*graphics\.novastraining\.com;/s//&\n    error_log \/var\/log\/nginx\/graphics-error.log crit;/' "$conf"
  local v; v=$(nginx -v 2>&1 | grep -o '[0-9]*\.[0-9]*\.[0-9]*')
  if [ "$(printf '%s\n1.25.1\n' "$v" | sort -V | head -1)" = "1.25.1" ]; then
    grep -q 'http2 on;' "$conf" || sed -i '0,/listen 443 ssl;/s//listen 443 ssl;\n    http2 on;/' "$conf"
  else
    sed -i 's/listen 443 ssl;/listen 443 ssl http2;/; s/listen \[::\]:443 ssl;/listen [::]:443 ssl http2;/' "$conf"
  fi
  if nginx -t 2>/dev/null && systemctl reload nginx; then
    say "OK  nginx: 300 s upload timeout, HTTP/2, static caching, quieter error log"
  else
    cp /root/nginx-graphics.before-2027 "$conf"; systemctl reload nginx
    say "SKIPPED nginx: the new settings didn't pass nginx's check, so the old file was put back"
  fi
}

# 4. Keep the updater's log from growing forever.
step_logrotate() {
  cat > /etc/logrotate.d/nova-graphics-update <<'EOF'
/var/log/nova-graphics-update.log {
  weekly
  rotate 8
  compress
  missingok
  notifempty
}
EOF
  say "OK  log rotation for the update log"
}

# 5. Certificate renewal and reboot checks, shown in the report.
step_checks() {
  if systemctl is-enabled --quiet certbot.timer 2>/dev/null || systemctl list-timers 2>/dev/null | grep -q certbot; then
    if certbot renew --dry-run --quiet 2>/dev/null; then say "OK  certificate renewal works (dry run)"
    else say "WARN certificate renewal dry run failed; ask Claude Code to check certbot"; fi
  else say "WARN no certbot timer found; ask Claude Code to check certificate renewal"; fi
  [ -f /var/run/reboot-required ] && say "NOTE the server wants a reboot for updates (do it at a quiet time)"
  local pw; pw=$(sshd -T 2>/dev/null | awk '/^passwordauthentication /{print $2}')
  say "INFO SSH password login is ${pw:-unknown} (not changed by this script)"
}

say "Tactile graphics server upgrade, $(date)"
step_updater || say "FAILED updater (the old one is still in place)"
step_limits
step_nginx
step_logrotate
step_checks
say "Done. This report is saved in $REPORT"
