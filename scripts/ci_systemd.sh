#!/usr/bin/env bash
# systemd is already PID 1. Covers stop, enable, restart, and the
# smart-espresso handoff. A failed health check leaves the old unit running.
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  printf 'ci_systemd: run as root\n' >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl sudo git python3

if ! id keily >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash keily
fi

mkdir -p /logs /opt/stubs

cat >/etc/systemd/system/smart-espresso.service <<'EOF'
[Unit]
Description=legacy stand-in
[Service]
Type=simple
ExecStart=/bin/sleep infinity
[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now smart-espresso.service
systemctl is-active --quiet smart-espresso.service

cat >/opt/stubs/fail <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 /opt/stubs/fail

export BARISTAOS_USER=keily
export BARISTAOS_SOURCE=/src
export BARISTAOS_EXTRAS=
export BARISTAOS_EXEC_START=/opt/stubs/fail
export BARISTAOS_SERVICE_TYPE=simple
export BARISTAOS_HEALTH_TIMEOUT=25

set +e
bash /src/install.sh >/logs/systemd-fail.log 2>&1
status=$?
set -e
if [[ "${status}" -eq 0 ]]; then
  printf 'ci_systemd: a failed health check should fail the installer\n' >&2
  exit 1
fi
systemctl is-active --quiet smart-espresso.service
systemctl is-enabled --quiet smart-espresso.service
if systemctl is-active --quiet baristaos.service; then
  printf 'ci_systemd: baristaos stayed active after a failed health check\n' >&2
  exit 1
fi
if systemctl is-enabled --quiet baristaos.service; then
  printf 'ci_systemd: baristaos stayed enabled after a failed health check\n' >&2
  exit 1
fi
if grep -q 'Disabling smart-espresso' /logs/systemd-fail.log; then
  printf 'ci_systemd: legacy was disabled despite the failed health check\n' >&2
  exit 1
fi

cat >/opt/stubs/ok <<'EOF'
#!/usr/bin/python3
from http.server import BaseHTTPRequestHandler, HTTPServer

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, fmt, *args):
        return

HTTPServer(("127.0.0.1", 8080), Handler).serve_forever()
EOF
chmod 755 /opt/stubs/ok

export BARISTAOS_EXEC_START=/opt/stubs/ok
export BARISTAOS_HEALTH_TIMEOUT=20
bash /src/install.sh >/logs/systemd-ok.log 2>&1
systemctl is-active --quiet baristaos.service
curl -fsS http://127.0.0.1:8080/api/status >/dev/null
if systemctl is-enabled --quiet smart-espresso.service; then
  printf 'ci_systemd: smart-espresso stayed enabled after a healthy start\n' >&2
  exit 1
fi
if systemctl is-active --quiet smart-espresso.service; then
  printf 'ci_systemd: smart-espresso stayed active after a healthy start\n' >&2
  exit 1
fi
grep -q 'Disabling smart-espresso' /logs/systemd-ok.log

pid_before="$(systemctl show -p MainPID --value baristaos.service)"
bash /src/install.sh >/logs/systemd-restart.log 2>&1
pid_after="$(systemctl show -p MainPID --value baristaos.service)"
if [[ -z "${pid_before}" || "${pid_before}" == "${pid_after}" ]]; then
  printf 'ci_systemd: baristaos was not restarted (%s -> %s)\n' "${pid_before}" "${pid_after}" >&2
  exit 1
fi
systemctl is-active --quiet baristaos.service

printf 'ci_systemd: stop, enable, restart, and legacy handoff passed\n'
