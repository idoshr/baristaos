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
systemctl disable --now baristaos.service >/dev/null 2>&1 || true
rm -f /etc/systemd/system/baristaos.service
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
"""Type=notify stub. The main process sends READY=1 and the watchdog ping."""
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

def notify(message):
    addr = os.environ.get("NOTIFY_SOCKET", "")
    if not addr:
        raise SystemExit("NOTIFY_SOCKET is not set")
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.connect(addr)
    sock.sendall(message)
    sock.close()

def beat():
    while True:
        notify(b"WATCHDOG=1")
        time.sleep(5)

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, fmt, *args):
        return

notify(b"READY=1")
threading.Thread(target=beat, daemon=True).start()
HTTPServer(("127.0.0.1", 8080), Handler).serve_forever()
EOF
chmod 755 /opt/stubs/ok

# The new service passes its health check, then the handoff fails. It
# must be stopped and disabled, and smart-espresso must run again.
export BARISTAOS_EXEC_START=/opt/stubs/ok
export BARISTAOS_SERVICE_TYPE=notify
export BARISTAOS_HEALTH_TIMEOUT=20
export BARISTAOS_FAIL_AFTER=health
set +e
bash /src/install.sh >/logs/systemd-handoff-fail.log 2>&1
status=$?
set -e
unset BARISTAOS_FAIL_AFTER
if [[ "${status}" -eq 0 ]]; then
  printf 'ci_systemd: BARISTAOS_FAIL_AFTER=health should fail the installer\n' >&2
  exit 1
fi
grep -q 'BARISTAOS_FAIL_AFTER=health' /logs/systemd-handoff-fail.log
if systemctl is-active --quiet baristaos.service; then
  printf 'ci_systemd: baristaos kept running after a failed handoff\n' >&2
  exit 1
fi
if systemctl is-enabled --quiet baristaos.service; then
  printf 'ci_systemd: baristaos stayed enabled after a failed handoff\n' >&2
  exit 1
fi
systemctl is-active --quiet smart-espresso.service
systemctl is-enabled --quiet smart-espresso.service

cat >/etc/systemd/system/old-baristaos.service <<'EOF'
[Unit]
Description=lookalike that must be left alone
[Service]
Type=simple
ExecStart=/bin/sleep infinity
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable old-baristaos.service

export BARISTAOS_EXEC_START=/opt/stubs/ok
export BARISTAOS_SERVICE_TYPE=notify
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
grep -q 'other enabled units look like BaristaOS: old-baristaos.service' /logs/systemd-ok.log
grep -q '^Type=notify$' /etc/systemd/system/baristaos.service
grep -q '^NotifyAccess=main$' /etc/systemd/system/baristaos.service
systemctl is-enabled --quiet old-baristaos.service

pid_before="$(systemctl show -p MainPID --value baristaos.service)"
bash /src/install.sh >/logs/systemd-restart.log 2>&1
pid_after="$(systemctl show -p MainPID --value baristaos.service)"
if [[ -z "${pid_before}" || "${pid_before}" == "${pid_after}" ]]; then
  printf 'ci_systemd: baristaos was not restarted (%s -> %s)\n' "${pid_before}" "${pid_after}" >&2
  exit 1
fi
systemctl is-active --quiet baristaos.service
grep -q '^Type=notify$' /etc/systemd/system/baristaos.service

# A failure after the unit file is replaced must bring the running service back.
saved_exec="$(grep '^ExecStart=' /etc/systemd/system/baristaos.service)"
export BARISTAOS_FAIL_AFTER=unit
export BARISTAOS_EXEC_START=/bin/false
set +e
bash /src/install.sh >/logs/systemd-rollback.log 2>&1
status=$?
set -e
if [[ "${status}" -eq 0 ]]; then
  printf 'ci_systemd: BARISTAOS_FAIL_AFTER=unit should fail the installer\n' >&2
  exit 1
fi
systemctl is-active --quiet baristaos.service
restored_exec="$(grep '^ExecStart=' /etc/systemd/system/baristaos.service)"
if [[ "${saved_exec}" != "${restored_exec}" ]]; then
  printf 'ci_systemd: unit was not restored (%s -> %s)\n' "${saved_exec}" "${restored_exec}" >&2
  exit 1
fi
grep -q 'Restored the previous /etc/systemd/system/baristaos.service' /logs/systemd-rollback.log

# The same failure with baristaos stopped but enabled: the previous unit
# comes back and stays enabled, and nothing is started.
systemctl stop baristaos.service
set +e
bash /src/install.sh >/logs/systemd-rollback-stopped.log 2>&1
status=$?
set -e
if [[ "${status}" -eq 0 ]]; then
  printf 'ci_systemd: BARISTAOS_FAIL_AFTER=unit should fail the installer\n' >&2
  exit 1
fi
restored_exec="$(grep '^ExecStart=' /etc/systemd/system/baristaos.service)"
if [[ "${saved_exec}" != "${restored_exec}" ]]; then
  printf 'ci_systemd: stopped unit was not restored (%s -> %s)\n' "${saved_exec}" "${restored_exec}" >&2
  exit 1
fi
if ! systemctl is-enabled --quiet baristaos.service; then
  printf 'ci_systemd: a failed install left baristaos disabled\n' >&2
  exit 1
fi
if systemctl is-active --quiet baristaos.service; then
  printf 'ci_systemd: a failed install started a service that was stopped\n' >&2
  exit 1
fi

printf 'ci_systemd: stop, enable, restart, notify, and rollback passed\n'
