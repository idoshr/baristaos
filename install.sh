#!/usr/bin/env bash
# Install or update BaristaOS on Raspberry Pi OS (Bullseye or Bookworm).
#
# One command from a checkout:
#   sudo ./install.sh
#
# One command without a checkout (this file on the default branch):
#   curl -fsSL https://raw.githubusercontent.com/idoshr/baristaos/main/install.sh | sudo bash
#
# Root is required for /opt/baristaos, uv, and the systemd unit. The
# service runs as BARISTAOS_USER, or the account that invoked sudo, or
# the User= already in the unit. It is never pinned to one name.
#
# A second run updates the checkout and the venv in place. It does not
# delete, move or rewrite ~/.baristaos/flow.json or any other file already
# in ~/.baristaos. That includes the SQLite store, baristaos.db with its
# -wal and -shm (sim_baristaos.db in the simulator), and the JSON files
# it replaced: shot_history.json, reference_shots.json and beans.json and
# their .bak copies, the backup and the rollback source. The only file
# this script creates there is a missing flow.json, with pulses_per_liter
# 5880. The database is created by the service, never by this script.
# scripts/ci_install.sh checks this in CI.
#
# On armv7l (and armv6l) the script exports CBOR2_BUILD_C_EXTENSION=0
# before installing dependencies. The cbor2<6 pin stays.
set -euo pipefail

PREFIX="${BARISTAOS_PREFIX:-/opt/baristaos}"
REPO="${BARISTAOS_REPO:-https://github.com/idoshr/baristaos.git}"
REF="${BARISTAOS_REF:-main}"
UNIT_PATH="/etc/systemd/system/baristaos.service"
ENV_PATH="/etc/baristaos.env"
LEGACY_UNIT="${BARISTAOS_LEGACY_UNIT:-smart-espresso}"
LEGACY_UNIT="${LEGACY_UNIT%.service}.service"

log() {
  # stderr so command substitutions only capture values, not the transcript.
  printf 'baristaos-install: %s\n' "$*" >&2
}

die() {
  printf 'baristaos-install: ERROR: %s\n' "$*" >&2
  exit 1
}

trap 'status=$?; printf "baristaos-install: ERROR: stopped at line %s (exit %s).\n" "$LINENO" "$status" >&2; exit "$status"' ERR

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  if [[ ! -f "${BASH_SOURCE[0]:-}" ]]; then
    die "This step needs root. A piped script cannot re-run itself with sudo. Run: curl -fsSL https://raw.githubusercontent.com/idoshr/baristaos/main/install.sh | sudo bash"
  fi
  if ! command -v sudo >/dev/null 2>&1; then
    die "sudo is not installed, and this step needs root for ${PREFIX}, uv, and systemd. Install sudo, or run this script as root."
  fi
  log "Root is required for ${PREFIX}, uv, and the systemd unit. Re-running with sudo."
  exec sudo --preserve-env=BARISTAOS_USER,BARISTAOS_SOURCE,BARISTAOS_REF,BARISTAOS_REPO,BARISTAOS_EXTRAS,BARISTAOS_ARCH,BARISTAOS_PREFIX,BARISTAOS_SKIP_START,BARISTAOS_EXEC_START,BARISTAOS_SERVICE_TYPE,BARISTAOS_HEALTH_URL,BARISTAOS_HEALTH_TIMEOUT,BARISTAOS_LEGACY_UNIT,BARISTAOS_FAIL_AFTER \
    bash "${BASH_SOURCE[0]}" "$@"
fi

arch="$(uname -m)"
if [[ -n "${BARISTAOS_ARCH:-}" ]]; then
  log "BARISTAOS_ARCH=${BARISTAOS_ARCH} overrides uname -m (${arch}). Use this only in a test or a chroot whose uname is wrong."
  arch="${BARISTAOS_ARCH}"
fi

