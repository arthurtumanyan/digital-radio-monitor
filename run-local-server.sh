#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")"

if [ ! -x ".venv/bin/python" ]; then
  python3 -m venv .venv
fi

.venv/bin/python -m pip install -r requirements.txt
if [ -f requirements-ohanasr.txt ]; then
  .venv/bin/python -m pip install -r requirements-ohanasr.txt
fi

mkdir -p runtime voices

export IP_ADDRESS="${IP_ADDRESS:-127.0.0.1}"
export PORT="${PORT:-8080}"
export ROOT_DIR="${ROOT_DIR:-$PWD/runtime}"
export STT_MODE="${STT_MODE:-budget}"
export STT_LANGUAGE="${STT_LANGUAGE:-hy}"
export STT_ENGINE="${STT_ENGINE:-auto}"
if [ -d models/ohanasr-v0.1 ]; then
  export OHANASR_DIR="${OHANASR_DIR:-$PWD/models/ohanasr-v0.1}"
fi

exec .venv/bin/python -u server/server.py
