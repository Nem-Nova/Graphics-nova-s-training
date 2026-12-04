#!/usr/bin/env bash
# One-time server hardening (Ubuntu). Run as root: by the updater once, or by hand: sudo bash deploy/harden.sh
# Every step checks itself and undoes its own change if the check fails. It never turns off SSH passwords and
# always allows the SSH port(s) through the firewall, so it can't lock anyone out.
# Results: /root/hardening-report.txt (full, root only) and /var/lib/nova-graphics/hardening.json (summary).
set -uo pipefail
HARDEN_VERSION=1
REPORT=/root/hardening-report.txt
SUMMARY=/var/lib/nova-graphics/hardening.json
OK=(); FAILED=()
say() { echo "$(date -Is) $*" | tee -a "$REPORT"; }
step() { local name="$1"; shift; say "== $name"; if "$@" >>"$REPORT" 2>&1; then OK+=("$name"); say "   ok"; else FAILED+=("$name"); say "   FAILED"; fi; }
umask 077
: > "$REPORT"; chmod 600 "$REPORT"
export DEBIAN_FRONTEND=noninteractive

snapshot() {
  echo "--- listening sockets"; ss -tulpn
  echo "--- sshd settings"; sshd -T 2>/dev/null | grep -Ei '^(port|permitrootlogin|passwordauthentication|pubkeyauthentication|kbdinteractiveauthentication|maxauthtries|x11forwarding|allowusers|allowgroups) '
  echo "--- login users"; awk -F: '$7 !~ /(nologin|false|sync|halt|shutdown)$/ {print $1, $6, $7}' /etc/passwd
  echo "--- sudo group"; getent group sudo admin wheel 2>/dev/null
  echo "--- authorized_keys"; for h in /root /home/*; do [ -f "$h/.ssh/authorized_keys" ] && echo "$h: $(grep -c . "$h/.ssh/authorized_keys") key(s)"; done
  echo "--- firewall"; ufw status verbose 2>/dev/null || echo "ufw not installed"
  echo "--- nginx sites"; ls /etc/nginx/sites-enabled/ 2>/dev/null
  echo "--- services"; systemctl list-units --type=service --state=running --no-legend | awk '{print $1}'
  echo "--- os"; lsb_release -ds 2>/dev/null; uname -r
  echo "--- pending updates"; apt-get -s upgrade 2>/dev/null | grep -c '^Inst' || true
}

packages() {
  apt-get update -q && apt-get install -y -q ufw fail2ban python3-systemd unattended-upgrades
}

auto_updates() {
  cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
EOF
  cat > /etc/apt/apt.conf.d/52nova-unattended <<'EOF'
// Security updates install automatically. The server never reboots on its own (a reboot would interrupt
// games and orders); check /var/run/reboot-required and reboot at a quiet time.
Unattended-Upgrade::Automatic-Reboot "false";
Unattended-Upgrade::Remove-Unused-Dependencies "true";
EOF
  systemctl enable --now unattended-upgrades
  unattended-upgrade --dry-run -d >/dev/null 2>&1 || true
  # install the security updates that are already waiting
  unattended-upgrade -v || true
}

ssh_ports() {
  # sshd's own setting, Ubuntu's socket-activated ssh.socket, anything sshd listens on, and always 22
  { echo 22; sshd -T 2>/dev/null | awk '/^port /{print $2}'
    systemctl show -p Listen ssh.socket 2>/dev/null | grep -oE '[0-9]+ \(Stream\)' | grep -oE '^[0-9]+'
    ss -tlnp 2>/dev/null | awk '/sshd/ {n=split($4,a,":"); print a[n]}'; } | grep -E '^[0-9]+$' | sort -un
}

firewall() {
  local before ports p
  before=$(ss -tulnH 2>/dev/null | awk '{print $1, $5}' | grep -vE ' (127\.|\[::1\]|::1)' | awk '{n=split($2,a,":"); print $1"/"a[n]}' | sort -u)
  echo "publicly listening before: $(echo $before)"
  ports=$(ssh_ports); [ -n "$ports" ] || ports=22
  for p in $ports; do ufw limit "$p/tcp" comment 'SSH (rate limited)'; done
  ufw allow 80/tcp comment 'web'; ufw allow 443/tcp comment 'web'
  ufw default deny incoming; ufw default allow outgoing
  ufw logging low
  ufw --force enable
  ufw status verbose
  # record which public ports are now closed (for the High Card Room notes)
  local blocked=()
  for e in $before; do
    p=${e#*/}; case " $ports 80 443 " in *" $p "*) ;; *) blocked+=("$e");; esac
  done
  echo "now blocked: ${blocked[*]:-none}"
  printf '%s\n' "${blocked[@]:-}" > /root/hardening-blocked-ports.txt
}

