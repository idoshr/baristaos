#!/usr/bin/env bash
# Real arm/v7 userspace. Builds cbor2 from source with the C extension
# forced off, in a clean venv, with the Pi extras installed.
set -euo pipefail

if [[ "$(uname -m)" != "armv7l" ]]; then
  printf 'ci_cbor_armv7: expected armv7l, got %s\n' "$(uname -m)" >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl build-essential git zlib1g-dev libjpeg62-turbo-dev

curl -fsSL https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
export UV_PYTHON_INSTALL_DIR=/opt/py
export UV_LINK_MODE=copy
uv python install 3.13
uv venv /tmp/v --python 3.13

# /src is mounted read-only. setuptools_scm writes baristaos/_version.py
# into the tree, so the editable install runs from a writable copy.
# Do not set SETUPTOOLS_SCM_PRETEND_VERSION here: cbor2's own build would
# inherit it and report version 0.0.0 instead of 5.9.0.
rm -rf /tmp/src
mkdir -p /tmp/src
cp -a /src/. /tmp/src/
cd /tmp/src
git config --global --add safe.directory /tmp/src
export CBOR2_BUILD_C_EXTENSION=0
uv pip install --python /tmp/v/bin/python --no-binary cbor2 -e ".[pi,dht]"

/tmp/v/bin/python - <<'PY'
import importlib.util
import cbor2

spec = importlib.util.find_spec("_cbor2")
if spec is not None:
    raise SystemExit("cbor2 C extension was built: %s" % spec.origin)
print("CBOR2_IMPORT_OK", getattr(cbor2, "__version__", "unknown"))
print("CBOR2_NO_C_EXTENSION")
PY

printf 'ci_cbor_armv7: cbor2 installed from the Pi extras without the C extension\n'
