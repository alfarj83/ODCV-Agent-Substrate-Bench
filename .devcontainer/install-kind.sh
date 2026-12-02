#!/usr/bin/env bash
# Installs the kind CLI (runs once, when the codespace is created).
set -euo pipefail
KIND_VERSION=v0.29.0
ARCH=$(dpkg --print-architecture)   # amd64 or arm64
curl -fsSLo /tmp/kind "https://kind.sigs.k8s.io/dl/${KIND_VERSION}/kind-linux-${ARCH}"
sudo install -m 0755 /tmp/kind /usr/local/bin/kind
rm -f /tmp/kind
kind version