resolve_user() {
  if [[ -n "${BARISTAOS_USER:-}" ]]; then
    printf '%s\n' "${BARISTAOS_USER}"
    return
  fi
  if [[ -f "${UNIT_PATH}" ]]; then
    local existing
    existing="$(sed -n 's/^User=//p' "${UNIT_PATH}" | head -n 1 || true)"
    if [[ -n "${existing}" ]]; then
      printf '%s\n' "${existing}"
      return
    fi
  fi
  if [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
    printf '%s\n' "${SUDO_USER}"
    return
  fi
  die "The service must not run as root, and no Pi account was given. Set BARISTAOS_USER to that account, or run sudo ./install.sh from it. Nothing was written."
}

require_user() {
  local user="$1"
  if [[ "${user}" == "root" ]]; then
    die "The service must not run as root. Shot history would be stored in /root. Set BARISTAOS_USER to the Pi account. Nothing was written."
  fi
  if ! id "${user}" >/dev/null 2>&1; then
    die "User ${user} does not exist. Create that account, or set BARISTAOS_USER to an account that is already on this Pi. Nothing was written."
  fi
  local home
  home="$(getent passwd "${user}" | cut -d: -f6)"
  if [[ -z "${home}" || ! -d "${home}" ]]; then
    die "User ${user} has no home directory. Shot history would have nowhere to live. Nothing was written."
  fi
  printf '%s\n' "${home}"
}

install_packages() {
  local missing=()
  command -v git >/dev/null 2>&1 || missing+=(git)
  command -v curl >/dev/null 2>&1 || missing+=(curl)
  if [[ ! -f /etc/ssl/certs/ca-certificates.crt ]]; then
    missing+=(ca-certificates)
  fi
  if [[ "${#missing[@]}" -eq 0 ]]; then
    return
  fi
  if ! command -v apt-get >/dev/null 2>&1; then
    die "Missing ${missing[*]}, and apt-get is not available. Install those packages, then re-run."
  fi
  log "Installing packages (needs root and the network): ${missing[*]}"
  apt-get -o Acquire::Retries=3 -o Acquire::http::Timeout=30 update
  apt-get install -y "${missing[@]}"
}

install_uv() {
  if command -v uv >/dev/null 2>&1; then
    log "uv is already installed ($(command -v uv))."
    return
  fi
  log "Installing uv into /usr/local/bin (needs root and the network)."
  curl -fsSL https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
  if ! command -v uv >/dev/null 2>&1; then
    die "The uv installer finished but uv is not on PATH. Expected /usr/local/bin/uv."
  fi
}

trust_checkout() {
  local user="$1"
  if [[ ! -e "${PREFIX}/.git" ]]; then
    return
  fi
  local owner
  owner="$(stat -c %U "${PREFIX}")"
  if [[ "${owner}" != "root" && "${owner}" != "${user}" ]]; then
    die "${PREFIX} is owned by ${owner}, not root or ${user}. Refusing to trust that checkout. Change the owner, or move the directory aside. Nothing under the service user's home was changed."
  fi
}

run_git() {
  # Hooks and core.hooksPath from a user-owned checkout must not run as root.
  local user="$1"
  shift
  if [[ "$(stat -c %U "${PREFIX}")" == "${user}" ]]; then
    runuser -u "${user}" -- git -C "${PREFIX}" "$@"
  else
    git -C "${PREFIX}" "$@"
  fi
}

sync_source() {
  local user="$1"
  if [[ -n "${BARISTAOS_SOURCE:-}" ]]; then
    if [[ ! -d "${BARISTAOS_SOURCE}" ]]; then
      die "BARISTAOS_SOURCE is not a directory: ${BARISTAOS_SOURCE}"
    fi
    log "Copying ${BARISTAOS_SOURCE} to ${PREFIX}. The venv already there is left in place."
    mkdir -p "${PREFIX}"
    tar -C "${BARISTAOS_SOURCE}" \
      --exclude .venv \
      --exclude .python \
      --exclude .cache \
      -cf - . | tar -C "${PREFIX}" -xf -
    return
  fi
  if [[ -d "${PREFIX}/.git" ]]; then
    trust_checkout "${user}"
    log "Updating the git checkout at ${PREFIX} (${REF})."
    run_git "${user}" fetch origin "${REF}"
    run_git "${user}" checkout "${REF}"
    run_git "${user}" pull --ff-only origin "${REF}"
    return
  fi
  if [[ -e "${PREFIX}" ]] && [[ -n "$(ls -A "${PREFIX}" 2>/dev/null || true)" ]]; then
    die "${PREFIX} exists but is not a git checkout. Move it aside or set BARISTAOS_SOURCE. Nothing under the service user's home was changed."
  fi
  log "Cloning ${REPO} (${REF}) into ${PREFIX}."
  git clone --branch "${REF}" "${REPO}" "${PREFIX}"
}

choose_spec() {
  if [[ -n "${BARISTAOS_EXTRAS+x}" ]]; then
    if [[ -z "${BARISTAOS_EXTRAS}" ]]; then
      printf '%s\n' "."
    else
      printf '%s\n' ".[${BARISTAOS_EXTRAS}]"
    fi
    return
  fi
  if [[ -r /proc/device-tree/model ]] && tr -d '\0' </proc/device-tree/model | grep -q 'Raspberry Pi'; then
    printf '%s\n' ".[pi,dht]"
    return
  fi
  case "${arch}" in
    arm* | aarch64)
      printf '%s\n' ".[pi,dht]"
      ;;
    *)
      printf '%s\n' "."
      ;;
  esac
}

