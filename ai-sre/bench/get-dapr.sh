#!/usr/bin/env bash
# Download the three Dapr binaries the benchmark runs (daprd, placement, scheduler) into
# ~/.dapr/bin, or $DAPR_BIN_DIR. The same files `dapr init --slim` installs; use that
# instead if you have the Dapr CLI. No Docker, no Kubernetes.
set -euo pipefail
VERSION=${DAPR_VERSION:-1.19.3}
DIR=${DAPR_BIN_DIR:-$HOME/.dapr/bin}
OS=$(uname -s | tr '[:upper:]' '[:lower:]')
case "$(uname -m)" in x86_64) ARCH=amd64 ;; aarch64|arm64) ARCH=arm64 ;; *) echo "unsupported arch" >&2; exit 1 ;; esac
mkdir -p "$DIR"
for bin in daprd placement scheduler; do
  echo "dapr $VERSION: $bin ($OS/$ARCH) -> $DIR"
  curl -fsSL "https://github.com/dapr/dapr/releases/download/v${VERSION}/${bin}_${OS}_${ARCH}.tar.gz" | tar xz -C "$DIR"
done
"$DIR/daprd" --version
