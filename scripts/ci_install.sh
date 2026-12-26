#!/usr/bin/env bash
# Run install.sh inside a Debian container. Never talks to a Raspberry Pi.
#
# The arm/v7 cbor2 build is scripts/ci_cbor_armv7.sh, under QEMU.
# The systemd handoff is scripts/ci_systemd.sh.
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  printf 'ci_install: run this as root inside the container\n' >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
if [[ -n "${BARISTAOS_APT_MIRROR:-}" ]]; then
  security="${BARISTAOS_APT_SECURITY:-http://security.debian.org/debian-security}"
  for source in /etc/apt/sources.list /etc/apt/sources.list.d/*.sources; do
    [[ -f "${source}" ]] || continue
    sed -i \
      "s|http://deb.debian.org/debian-security|${security}|g; s|http://deb.debian.org/debian|${BARISTAOS_APT_MIRROR}|g" \
      "${source}"
  done
fi
apt-get -o Acquire::Retries=3 -o Acquire::http::Timeout=30 update
apt-get install -y ca-certificates curl sudo systemd git

if ! id keily >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash keily
fi

mkdir -p /logs
install_sh=/src/install.sh

if grep -n 'User=keily' "${install_sh}" /src/deploy/baristaos.service; then
  printf 'ci_install: the unit must not hardcode User=keily\n' >&2
  exit 1
fi

set +e
BARISTAOS_USER=no-such-user BARISTAOS_SOURCE=/src bash "${install_sh}" >/logs/missing-user.log 2>&1
status=$?
set -e
if [[ "${status}" -eq 0 ]]; then
  printf 'ci_install: a missing user should fail the installer\n' >&2
  exit 1
fi
if ! grep -q 'does not exist' /logs/missing-user.log; then
  printf 'ci_install: missing-user failure was not explained\n' >&2
  cat /logs/missing-user.log >&2
  exit 1
fi
if [[ -e /opt/baristaos ]]; then
  printf 'ci_install: a missing user must not create /opt/baristaos\n' >&2
  exit 1
fi

set +e
BARISTAOS_USER=root BARISTAOS_SOURCE=/src bash "${install_sh}" >/logs/root-user.log 2>&1
status=$?
set -e
if [[ "${status}" -eq 0 ]]; then
  printf 'ci_install: BARISTAOS_USER=root should fail\n' >&2
  exit 1
fi
grep -q 'must not run as root' /logs/root-user.log
if [[ -e /opt/baristaos ]]; then
  printf 'ci_install: rejecting root must not create /opt/baristaos\n' >&2
  exit 1
fi

set +e
env -u BARISTAOS_USER -u SUDO_USER bash "${install_sh}" >/logs/root-invoke.log 2>&1
status=$?
set -e
if [[ "${status}" -eq 0 ]]; then
  printf 'ci_install: root with no account should fail\n' >&2
  exit 1
fi
grep -q 'must not run as root' /logs/root-invoke.log

if grep -n 'chmod -R a+rX' "${install_sh}"; then
  printf 'ci_install: recursive a+rX must stay out of the installer\n' >&2
  exit 1
fi

export BARISTAOS_USER=keily
export BARISTAOS_SOURCE=/src
export BARISTAOS_EXTRAS=
export BARISTAOS_SKIP_START=1

bash "${install_sh}" 2>&1 | tee /logs/fresh-install.log

python_bin=/opt/baristaos/.venv/bin/python
test -x "${python_bin}"
sudo -u keily "${python_bin}" -c 'import sys; assert sys.version_info[:2] == (3, 13), sys.version'
sudo -u keily "${python_bin}" -c 'import baristaos'
if git -C /opt/baristaos -c safe.directory=/opt/baristaos rev-parse HEAD >/dev/null 2>&1; then
  ver="$(sudo -u keily "${python_bin}" -c 'import importlib.metadata as m; print(m.version("baristaos"))')"
  printf 'ci_install: package version %s\n' "${ver}"
  if [[ "${ver}" == "0.0.0" ]]; then
    printf 'ci_install: git history was usable but the version fell back to 0.0.0\n' >&2
    exit 1
  fi
fi

flow=/home/keily/.baristaos/flow.json
test -f "${flow}"
sudo -u keily "${python_bin}" - <<'PY'
import json
from pathlib import Path
payload = json.loads(Path("/home/keily/.baristaos/flow.json").read_text(encoding="utf-8"))
assert payload == {"pulses_per_liter": 5880.0}, payload
PY
grep -q '^User=keily$' /etc/systemd/system/baristaos.service
grep -q '^ExecStart=/opt/baristaos/.venv/bin/python /opt/baristaos/main.py$' \
  /etc/systemd/system/baristaos.service
grep -q 'Wrote /home/keily/.baristaos/flow.json' /logs/fresh-install.log

# A fresh install leaves only flow.json in the state folder. The service
# creates baristaos.db, its -wal and -shm, and any JSON store. The
# installer never does.
fresh_state="$(find /home/keily/.baristaos -mindepth 1 -printf '%P\n' | LC_ALL=C sort)"
if [[ "${fresh_state}" != "flow.json" ]]; then
  printf 'ci_install: after the fresh install: /home/keily/.baristaos holds more than flow.json:\n%s\n' \
    "${fresh_state}" >&2
  exit 1
fi

systemd-analyze verify /etc/systemd/system/baristaos.service

sudo -u keily mkdir -p /home/keily/.baristaos/shots
printf 'keep-flow-\x00\xff\n' | sudo -u keily tee /home/keily/.baristaos/flow.json >/dev/null
printf 'keep-shots-\x01\n' | sudo -u keily tee /home/keily/.baristaos/shot_history.json >/dev/null
printf 'keep-note-\x02\n' | sudo -u keily tee /home/keily/.baristaos/shots/note.json >/dev/null
printf 'keep-refs-\x03\n' | sudo -u keily tee /home/keily/.baristaos/reference_shots.json >/dev/null
printf 'keep-beans-\x04\n' | sudo -u keily tee /home/keily/.baristaos/beans.json >/dev/null
printf 'keep-beans-bak-\x05\n' | sudo -u keily tee /home/keily/.baristaos/beans.json.bak >/dev/null
# Shots and water since the last backflush and descale.
printf 'keep-maintenance-\x13\n' | sudo -u keily tee /home/keily/.baristaos/water_tank_maintenance.json >/dev/null
# The Visualizer account. baristaos/visualizer.py writes it with mode 0600.
printf 'keep-visualizer-\x06\n' | sudo -u keily tee /home/keily/.baristaos/visualizer.json >/dev/null
sudo -u keily chmod 0600 /home/keily/.baristaos/visualizer.json
# The MQTT broker's settings. baristaos/mqtt.py writes them with mode 0600.
printf 'keep-mqtt-\x11\n' | sudo -u keily tee /home/keily/.baristaos/mqtt.json >/dev/null
sudo -u keily chmod 0600 /home/keily/.baristaos/mqtt.json
# The Bluetooth scale. baristaos/scale.py writes it with mode 0600.
printf 'keep-scale-\x12\n' | sudo -u keily tee /home/keily/.baristaos/scale.json >/dev/null
sudo -u keily chmod 0600 /home/keily/.baristaos/scale.json
# The other JSON stores' backups. With SQLite the JSON files and their
# .bak copies are the rollback source.
printf 'keep-shots-bak-\x07\n' | sudo -u keily tee /home/keily/.baristaos/shot_history.json.bak >/dev/null
printf 'keep-refs-bak-\x08\n' | sudo -u keily tee /home/keily/.baristaos/reference_shots.json.bak >/dev/null
# The SQLite store with its WAL and shared-memory files, and the
# simulator's. baristaos/sqlite_store.py keeps all three at mode 0600.
printf 'SQLite format 3\x00keep-db-\x09\n' | sudo -u keily tee /home/keily/.baristaos/baristaos.db >/dev/null
printf 'keep-db-wal-\x0b\n' | sudo -u keily tee /home/keily/.baristaos/baristaos.db-wal >/dev/null
printf 'keep-db-shm-\x0c\n' | sudo -u keily tee /home/keily/.baristaos/baristaos.db-shm >/dev/null
printf 'SQLite format 3\x00keep-sim-db-\x0e\n' | sudo -u keily tee /home/keily/.baristaos/sim_baristaos.db >/dev/null
printf 'keep-sim-db-wal-\x0f\n' | sudo -u keily tee /home/keily/.baristaos/sim_baristaos.db-wal >/dev/null
printf 'keep-sim-db-shm-\x10\n' | sudo -u keily tee /home/keily/.baristaos/sim_baristaos.db-shm >/dev/null
sudo -u keily chmod 0600 /home/keily/.baristaos/baristaos.db* /home/keily/.baristaos/sim_baristaos.db*

# Each check names the file and the property that differs.
expect_content() {
  local when="$1" path="$2" expected="$3"
  if [[ ! -f "${path}" ]]; then
    printf 'ci_install: %s: %s is missing\n' "${when}" "${path}" >&2
    exit 1
  fi
  if ! cmp -s <(printf '%b' "${expected}") "${path}"; then
    printf 'ci_install: %s: the content of %s changed\n' "${when}" "${path}" >&2
    exit 1
  fi
}

expect_stat() {
  local when="$1" path="$2" property="$3" expected="$4" format actual
  case "${property}" in
    mode) format=%a ;;
    owner) format=%U ;;
    *)
      printf 'ci_install: unknown property %s\n' "${property}" >&2
      exit 1
      ;;
  esac
  if [[ ! -e "${path}" ]]; then
    printf 'ci_install: %s: %s is missing\n' "${when}" "${path}" >&2
    exit 1
  fi
  actual="$(stat -c "${format}" "${path}")"
  if [[ "${actual}" != "${expected}" ]]; then
    printf 'ci_install: %s: the %s of %s is %s, expected %s\n' \
      "${when}" "${property}" "${path}" "${actual}" "${expected}" >&2
    exit 1
  fi
}

# The planted files start with the mode and owner checked after the reinstall.
expect_stat 'before the reinstall' /home/keily/.baristaos/visualizer.json mode 600
expect_stat 'before the reinstall' /home/keily/.baristaos/visualizer.json owner keily
expect_stat 'before the reinstall' /home/keily/.baristaos/mqtt.json mode 600
expect_stat 'before the reinstall' /home/keily/.baristaos/mqtt.json owner keily
expect_stat 'before the reinstall' /home/keily/.baristaos/scale.json mode 600
expect_stat 'before the reinstall' /home/keily/.baristaos/scale.json owner keily

# A missing file is listed, not a sha256sum error, so the diff below names it.
hash_files() {
  local path
  for path in \
    /home/keily/.baristaos/flow.json \
    /home/keily/.baristaos/shot_history.json \
    /home/keily/.baristaos/shots/note.json \
    /home/keily/.baristaos/reference_shots.json \
    /home/keily/.baristaos/beans.json \
    /home/keily/.baristaos/beans.json.bak \
    /home/keily/.baristaos/visualizer.json \
    /home/keily/.baristaos/water_tank_maintenance.json \
    /home/keily/.baristaos/mqtt.json \
    /home/keily/.baristaos/scale.json \
    /home/keily/.baristaos/shot_history.json.bak \
    /home/keily/.baristaos/reference_shots.json.bak \
    /home/keily/.baristaos/baristaos.db \
    /home/keily/.baristaos/baristaos.db-wal \
    /home/keily/.baristaos/baristaos.db-shm \
    /home/keily/.baristaos/sim_baristaos.db \
    /home/keily/.baristaos/sim_baristaos.db-wal \
    /home/keily/.baristaos/sim_baristaos.db-shm; do
    if [[ -f "${path}" ]]; then
      sha256sum "${path}"
    else
      printf 'missing  %s\n' "${path}"
    fi
  done
}

# Every entry in the state folder, with its type, owner and mode. A file
# the reinstall creates, moves, deletes or gives away shows in the diff.
list_state() {
  find /home/keily/.baristaos -printf '%P %y %u %m\n' | LC_ALL=C sort
}

mkdir -p /root/.smart_espresso
printf 'root-marker\n' >/root/.smart_espresso/marker

before="$(hash_files)"
before_listing="$(list_state)"
bash "${install_sh}" 2>&1 | tee /logs/reinstall.log
after="$(hash_files)"
after_listing="$(list_state)"
if [[ "${before}" != "${after}" ]]; then
  printf 'ci_install: after the reinstall: the content of saved files changed (< before, > after):\n' >&2
  diff <(printf '%s\n' "${before}") <(printf '%s\n' "${after}") >&2 || true
  exit 1
fi
if [[ "${before_listing}" != "${after_listing}" ]]; then
  printf 'ci_install: after the reinstall: /home/keily/.baristaos gained or lost files, or one changed type, owner or mode (< before, > after):\n' >&2
  diff <(printf '%s\n' "${before_listing}") <(printf '%s\n' "${after_listing}") >&2 || true
  exit 1
fi
grep -q 'Keeping existing /home/keily/.baristaos/flow.json' /logs/reinstall.log
after_reinstall='after the reinstall'
expect_content "${after_reinstall}" /home/keily/.baristaos/flow.json 'keep-flow-\x00\xff\n'
expect_content "${after_reinstall}" /home/keily/.baristaos/shot_history.json 'keep-shots-\x01\n'
expect_content "${after_reinstall}" /home/keily/.baristaos/shots/note.json 'keep-note-\x02\n'
expect_content "${after_reinstall}" /home/keily/.baristaos/reference_shots.json 'keep-refs-\x03\n'
expect_content "${after_reinstall}" /home/keily/.baristaos/beans.json 'keep-beans-\x04\n'
expect_content "${after_reinstall}" /home/keily/.baristaos/beans.json.bak 'keep-beans-bak-\x05\n'
expect_content "${after_reinstall}" /home/keily/.baristaos/visualizer.json 'keep-visualizer-\x06\n'
expect_stat "${after_reinstall}" /home/keily/.baristaos/visualizer.json mode 600
expect_stat "${after_reinstall}" /home/keily/.baristaos/visualizer.json owner keily
expect_content "${after_reinstall}" /home/keily/.baristaos/water_tank_maintenance.json 'keep-maintenance-\x13\n'
expect_content "${after_reinstall}" /home/keily/.baristaos/mqtt.json 'keep-mqtt-\x11\n'
expect_stat "${after_reinstall}" /home/keily/.baristaos/mqtt.json mode 600
expect_stat "${after_reinstall}" /home/keily/.baristaos/mqtt.json owner keily
expect_content "${after_reinstall}" /home/keily/.baristaos/scale.json 'keep-scale-\x12\n'
expect_stat "${after_reinstall}" /home/keily/.baristaos/scale.json mode 600
expect_stat "${after_reinstall}" /home/keily/.baristaos/scale.json owner keily
expect_content "${after_reinstall}" /home/keily/.baristaos/shot_history.json.bak 'keep-shots-bak-\x07\n'
expect_content "${after_reinstall}" /home/keily/.baristaos/reference_shots.json.bak 'keep-refs-bak-\x08\n'
expect_content "${after_reinstall}" /home/keily/.baristaos/baristaos.db 'SQLite format 3\x00keep-db-\x09\n'
expect_content "${after_reinstall}" /home/keily/.baristaos/baristaos.db-wal 'keep-db-wal-\x0b\n'
expect_content "${after_reinstall}" /home/keily/.baristaos/baristaos.db-shm 'keep-db-shm-\x0c\n'
expect_content "${after_reinstall}" /home/keily/.baristaos/sim_baristaos.db 'SQLite format 3\x00keep-sim-db-\x0e\n'
expect_content "${after_reinstall}" /home/keily/.baristaos/sim_baristaos.db-wal 'keep-sim-db-wal-\x0f\n'
expect_content "${after_reinstall}" /home/keily/.baristaos/sim_baristaos.db-shm 'keep-sim-db-shm-\x10\n'

grep -q 'User=keily' /etc/systemd/system/baristaos.service
systemd-analyze verify /etc/systemd/system/baristaos.service
test -f /root/.smart_espresso/marker
test ! -e /home/keily/.baristaos/marker

# The account's directory is in use above, so root's old state stayed put.
# An unused directory receives that state, and a missing env file is copied.
rm -rf /home/keily/.baristaos
rm -f /root/.smart_espresso/marker
printf 'legacy-flow-\x00\n' >/root/.smart_espresso/flow.json
printf 'legacy-shot-\x01\n' >/root/.smart_espresso/shot_history.json
printf 'legacy-beans-\x02\n' >/root/.smart_espresso/beans.json
rm -f /etc/baristaos.env
printf 'HA_ENABLE=True\nHA_TOKEN=keep-me\n' >/etc/smart-espresso.env
chmod 0600 /etc/smart-espresso.env
bash "${install_sh}" 2>&1 | tee /logs/migrate-root.log
cmp -s <(printf 'legacy-flow-\x00\n') /home/keily/.baristaos/flow.json
cmp -s <(printf 'legacy-shot-\x01\n') /home/keily/.baristaos/shot_history.json
cmp -s <(printf 'legacy-beans-\x02\n') /home/keily/.baristaos/beans.json
test ! -e /root/.smart_espresso
test "$(stat -c %U /home/keily/.baristaos/flow.json)" = keily
cmp -s /etc/smart-espresso.env /etc/baristaos.env
test "$(stat -c %a /etc/baristaos.env)" = 600
test -f /etc/smart-espresso.env

# Same move for ~/.smart_espresso in the service account's own home.
rm -rf /home/keily/.baristaos
sudo -u keily mkdir -p /home/keily/.smart_espresso
printf 'user-legacy\n' | sudo -u keily tee /home/keily/.smart_espresso/shot_history.json >/dev/null
bash "${install_sh}" 2>&1 | tee /logs/migrate-home.log
cmp -s <(printf 'user-legacy\n') /home/keily/.baristaos/shot_history.json
test ! -e /home/keily/.smart_espresso
sudo -u keily "${python_bin}" - <<'PY'
import json
from pathlib import Path
payload = json.loads(Path("/home/keily/.baristaos/flow.json").read_text(encoding="utf-8"))
assert payload == {"pulses_per_liter": 5880.0}, payload
PY

# A root-run BaristaOS unit stored state in /root/.baristaos, not the old name.
rm -rf /home/keily/.baristaos
mkdir -p /root/.baristaos
printf 'root-baristaos\n' >/root/.baristaos/shot_history.json
bash "${install_sh}" 2>&1 | tee /logs/migrate-root-baristaos.log
cmp -s <(printf 'root-baristaos\n') /home/keily/.baristaos/shot_history.json
test ! -e /root/.baristaos
test "$(stat -c %U /home/keily/.baristaos/shot_history.json)" = keily

printf 'ci_install: fresh install, reinstall, and state move passed\n'