fail2ban_setup() {
  cat > /etc/fail2ban/jail.d/nova.local <<'EOF'
[DEFAULT]
bantime  = 1h
findtime = 10m
maxretry = 5
bantime.increment = true
bantime.maxtime = 1w
backend = systemd

[sshd]
enabled = true
mode    = aggressive

[nova-graphics-admin]
enabled  = true
filter   = nova-graphics-admin
journalmatch = _SYSTEMD_UNIT=nova-graphics.service
maxretry = 10
findtime = 30m
bantime  = 6h
port     = http,https
EOF
  cat > /etc/fail2ban/filter.d/nova-graphics-admin.conf <<'EOF'
[Definition]
failregex = admin login failed from <HOST>
ignoreregex =
EOF
  systemctl enable fail2ban && systemctl restart fail2ban && sleep 2 && fail2ban-client status
}

ssh_safe() {
  # Only settings that can't lock anyone out. Passwords stay on (see the report for the manual step).
  local f=/etc/ssh/sshd_config.d/10-nova-hardening.conf
  mkdir -p /etc/ssh/sshd_config.d
  grep -q '^Include /etc/ssh/sshd_config.d' /etc/ssh/sshd_config || { echo "sshd_config has no Include; skipped"; return 0; }
  cat > "$f" <<'EOF'
# Added by nova-graphics harden.sh (safe settings only)
LoginGraceTime 30
PermitEmptyPasswords no
X11Forwarding no
ClientAliveInterval 300
ClientAliveCountMax 2
EOF
  if sshd -t; then
    systemctl try-reload-or-restart ssh 2>/dev/null || systemctl try-reload-or-restart sshd 2>/dev/null || true
  else rm -f "$f"; return 1; fi
}

kernel() {
  cat > /etc/sysctl.d/90-nova-hardening.conf <<'EOF'
net.ipv4.tcp_syncookies = 1
net.ipv4.conf.all.rp_filter = 1
net.ipv4.conf.default.rp_filter = 1
net.ipv4.conf.all.accept_redirects = 0
net.ipv4.conf.default.accept_redirects = 0
net.ipv6.conf.all.accept_redirects = 0
net.ipv6.conf.default.accept_redirects = 0
net.ipv4.conf.all.send_redirects = 0
net.ipv4.conf.all.accept_source_route = 0
net.ipv6.conf.all.accept_source_route = 0
net.ipv4.icmp_echo_ignore_broadcasts = 1
net.ipv4.conf.all.log_martians = 1
kernel.kptr_restrict = 2
kernel.dmesg_restrict = 1
kernel.unprivileged_bpf_disabled = 1
net.core.bpf_jit_harden = 2
fs.protected_hardlinks = 1
fs.protected_symlinks = 1
fs.protected_fifos = 2
fs.protected_regular = 2
fs.suid_dumpable = 0
EOF
  sysctl --system >/dev/null
}