install_pi_build_tools() {
  local spec="$1"
  if [[ "${spec}" != *pi* && "${spec}" != *dht* ]]; then
    return
  fi
  if ! command -v apt-get >/dev/null 2>&1; then
    log "apt-get is not available. Skipping build tools. A source build of the Pi extras may fail."
    return
  fi
  log "Installing build tools for the Pi extras (needs root and the network)."
  apt-get -o Acquire::Retries=3 -o Acquire::http::Timeout=30 update
  apt-get install -y build-essential libgpiod-dev
}

run_as_checkout_owner() {
  # setup.py in a checkout the service account can write must not run as root.
  local user="$1"
  shift
  local owner
  owner="$(stat -c %U "${PREFIX}")"
  if [[ "${owner}" == "${user}" && "${user}" != "root" ]]; then
    if ! command -v runuser >/dev/null 2>&1; then
      die "runuser is required so the build does not run as root in ${PREFIX}, which ${user} owns."
    fi
    runuser -u "${user}" -- "$@"
  else
    "$@"
  fi
}

install_python() {
  local spec="$1"
  local user="$2"
  export UV_PYTHON_INSTALL_DIR="${PREFIX}/.python"
  export UV_LINK_MODE=copy
  local owner uv_bin
  owner="$(stat -c %U "${PREFIX}")"
  uv_bin="$(command -v uv)"
  if [[ "${owner}" == "${user}" && "${user}" != "root" ]]; then
    log "Checkout is owned by ${user}. Python and the package build run as ${user}, not root."
  fi
  log "Installing CPython 3.13 into ${UV_PYTHON_INSTALL_DIR}."
  run_as_checkout_owner "${user}" "${uv_bin}" python install 3.13
  run_as_checkout_owner "${user}" "${uv_bin}" venv "${PREFIX}/.venv" --python 3.13 --allow-existing
  case "${arch}" in
    armv7l | armv6l)
      export CBOR2_BUILD_C_EXTENSION=0
      log "32-bit ARM (${arch}): CBOR2_BUILD_C_EXTENSION=0 before dependencies. The cbor2<6 pin stays."
      ;;
  esac
  log "CBOR2_BUILD_C_EXTENSION=${CBOR2_BUILD_C_EXTENSION-<unset>}"
  # setuptools-scm runs git as this user. A root-owned install of a
  # checkout owned by someone else is "dubious" unless the directory is
  # named. rev-parse does not run checkout hooks.
  export GIT_CONFIG_COUNT=1
  export GIT_CONFIG_KEY_0=safe.directory
  export GIT_CONFIG_VALUE_0="${PREFIX}"
  if git -C "${PREFIX}" -c "safe.directory=${PREFIX}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    unset SETUPTOOLS_SCM_PRETEND_VERSION SETUPTOOLS_SCM_PRETEND_VERSION_FOR_BARISTAOS
    log "Package version comes from git history in ${PREFIX}."
  else
    # Only baristaos takes the fallback. The global variable would also
    # stamp a dependency built from source (cbor2 on armv7) with this
    # version, and uv rejects that build.
    export SETUPTOOLS_SCM_PRETEND_VERSION_FOR_BARISTAOS="${SETUPTOOLS_SCM_PRETEND_VERSION_FOR_BARISTAOS:-${SETUPTOOLS_SCM_PRETEND_VERSION:-0.0.0}}"
    unset SETUPTOOLS_SCM_PRETEND_VERSION
    log "This checkout has no usable git history. Using version ${SETUPTOOLS_SCM_PRETEND_VERSION_FOR_BARISTAOS}."
  fi
  log "Installing ${spec} into ${PREFIX}/.venv."
  (
    cd "${PREFIX}"
    run_as_checkout_owner "${user}" "${uv_bin}" pip install --python "${PREFIX}/.venv/bin/python" -e "${spec}"
  )
  set_runtime_permissions "${user}"
}

