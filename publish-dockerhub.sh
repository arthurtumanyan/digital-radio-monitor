#!/bin/bash
set -euo pipefail

# Everything is read from the environment, so no account or registry lands in the repository:
#   REGISTRY_HOST=docker.io DOCKERHUB_USERNAME=... DOCKERHUB_PASSWORD=... ./publish-dockerhub.sh
REGISTRY_HOST="${REGISTRY_HOST:-docker.io}"
DOCKERHUB_USERNAME="${DOCKERHUB_USERNAME:-}"
DOCKERHUB_PASSWORD="${DOCKERHUB_PASSWORD:-}"
IMAGE_NAME="${IMAGE_NAME:-digital-radio-monitor}"
IMAGE_TAG="${IMAGE_TAG:-latest}"

# Common targets:
#   linux/amd64           normal x86_64 PC
#   linux/arm64           Raspberry Pi 4/5 with 64-bit OS
#   linux/arm/v7          Raspberry Pi with 32-bit OS, only enable if the image builds successfully
PLATFORMS="linux/amd64,linux/arm64"

BUILDER_NAME="digital-radio-monitor-builder"
DOCKERFILE="Dockerfile"
CONTEXT_DIR="."

# Set to 1 if you want to skip docker login and use an existing Docker auth session.
SKIP_LOGIN=0

if [ -z "$DOCKERHUB_USERNAME" ]; then
  echo "ERROR: export DOCKERHUB_USERNAME (and REGISTRY_HOST if not docker.io)." >&2
  exit 1
fi

if [ "$SKIP_LOGIN" != "1" ] && [ -z "$DOCKERHUB_PASSWORD" ]; then
  echo "ERROR: export DOCKERHUB_PASSWORD, or set SKIP_LOGIN=1 if already logged in." >&2
  exit 1
fi

cd "$(dirname "$0")"

REGISTRY_HOST="${REGISTRY_HOST%/}"
IMAGE_REF="${REGISTRY_HOST}/${DOCKERHUB_USERNAME}/${IMAGE_NAME}:${IMAGE_TAG}"

if [ "$SKIP_LOGIN" != "1" ]; then
  echo "$DOCKERHUB_PASSWORD" | docker login "$REGISTRY_HOST" --username "$DOCKERHUB_USERNAME" --password-stdin
fi

if ! docker buildx inspect "$BUILDER_NAME" >/dev/null 2>&1; then
  docker buildx create --name "$BUILDER_NAME" --use
else
  docker buildx use "$BUILDER_NAME"
fi

docker buildx inspect --bootstrap

docker buildx build \
  --platform "$PLATFORMS" \
  --file "$DOCKERFILE" \
  --tag "$IMAGE_REF" \
  --push \
  "$CONTEXT_DIR"

docker buildx imagetools inspect "$IMAGE_REF"

echo "Published: $IMAGE_REF"
