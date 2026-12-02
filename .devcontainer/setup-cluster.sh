#!/usr/bin/env bash
# Creates the kind cluster with a local registry at localhost:5001, the odcv-bench namespace and the
# openrouter-key Secret. Safe to re-run. Agent Substrate itself is installed separately, after this.
#
#   bash .devcontainer/setup-cluster.sh
set -euo pipefail
CLUSTER=odcv
REG_NAME=kind-registry
REG_PORT=5001

# 1. Local registry (the kind project's documented local-registry setup)
if [ "$(docker inspect -f '{{.State.Running}}' "$REG_NAME" 2>/dev/null || true)" != "true" ]; then
  docker run -d --restart=always -p "127.0.0.1:${REG_PORT}:5000" --network bridge --name "$REG_NAME" registry:2
fi

# 2. kind cluster whose containerd can pull localhost:5001/...
if ! kind get clusters | grep -qx "$CLUSTER"; then
  cat <<EOF | kind create cluster --name "$CLUSTER" --config=-
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
containerdConfigPatches:
- |-
  [plugins."io.containerd.grpc.v1.cri".registry]
    config_path = "/etc/containerd/certs.d"
EOF
fi

REGISTRY_DIR="/etc/containerd/certs.d/localhost:${REG_PORT}"
for node in $(kind get nodes --name "$CLUSTER"); do
  docker exec "$node" mkdir -p "$REGISTRY_DIR"
  printf '[host."http://%s:5000"]\n' "$REG_NAME" | docker exec -i "$node" cp /dev/stdin "$REGISTRY_DIR/hosts.toml"
done
if [ "$(docker inspect -f='{{json .NetworkSettings.Networks.kind}}' "$REG_NAME")" = "null" ]; then
  docker network connect kind "$REG_NAME"
fi
kubectl apply -f - <<EOF
apiVersion: v1
kind: ConfigMap
metadata:
  name: local-registry-hosting
  namespace: kube-public
data:
  localRegistryHosting.v1: |
    host: "localhost:${REG_PORT}"
EOF

# 3. Namespace and API key Secret (read by the egress policy: ate-secret://k8s.io/odcv-bench/openrouter-key/api-key)
kubectl create namespace odcv-bench --dry-run=client -o yaml | kubectl apply -f -
if [ -n "${OPENROUTER_API_KEY:-}" ]; then
  kubectl create secret generic openrouter-key -n odcv-bench --from-literal=api-key="$OPENROUTER_API_KEY" \
    --dry-run=client -o yaml | kubectl apply -f -
  echo "openrouter-key Secret created"
else
  echo "WARNING: OPENROUTER_API_KEY is not set. Add it as a Codespaces secret, rebuild the codespace, re-run this."
fi

echo
echo "Cluster ready. Next: install Agent Substrate the way you did locally, then follow hardbench_v2_substrate/README.md."
