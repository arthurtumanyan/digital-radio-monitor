#!/bin/bash
# Download the dedicated speech-to-text model for a language into ./models.
#
# Usage: HF_TOKEN=<token> scripts/fetch-stt-model.sh [language]   (default: hy)
#
# Languages without a dedicated model use Whisper, which downloads its own
# weights on first use.
set -euo pipefail

cd "$(dirname "$0")/.."

LANGUAGE="${1:-hy}"
PYTHON="${PYTHON:-python3}"

case "$LANGUAGE" in
  hy)
    REPO="Metric-AI/OhanASR-v0.1"
    DEST="models/ohanasr-v0.1"
    REQUIREMENTS="requirements-ohanasr.txt"
    ;;
  *)
    echo "No dedicated model for '$LANGUAGE'; set stt_engine to whisper (or auto) instead."
    exit 0
    ;;
esac

if [ -z "${HF_TOKEN:-}" ]; then
  echo "ERROR: $REPO is gated. Accept its conditions at https://huggingface.co/$REPO," >&2
  echo "       then run again with HF_TOKEN set to a Hugging Face read token." >&2
  exit 1
fi

if ! "$PYTHON" -c "import huggingface_hub" 2>/dev/null; then
  echo "ERROR: huggingface_hub is missing; install it with: $PYTHON -m pip install huggingface_hub" >&2
  exit 1
fi

echo "Downloading $REPO into $DEST (the weights are about 9 GB)..."
"$PYTHON" - "$REPO" "$DEST" <<'PY'
import sys
from huggingface_hub import snapshot_download
snapshot_download(sys.argv[1], local_dir=sys.argv[2])
PY

# The Docker build installs the model's Python dependencies from this file.
cp "$DEST/requirements.txt" "$REQUIREMENTS"

echo "Done. For a local run: OHANASR_DIR=$PWD/$DEST"
echo "With Docker Compose the folder is mounted from ./models automatically."