journal_limits() {
  mkdir -p /etc/systemd/journald.conf.d
  printf '[Journal]\nSystemMaxUse=500M\nMaxRetentionSec=30day\n' > /etc/systemd/journald.conf.d/90-nova.conf
  systemctl restart systemd-journald
}

nginx_hardening() {
  local backup=/root/nginx-before-hardening site
  # the enabled nginx file that serves graphics.novastraining.com, whatever it is called
  site=$(grep -lE 'server_name[^;]*graphics\.novastraining\.com' /etc/nginx/sites-enabled/* /etc/nginx/conf.d/*.conf 2>/dev/null | head -1)
  [ -n "$site" ] && site=$(readlink -f "$site")
  [ -n "$site" ] || { echo "no nginx file for graphics.novastraining.com found"; return 1; }
  echo "graphics nginx file: $site"
  rm -rf "$backup"; cp -a /etc/nginx "$backup"
  {
    echo "# Added by nova-graphics harden.sh"
    grep -rqs --exclude=90-nova-hardening.conf '^[[:space:]]*server_tokens' /etc/nginx/nginx.conf /etc/nginx/conf.d /etc/nginx/sites-enabled \
      || echo "server_tokens off;"
    echo '# graphics site: request limits per visitor address (form posts are limited more tightly)'
    echo 'map $request_method $ng_post_key { POST $binary_remote_addr; default ""; }'
    echo 'limit_req_zone $binary_remote_addr zone=ng_site:10m rate=10r/s;'
    echo 'limit_req_zone $ng_post_key zone=ng_post:10m rate=30r/m;'
    echo '# access log without query strings (order links carry their key in ?t=)'
    echo "log_format ng_noquery '\$remote_addr - [\$time_local] \"\$request_method \$uri \$server_protocol\" \$status \$body_bytes_sent \"\$http_user_agent\"';"
  } > /etc/nginx/conf.d/90-nova-hardening.conf
  if [ -f "$site" ] && ! grep -q 'nova-hardening' "$site"; then
    # server-level lines only (they also land in the plain-HTTP redirect block, harmlessly)
    sed -i -E '/server_name[^;]*graphics\.novastraining\.com[^;]*;/a\    # nova-hardening\n    access_log /var/log/nginx/graphics.access.log ng_noquery;\n    limit_req zone=ng_site burst=60 nodelay;\n    limit_req zone=ng_post burst=20 nodelay;\n    limit_req_status 429;' "$site"
  fi
  if nginx -t; then
    systemctl reload nginx
  else
    rm -rf /etc/nginx && cp -a "$backup" /etc/nginx && nginx -t && systemctl reload nginx
    return 1
  fi
  grep -q 'nova-hardening' "$site" || { echo "limits were not added to $site"; return 1; }
  # strip order keys from logs already written
  for f in /var/log/nginx/access.log /var/log/nginx/access.log.1; do
    [ -f "$f" ] && sed -i -E 's#(/o/[0-9a-f]+[^ ?"]*)\?[^ "]*#\1#g' "$f"
  done
  for f in /var/log/nginx/access.log.*.gz; do
    [ -f "$f" ] || continue
    zcat "$f" | sed -E 's#(/o/[0-9a-f]+[^ ?"]*)\?[^ "]*#\1#g' | gzip > "$f.tmp" && mv "$f.tmp" "$f"
  done
  return 0
}

service_sandbox() {
  local d=/etc/systemd/system/nova-graphics.service.d
  mkdir -p "$d"
  cat > "$d/90-sandbox.conf" <<'EOF'
# Added by nova-graphics harden.sh: the order site can only write its own data folder
[Service]
UMask=0077
ProtectSystem=strict
ReadWritePaths=/var/lib/nova-graphics
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
LockPersonality=yes
RemoveIPC=yes
NoNewPrivileges=yes
CapabilityBoundingSet=
AmbientCapabilities=
SystemCallArchitectures=native
SystemCallFilter=@system-service
SystemCallErrorNumber=EPERM
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
TasksMax=256
EOF
  chmod -R go-rwx /var/lib/nova-graphics
  # run the full test suite (real conversions, PDFs, embosser files) inside the same sandbox first
  local props=() line
  while IFS= read -r line; do
    case "$line" in ''|'#'*|'['*) continue;; esac
    props+=(-p "$line")
  done < "$d/90-sandbox.conf"
  if ! systemd-run --wait --pipe --quiet -p User=nova-graphics -p Group=nova-graphics \
       -p WorkingDirectory=/opt/nova-graphics -p EnvironmentFile=/etc/nova-graphics.env \
       -p Environment=PYTHONDONTWRITEBYTECODE=1 "${props[@]}" \
       /opt/nova-graphics/.venv/bin/python -m pytest -q -p no:cacheprovider tests/; then
    echo "tests failed inside the sandbox; not using it"; rm -f "$d/90-sandbox.conf"; systemctl daemon-reload
    return 1
  fi
  systemctl daemon-reload && systemctl restart nova-graphics
  for _ in 1 2 3 4 5 6 7 8 9 10; do sleep 2; curl -fsS -o /dev/null http://127.0.0.1:8010/healthz && return 0; done
  echo "site did not come back with the sandbox; removing it"; rm -f "$d/90-sandbox.conf"
  systemctl daemon-reload && systemctl restart nova-graphics
  return 1
}

install_updater() {
  # From now on the 5-minute updater is a fixed copy outside the repo. Code pushed to GitHub is tested and
  # installed as an ordinary user, never run as root.
  install -m 700 -o root -g root /opt/nova-graphics/deploy/update.sh /usr/local/sbin/nova-graphics-update
  mkdir -p /etc/systemd/system/nova-graphics-update.service.d
  printf '[Service]\nExecStart=\nExecStart=/bin/bash /usr/local/sbin/nova-graphics-update\n' \
    > /etc/systemd/system/nova-graphics-update.service.d/10-fixed.conf
  local owner; owner=$(stat -c %U /opt/nova-graphics)
  local tester=$owner; [ "$tester" = root ] && tester=nova-graphics
  chown -R "$tester": /opt/nova-graphics/.venv
  systemctl daemon-reload
}

write_summary() {
  local blocked; blocked=$(paste -sd, /root/hardening-blocked-ports.txt 2>/dev/null)
  local pw; pw=$(sshd -T 2>/dev/null | awk '/^passwordauthentication /{print $2}')
  local reboot=no; [ -f /var/run/reboot-required ] && reboot=yes
  python3 - "$SUMMARY" "$HARDEN_VERSION" "${OK[*]:-}" "${FAILED[*]:-}" "$blocked" "$pw" "$reboot" <<'PY'
import json, sys, time
path, ver, ok, failed, blocked, pw, reboot = sys.argv[1:]
json.dump({"version": int(ver), "when": time.time(), "ok": ok.split(), "failed": failed.split(),
           "now_blocked": [b for b in blocked.split(",") if b], "ssh_passwords_allowed": pw == "yes",
           "reboot_needed": reboot == "yes"}, open(path, "w"))
PY
  chown nova-graphics:nova-graphics "$SUMMARY"; chmod 640 "$SUMMARY"
}

say "nova hardening v$HARDEN_VERSION"
snapshot >> "$REPORT" 2>&1
step packages packages
step auto_updates auto_updates
step firewall firewall
step fail2ban fail2ban_setup
step ssh_safe ssh_safe
step kernel kernel
step journal journal_limits
step nginx nginx_hardening
step service_sandbox service_sandbox
step updater install_updater
echo "--- after" >> "$REPORT"; snapshot >> "$REPORT" 2>&1
write_summary
echo "$HARDEN_VERSION" > /var/lib/nova-harden.done
say "done: ok=[${OK[*]:-}] failed=[${FAILED[*]:-}]"