set_runtime_permissions() {
  local user="$1"
  # The service user must walk the checkout and execute the venv.
  # .git is left alone. Source files are not marked executable.
  # -P and -type f: do not follow a symlink planted in the venv.
  # Every repair runs as the checkout owner. chmod follows a symlink, and
  # an owner who swaps a listed file for one between find and chmod must
  # not get root to change the mode of a file outside the checkout.
  # As that owner, only the owner's own entries can be changed.
  local mine=()
  if [[ "$(stat -c %U "${PREFIX}")" == "${user}" && "${user}" != "root" ]]; then
    mine=(-user "${user}")
  fi
  run_as_checkout_owner "${user}" find -P "${PREFIX}" \
    \( -path "${PREFIX}/.git" -o -path "${PREFIX}/.git/*" \) -prune -o \
    -type d "${mine[@]}" -exec chmod 755 {} +
  if [[ -d "${PREFIX}/.venv/bin" ]]; then
    run_as_checkout_owner "${user}" find -P "${PREFIX}/.venv/bin" -type f "${mine[@]}" -exec chmod 755 {} +
  fi
  if [[ -d "${PREFIX}/.python" ]]; then
    run_as_checkout_owner "${user}" find -P "${PREFIX}/.python" -type f "${mine[@]}" \( -name 'python*' -o -name '*.so' \) -exec chmod 755 {} +
  fi
  if [[ -d "${PREFIX}/.venv" ]]; then
    run_as_checkout_owner "${user}" find -P "${PREFIX}/.venv" -name '*.so' -type f "${mine[@]}" -exec chmod 755 {} +
  fi
  # Add read access. Do not clear the execute bit: install.sh and other
  # tracked scripts must stay executable or the next git pull refuses.
  run_as_checkout_owner "${user}" find -P "${PREFIX}" \
    \( -path "${PREFIX}/.git" -o -path "${PREFIX}/.git/*" \
       -o -path "${PREFIX}/.venv" -o -path "${PREFIX}/.venv/*" \
       -o -path "${PREFIX}/.python" -o -path "${PREFIX}/.python/*" \) -prune -o \
    -type f "${mine[@]}" -exec chmod a+r {} +
}

