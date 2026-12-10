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
# delete or replace ~/.baristaos/flow.json or any other file already in
# ~/.baristaos. A missing flow.json is created with pulses_per_liter 5880.
#
# On armv7l (and armv6l) the script exports CBOR2_BUILD_C_EXTENSION=0
# before installing dependencies. The cbor2<6 pin stays.
set -euo pipefail

PREFIX="${BARISTAOS_PREFIX:-/opt/baristaos}"
REPO="${BARISTAOS_REPO:-https://github.com/idoshr/baristaos.git}"
REF="${BARISTAOS_REF:-main}"
UNIT_PATH="/etc/systemd/system/baristaos.service"
ENV_PATH="/etc/baristaos.env"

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
  exec sudo --preserve-env=BARISTAOS_USER,BARISTAOS_SOURCE,BARISTAOS_REF,BARISTAOS_REPO,BARISTAOS_EXTRAS,BARISTAOS_ARCH,BARISTAOS_PREFIX,BARISTAOS_SKIP_START \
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
  die "No service account. Run sudo ./install.sh as the Pi user, or set BARISTAOS_USER. The unit is not pinned to a username."
}

require_user() {
  local user="$1"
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
  apt-get update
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

sync_source() {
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
    log "Updating the git checkout at ${PREFIX} (${REF})."
    git -C "${PREFIX}" fetch origin "${REF}"
    git -C "${PREFIX}" checkout "${REF}"
    git -C "${PREFIX}" pull --ff-only origin "${REF}"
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
  apt-get update
  apt-get install -y build-essential libgpiod-dev
}

install_python() {
  local spec="$1"
  export UV_PYTHON_INSTALL_DIR="${PREFIX}/.python"
  export UV_LINK_MODE=copy
  log "Installing CPython 3.13 into ${UV_PYTHON_INSTALL_DIR}."
  uv python install 3.13
  uv venv "${PREFIX}/.venv" --python 3.13 --allow-existing
  case "${arch}" in
    armv7l | armv6l)
      export CBOR2_BUILD_C_EXTENSION=0
      log "32-bit ARM (${arch}): CBOR2_BUILD_C_EXTENSION=0 before dependencies. The cbor2<6 pin stays."
      ;;
  esac
  log "CBOR2_BUILD_C_EXTENSION=${CBOR2_BUILD_C_EXTENSION-<unset>}"
  if ! git -C "${PREFIX}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    export SETUPTOOLS_SCM_PRETEND_VERSION="${SETUPTOOLS_SCM_PRETEND_VERSION:-0.0.0}"
    log "This checkout has no usable git history. Using version ${SETUPTOOLS_SCM_PRETEND_VERSION}."
  fi
  log "Installing ${spec} into ${PREFIX}/.venv."
  (
    cd "${PREFIX}"
    uv pip install --python "${PREFIX}/.venv/bin/python" -e "${spec}"
  )
  chmod -R a+rX "${PREFIX}"
}

write_flow_json() {
  local user="$1"
  local home="$2"
  local state="${home}/.baristaos"
  local flow="${state}/flow.json"
  local group
  group="$(id -gn "${user}")"
  if [[ -e "${state}" && ! -d "${state}" ]]; then
    die "${state} exists and is not a directory. Refusing to replace it."
  fi
  if [[ ! -d "${state}" ]]; then
    install -d -o "${user}" -g "${group}" -m 0755 "${state}"
    log "Created ${state}."
  fi
  if [[ -e "${flow}" ]]; then
    log "Keeping existing ${flow}."
    return
  fi
  if [[ -L "${flow}" ]]; then
    die "${flow} is a symlink. Refusing to write through it."
  fi
  printf '%s\n' '{"pulses_per_liter":5880.0}' >"${flow}"
  chown "${user}:${group}" "${flow}"
  chmod 0644 "${flow}"
  log "Wrote ${flow} with pulses_per_liter 5880."
}

write_env_file() {
  if [[ -e "${ENV_PATH}" ]]; then
    log "Keeping existing ${ENV_PATH}."
    return
  fi
  cat >"${ENV_PATH}" <<'EOF'
# Optional environment for the baristaos service.
# systemd reads this file as root before dropping to User=.
# HA_ENABLE=True
# HA_URL=http://127.0.0.1:8123
# HA_TOKEN=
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
  tmp="$(mktemp)"
  {
    cat <<EOF
[Unit]
Description=BaristaOS monitor
After=network-online.target time-sync.target
Wants=network-online.target time-sync.target

[Service]
Type=notify
NotifyAccess=main
WatchdogSec=30
User=${user}
EOF
    if [[ -n "${groups_line}" ]]; then
      printf '%s\n' "${groups_line}"
    fi
    cat <<EOF
WorkingDirectory=${PREFIX}
EnvironmentFile=-/etc/baristaos.env
ExecStart=${PREFIX}/.venv/bin/python ${PREFIX}/main.py
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
  } >"${tmp}"
  install -m 0644 "${tmp}" "${UNIT_PATH}"
  rm -f "${tmp}"
  log "Wrote ${UNIT_PATH} with User=${user}."
}

enable_service() {
  if [[ -n "${BARISTAOS_SKIP_START:-}" ]]; then
    log "BARISTAOS_SKIP_START is set. The unit is installed and was not started."
    return
  fi
  if [[ ! -d /run/systemd/system ]]; then
    log "systemd is not running, so the service was not started."
    log "On the Pi, start it with: sudo systemctl enable --now baristaos"
    return
  fi
  if systemctl cat smart-espresso.service >/dev/null 2>&1; then
    log "Stopping smart-espresso. It shares the port and the sensors with baristaos. Its files were not deleted."
    systemctl disable --now smart-espresso.service
  fi
  systemctl daemon-reload
  systemctl enable baristaos.service
  if systemctl is-active --quiet baristaos.service; then
    systemctl restart baristaos.service
  else
    systemctl start baristaos.service
  fi
  log "baristaos is enabled and running as $(sed -n 's/^User=//p' "${UNIT_PATH}" | head -n 1)."
}

main() {
  local user home spec groups_line
  user="$(resolve_user)"
  home="$(require_user "${user}")"
  log "Service account is ${user} (home ${home}). Root is used only for the install steps."
  install_packages
  install_uv
  sync_source
  if [[ -d "${PREFIX}/.git" ]]; then
    if ! git config --global --get-all safe.directory 2>/dev/null | grep -qx "${PREFIX}"; then
      git config --global --add safe.directory "${PREFIX}"
    fi
  fi
  spec="$(choose_spec)"
  install_pi_build_tools "${spec}"
  install_python "${spec}"
  write_flow_json "${user}" "${home}"
  write_env_file
  groups_line="$(supplementary_groups "${user}")"
  write_unit "${user}" "${groups_line}"
  enable_service
  log "Done. Saved state stays in ${home}/.baristaos."
}

main "$@"