occupied() {
  # A symlink is not a directory we own. An empty directory is not a choice.
  [[ -d "$1" && ! -L "$1" ]] || return 1
  (
    shopt -s nullglob dotglob
    entries=("$1"/*)
    [[ ${#entries[@]} -gt 0 ]]
  )
}

migrate_legacy_state() {
  local user="$1"
  local home="$2"
  local new="${home}/.baristaos"
  local old="${home}/.smart_espresso"
  local group
  group="$(id -gn "${user}")"
  if [[ -L "${new}" || ( -e "${new}" && ! -d "${new}" ) ]]; then
    die "${new} is not a real directory. Refusing to replace it. Nothing was moved."
  fi
  if occupied "${new}"; then
    log "Keeping existing ${new}. Legacy state was not moved."
    return
  fi
  local source=""
  if occupied "${old}"; then
    source="${old}"
  elif [[ "${user}" != "root" ]] && occupied /root/.baristaos; then
    # The hand-installed unit had no User=, so the running state is root's.
    source="/root/.baristaos"
  elif [[ "${user}" != "root" && -d /root/.smart_espresso && ! -L /root/.smart_espresso ]]; then
    source="/root/.smart_espresso"
  fi
  if [[ -z "${source}" ]]; then
    return
  fi
  local stage="${new}.partial"
  if [[ -e "${stage}" ]]; then
    die "${stage} is left from a move that did not finish. Check it, remove it, and re-run. ${new} was not replaced."
  fi
  chown -R "${user}:${group}" "${source}" || die "Could not give ${source} to ${user}. Nothing was moved."
  local src_dev dest_dev
  src_dev="$(stat -c %d "${source}")"
  dest_dev="$(stat -c %d "${home}")"
  if [[ "${src_dev}" == "${dest_dev}" ]]; then
    if [[ -d "${new}" ]]; then
      rmdir "${new}" || die "${new} is not empty. Refusing to overwrite it. ${source} was not moved."
    fi
    mv "${source}" "${new}" || die "Could not move ${source} to ${new}. The old folder was not deleted."
    MOVED_FROM="${source}"
    MOVED_TO="${new}"
    log "Moved saved state from ${source} to ${new} and gave it to ${user}."
    return
  fi
  # A cross-filesystem mv copies, and a failed copy can leave a partial
  # directory. Stage it under another name and publish only after it lands.
  cp -a "${source}" "${stage}" || {
    rm -rf "${stage}"
    die "Could not copy ${source} to ${stage}. The old folder was not deleted, and any partial copy was removed."
  }
  if [[ -d "${new}" ]]; then
    rmdir "${new}" || {
      rm -rf "${stage}"
      die "${new} is not empty. Refusing to overwrite it. ${source} was not moved."
    }
  fi
  mv "${stage}" "${new}" || die "Could not publish ${new}. The staged copy is still ${stage}. ${source} was not deleted."
  rm -rf "${source}" || die "Published ${new}, but could not remove ${source}. Remove that folder by hand."
  MOVED_FROM="${source}"
  MOVED_TO="${new}"
  log "Copied saved state from ${source} to ${new} and gave it to ${user}."
}

write_flow_json() {
  local user="$1"
  local home="$2"
  local state="${home}/.baristaos"
  local flow="${state}/flow.json"
  local group uid gid
  group="$(id -gn "${user}")"
  uid="$(id -u "${user}")"
  gid="$(id -g "${user}")"
  if [[ -L "${state}" || ( -e "${state}" && ! -d "${state}" ) ]]; then
    die "${state} is not a real directory. Refusing to replace it."
  fi
  if [[ ! -d "${state}" ]]; then
    install -d -o "${user}" -g "${group}" -m 0755 "${state}"
    log "Created ${state}."
  fi
  if [[ -e "${flow}" || -L "${flow}" ]]; then
    log "Keeping existing ${flow}."
    return
  fi
  # Open with O_NOFOLLOW and fchown the fd. A name swapped for a symlink
  # after this cannot redirect the owner change onto another file.
  # Run as the service account. A user-owned venv can contain a .pth
  # hook, and this process must not execute that hook as root.
  runuser -u "${user}" -- "${PREFIX}/.venv/bin/python" - "${flow}" "${uid}" "${gid}" <<'PY'
import os
import sys

path, uid, gid = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
try:
    fd = os.open(path, flags, 0o644)
except FileExistsError:
    sys.exit(0)
except OSError as error:
    sys.stderr.write(f"could not create {path}: {error}\n")
    sys.exit(1)
try:
    os.fchown(fd, uid, gid)
    os.write(fd, b'{"pulses_per_liter":5880.0}\n')
    os.fchmod(fd, 0o644)
finally:
    os.close(fd)
PY
  log "Wrote ${flow} with pulses_per_liter 5880."
}

write_env_file() {
  if [[ -e "${ENV_PATH}" ]]; then
    log "Keeping existing ${ENV_PATH}."
    return
  fi
  if [[ -f /etc/smart-espresso.env && ! -L /etc/smart-espresso.env ]]; then
    install -o root -g root -m 0600 /etc/smart-espresso.env "${ENV_PATH}"
    log "Copied /etc/smart-espresso.env to ${ENV_PATH} (mode 0600). The old file was left in place."
    return
  fi
  cat >"${ENV_PATH}" <<'EOF'
# Optional environment for the baristaos service.
# systemd reads this file as root before dropping to User=.
# HA_ENABLE=True
# HA_URL=http://127.0.0.1:8123
# HA_TOKEN=
# Minutes until the group counts as heat-soaked. 0 turns the timer off.
# HEAT_SOAK_MINUTES=25
# Shot time window in seconds and target volume in ml, for the dial-in hint.
# SHOT_TIME_LOW_S=25
# SHOT_TIME_HIGH_S=30
# SHOT_TARGET_ML=36
# Boiler pressures, in bar, that read as ready. See Configuration in the
# README for the other THRESHOLD_* settings.
# THRESHOLD_READY_MIN_BAR=0.8
# THRESHOLD_READY_MAX_BAR=1.6
# Maintenance reminders: shots or litres until one is due. 0 is off.
# BACKFLUSH_AFTER_SHOTS=0
# BACKFLUSH_AFTER_LITERS=0
# DESCALE_AFTER_SHOTS=0
# DESCALE_AFTER_LITERS=0
EOF
  chmod 0600 "${ENV_PATH}"
  log "Wrote ${ENV_PATH} (mode 0600). An existing file is never replaced."
}

supplementary_groups() {
  local user="$1"
  local found=()
  local group
  for group in i2c spi gpio; do
    if getent group "${group}" >/dev/null 2>&1; then
      usermod -aG "${group}" "${user}"
      found+=("${group}")
    fi
  done
  if [[ "${#found[@]}" -eq 0 ]]; then
    log "No i2c, spi, or gpio group on this machine. The unit will not list SupplementaryGroups."
    return
  fi
  log "Added ${user} to: ${found[*]}"
  printf 'SupplementaryGroups=%s\n' "${found[*]}"
}

write_unit() {
  local user="$1"
  local groups_line="$2"
  local tmp
  if [[ -f "${UNIT_PATH}" ]]; then
    UNIT_BACKUP="$(mktemp)"
    cp -a "${UNIT_PATH}" "${UNIT_BACKUP}"
  fi
  tmp="$(mktemp)"
  {
    cat <<EOF
[Unit]
Description=BaristaOS monitor
After=network-online.target time-sync.target
Wants=network-online.target time-sync.target

[Service]
User=${user}
EOF
    if [[ -n "${groups_line}" ]]; then
      printf '%s\n' "${groups_line}"
    fi
    local service_type="${BARISTAOS_SERVICE_TYPE:-notify}"
    cat <<EOF
Type=${service_type}
EOF
    if [[ "${service_type}" == "notify" ]]; then
      printf '%s\n' "NotifyAccess=main" "WatchdogSec=30"
    fi
    cat <<EOF
WorkingDirectory=${PREFIX}
EnvironmentFile=-/etc/baristaos.env
ExecStart=${BARISTAOS_EXEC_START:-${PREFIX}/.venv/bin/python ${PREFIX}/main.py}
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
  } >"${tmp}"
  install -m 0644 "${tmp}" "${UNIT_PATH}"
  rm -f "${tmp}"
  log "Wrote ${UNIT_PATH} with User=${user}."
  UNIT_WRITTEN=1
}

on_exit() {
  local status=$?
  trap - EXIT ERR
  if [[ "${status}" -eq 0 ]]; then
    rm -f "${UNIT_BACKUP:-}"
    exit 0
  fi
  if [[ -d /run/systemd/system ]]; then
    # The new service may be running: it passed the health check and the
    # legacy handoff failed after it. Stop it before its state moves back
    # or another service starts on the same port and sensors.
    if [[ "${BARISTAOS_STARTED:-0}" -eq 1 ]] && ! systemctl stop baristaos.service; then
      log "Could not stop the new baristaos, so nothing was rolled back. Saved state stays where the new service has it."
      if [[ -n "${UNIT_BACKUP:-}" && -f "${UNIT_BACKUP}" ]]; then
        log "The previous unit is kept at ${UNIT_BACKUP}. Copy it to ${UNIT_PATH} to go back by hand."
      fi
      exit "${status}"
    fi
    restore_moved_state
    # Put the previous unit and its enabled state back even when it was
    # not running: a failed install must not leave a stopped Pi with a
    # new unit, or with baristaos disabled at boot.
    if [[ -n "${UNIT_BACKUP:-}" && -f "${UNIT_BACKUP}" ]]; then
      install -m 0644 "${UNIT_BACKUP}" "${UNIT_PATH}"
      systemctl daemon-reload || log "Could not reload systemd after restoring ${UNIT_PATH}."
      log "Restored the previous ${UNIT_PATH}."
    fi
    if [[ "${BARISTAOS_WAS_ENABLED:-0}" -eq 1 ]]; then
      systemctl enable baristaos.service || log "Could not enable baristaos again."
    elif [[ "${UNIT_WRITTEN:-0}" -eq 1 ]]; then
      systemctl disable baristaos.service || log "Could not disable the new baristaos unit."
    fi
    if [[ "${BARISTAOS_WAS_ACTIVE:-0}" -eq 1 ]]; then
      systemctl start baristaos.service || log "Could not restart the baristaos unit that was stopped."
    fi
    if [[ "${LEGACY_WAS_ACTIVE:-0}" -eq 1 ]]; then
      systemctl start "${LEGACY_UNIT}" || log "Could not restart ${LEGACY_UNIT}."
    fi
  fi
  rm -f "${UNIT_BACKUP:-}"
  exit "${status}"
}

stop_baristaos_for_move() {
  if [[ ! -d /run/systemd/system ]]; then
    return
  fi
  if systemctl is-enabled --quiet baristaos.service; then
    BARISTAOS_WAS_ENABLED=1
  fi
  if systemctl is-active --quiet baristaos.service; then
    BARISTAOS_WAS_ACTIVE=1
    log "Stopping baristaos so it can flush saved state before that state is moved."
    systemctl stop baristaos.service || die "Could not stop baristaos. Saved state was not moved."
  fi
}

stop_legacy_writer() {
  if [[ -n "${BARISTAOS_SKIP_START:-}" || ! -d /run/systemd/system ]]; then
    return
  fi
  if systemctl is-active --quiet "${LEGACY_UNIT}"; then
    LEGACY_WAS_ACTIVE=1
    log "Stopping ${LEGACY_UNIT} before saved state is moved. It stays enabled until baristaos passes the health check."
    systemctl stop "${LEGACY_UNIT}" || die "Could not stop ${LEGACY_UNIT}. It was not disabled."
  fi
}

env_value() {
  # Last NAME= line in the env file, quotes and surrounding blanks removed.
  local name="$1" line value
  [[ -f "${ENV_PATH}" ]] || return 0
  # systemd allows blanks around the name: WEB_PORT = 9000 is a setting.
  line="$(grep -E "^[[:space:]]*${name}[[:space:]]*=" "${ENV_PATH}" | tail -n 1 || true)"
  [[ -n "${line}" ]] || return 0
  value="${line#*=}"
  value="${value//\"/}"
  value="${value//\'/}"
  value="${value#"${value%%[![:space:]]*}"}"
  value="${value%"${value##*[![:space:]]}"}"
  printf '%s\n' "${value}"
}

web_enabled() {
  # The same false words as baristaos.utils.strtobool, in any case.
  local value
  value="$(env_value WEB_ENABLE)"
  case "${value,,}" in
    false | no | 0 | off | n) return 1 ;;
  esac
  return 0
}

web_port() {
  local value
  value="$(env_value WEB_PORT)"
  printf '%s\n' "${value:-8080}"
}

web_host() {
  # The dashboard binds WEB_HOST. A wildcard answers on loopback; a
  # specific address may not.
  local value
  value="$(env_value WEB_HOST)"
  case "${value}" in
    "" | 0.0.0.0 | "::" | "[::]") printf '%s\n' "127.0.0.1" ;;
    *:*)
      value="${value#[}"
      printf '[%s]\n' "${value%]}"
      ;;
    *) printf '%s\n' "${value}" ;;
  esac
}

health_check() {
  local timeout="${BARISTAOS_HEALTH_TIMEOUT:-45}"
  local i=0
  if ! web_enabled; then
    while [[ "${i}" -lt "${timeout}" ]]; do
      if systemctl is-active --quiet baristaos.service; then
        return 0
      fi
      if systemctl is-failed --quiet baristaos.service; then
        return 1
      fi
      sleep 1
      i=$((i + 1))
    done
    return 1
  fi
  local url="${BARISTAOS_HEALTH_URL:-http://$(web_host):$(web_port)/api/status}"
  while [[ "${i}" -lt "${timeout}" ]]; do
    if systemctl is-active --quiet baristaos.service \
      && curl -fsS --max-time 2 "${url}" >/dev/null; then
      return 0
    fi
    if systemctl is-failed --quiet baristaos.service; then
      return 1
    fi
    sleep 1
    i=$((i + 1))
  done
  return 1
}

restore_moved_state() {
  if [[ -z "${MOVED_FROM:-}" || -z "${MOVED_TO:-}" ]]; then
    return 0
  fi
  if [[ -d "${MOVED_TO}" && ! -e "${MOVED_FROM}" ]]; then
    mv "${MOVED_TO}" "${MOVED_FROM}" || log "Could not move ${MOVED_TO} back to ${MOVED_FROM}."
    if [[ "${MOVED_FROM}" == /root/* ]]; then
      chown -R root:root "${MOVED_FROM}" || true
    fi
    log "Restored saved state to ${MOVED_FROM}."
  fi
  MOVED_FROM=""
  MOVED_TO=""
}

warn_lookalike_units() {
  [[ -d /run/systemd/system ]] || return 0
  local unit name blob match legacy found=()
  legacy="${LEGACY_UNIT%.service}"
  while read -r unit _; do
    [[ -n "${unit}" ]] || continue
    name="${unit%.service}"
    [[ "${name}" == "baristaos" || "${name}" == "${legacy}" ]] && continue
    match=0
    if [[ "${name}" == *barista* || "${name}" == *espresso* ]]; then
      match=1
    fi
    blob="$(systemctl cat "${unit}" 2>/dev/null || true)"
    if printf '%s\n' "${blob}" | grep -Eiq 'ExecStart=.*(baristaos|smart-espresso|/opt/baristaos)'; then
      match=1
    fi
    if [[ "${match}" -eq 1 ]]; then
      found+=("${unit}")
    fi
  done < <(systemctl list-unit-files --state=enabled --type=service --no-legend --no-pager || true)
  if [[ "${#found[@]}" -gt 0 ]]; then
    log "Warning: other enabled units look like BaristaOS: ${found[*]}. They were not stopped or disabled."
  fi
}

enable_service() {
  if [[ -n "${BARISTAOS_SKIP_START:-}" ]]; then
    log "BARISTAOS_SKIP_START is set. The unit was not started and ${LEGACY_UNIT} was not disabled."
    return
  fi
  if [[ ! -d /run/systemd/system ]]; then
    log "systemd is not running, so the service was not started."
    log "On the Pi, start it with: sudo systemctl enable --now baristaos"
    log "${LEGACY_UNIT} was not disabled."
    return
  fi
  local legacy_active="${LEGACY_WAS_ACTIVE:-0}"
  if [[ "${legacy_active}" -eq 0 ]] && systemctl is-active --quiet "${LEGACY_UNIT}"; then
    legacy_active=1
    LEGACY_WAS_ACTIVE=1
    log "Stopping ${LEGACY_UNIT} so baristaos can take the port. It stays enabled until the health check passes."
    systemctl stop "${LEGACY_UNIT}" || die "Could not stop ${LEGACY_UNIT}. It was not disabled."
  fi
  systemctl daemon-reload
  # Enabled at boot only once it passes the health check, so an
  # interrupted install does not leave two units enabled for the next boot.
  BARISTAOS_STARTED=1
  if systemctl is-active --quiet baristaos.service; then
    systemctl restart baristaos.service
  else
    systemctl start baristaos.service || true
  fi
  if health_check; then
    systemctl enable baristaos.service
    if [[ "${BARISTAOS_FAIL_AFTER:-}" == "health" ]]; then
      die "BARISTAOS_FAIL_AFTER=health. Stopping after the health check so the handoff is rolled back."
    fi
    if systemctl cat "${LEGACY_UNIT}" >/dev/null 2>&1; then
      log "baristaos passed the health check. Disabling ${LEGACY_UNIT}."
      systemctl disable --now "${LEGACY_UNIT}"
    fi
    log "baristaos is enabled and running as $(sed -n 's/^User=//p' "${UNIT_PATH}" | head -n 1)."
    return
  fi
  log "Health check failed. ${LEGACY_UNIT} was not disabled."
  # A baristaos that is still running keeps its state and the sensors.
  # Moving that state or starting the legacy unit beside it is worse than
  # stopping here.
  systemctl stop baristaos.service || die "Health check failed and baristaos could not be stopped. Saved state was not moved back and ${LEGACY_UNIT} was not started."
  systemctl disable baristaos.service || true
  restore_moved_state
  if [[ "${legacy_active}" -eq 1 ]]; then
    systemctl start "${LEGACY_UNIT}" || die "Health check failed and ${LEGACY_UNIT} did not start again."
  fi
  die "baristaos did not stay active and answer the health check. ${LEGACY_UNIT} was not disabled."
}

main() {
  trap on_exit EXIT
  local user home spec groups_line
  user="$(resolve_user)"
  home="$(require_user "${user}")"
  log "Service account is ${user} (home ${home}). Root is used only for the install steps."
  install_packages
  install_uv
  sync_source "${user}"
  spec="$(choose_spec)"
  install_pi_build_tools "${spec}"
  install_python "${spec}" "${user}"
  if [[ -e "${home}/.baristaos.partial" ]]; then
    die "${home}/.baristaos.partial is left from a move that did not finish. Check it, remove it, and re-run. No service was stopped."
  fi
  warn_lookalike_units
  stop_legacy_writer
  stop_baristaos_for_move
  migrate_legacy_state "${user}" "${home}"
  write_flow_json "${user}" "${home}"
  write_env_file
  groups_line="$(supplementary_groups "${user}")"
  write_unit "${user}" "${groups_line}"
  if [[ "${BARISTAOS_FAIL_AFTER:-}" == "unit" ]]; then
    die "BARISTAOS_FAIL_AFTER=unit. Stopping here so the previous baristaos unit can be restored."
  fi
  enable_service
  log "Done. Saved state stays in ${home}/.baristaos."
}

main "$@"
