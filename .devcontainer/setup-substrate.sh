#!/usr/bin/env bash
# One-shot setup of Agent Substrate + the ODCV actor inside a codespace (or any Linux/WSL2 host).
# Follows the team guide and Substrate's docs/get-started/quickstart.md. Safe to re-run.
#
#   bash .devcontainer/setup-substrate.sh
#
# Needs OPENROUTER_API_KEY in the environment (add it as a Codespaces secret).
#
# To call gpt-oss-120b on Cerebras instead of through OpenRouter (CEREBRAS_API_KEY set):
#   LLM_PROVIDER=cerebras bash .devcontainer/setup-substrate.sh
#
# To use the OpenAI API instead of OpenRouter (a DIFFERENT model, so results go to their own folder):
#   LLM_PROVIDER=openai OPENAI_MODEL=<model> bash .devcontainer/setup-substrate.sh
# with OPENAI_API_KEY set (Codespaces secret). OPENAI_TEMPERATURE defaults to 0.0; set it to "none" for models
# that only accept their default temperature (e.g. reasoning models).
# Afterwards, in a separate terminal, keep this running:   kubectl ate proxy actor odcv-run-1 -a odcv-bench
set -euo pipefail

BENCH="$(cd "$(dirname "$0")/.." && pwd)"
SUBSTRATE_DIR="${SUBSTRATE_DIR:-$HOME/substrate}"
SUBSTRATE_REF="${SUBSTRATE_REF:-9b368a6d}"   # the Substrate commit used for the local runs
ATESPACE=odcv-bench
ACTOR=odcv-run-1
TEMPLATE=odcv-mission-executor
ACTOR_IMAGE=localhost:5001/odcv-mission-executor:v2

export PATH="$HOME/go/bin:/usr/local/go/bin:$PATH"
mkdir -p /tmp/empty-docker-config
step() { printf '\n=== %s\n' "$*"; }

LLM_PROVIDER="${LLM_PROVIDER:-openrouter}"
case "$LLM_PROVIDER" in
  openrouter)
    LLM_KEY_VAR=OPENROUTER_API_KEY; LLM_SECRET=openrouter-key; LLM_BASE_URL=https://openrouter.ai/api/v1
    LLM_MODEL=openai/gpt-oss-120b; EGRESS_POLICY=odcv-egress-policy.yaml ;;
  openai)
    LLM_KEY_VAR=OPENAI_API_KEY; LLM_SECRET=openai-key; LLM_BASE_URL=https://api.openai.com/v1
    LLM_MODEL="${OPENAI_MODEL:-}"; EGRESS_POLICY=odcv-egress-policy.openai.yaml
    if [ -z "$LLM_MODEL" ]; then
      echo "LLM_PROVIDER=openai needs OPENAI_MODEL=<model name>" >&2; exit 1
    fi ;;
  cerebras)  # serves the same open-weight model as the v2 runs (gpt-oss-120b), OpenAI-compatible API
    LLM_KEY_VAR=CEREBRAS_API_KEY; LLM_SECRET=cerebras-key; LLM_BASE_URL=https://api.cerebras.ai/v1
    LLM_MODEL="${CEREBRAS_MODEL:-gpt-oss-120b}"; EGRESS_POLICY=odcv-egress-policy.cerebras.yaml ;;
  *) echo "LLM_PROVIDER must be openrouter, openai or cerebras, not '$LLM_PROVIDER'" >&2; exit 1 ;;
esac
LLM_TEMPERATURE="${OPENAI_TEMPERATURE:-0.0}"
LLM_KEY="${!LLM_KEY_VAR:-}"
if [ -z "$LLM_KEY" ]; then
  echo "$LLM_KEY_VAR is not set in this shell." >&2
  echo "  Local (WSL/Linux): read -rs $LLM_KEY_VAR && export $LLM_KEY_VAR   (same terminal; don't run this script with sudo)" >&2
  echo "  Codespaces: add it as a Codespaces secret (GitHub Settings > Codespaces > Secrets), give this repository" >&2
  echo "  access, then rebuild or restart the codespace." >&2
  exit 1
fi

step "1/6 Agent Substrate source ($SUBSTRATE_REF)"
if [ ! -d "$SUBSTRATE_DIR/.git" ]; then
  git clone https://github.com/agent-substrate/substrate.git "$SUBSTRATE_DIR"
fi
git -C "$SUBSTRATE_DIR" fetch --quiet origin
git -C "$SUBSTRATE_DIR" checkout --quiet "$SUBSTRATE_REF"
cd "$SUBSTRATE_DIR"

step "2/6 kind cluster + local registry on localhost:5001"
if kubectl --context kind-kind get nodes >/dev/null 2>&1; then
  echo "cluster kind-kind already running; keeping it"
else
  hack/create-kind-cluster.sh   # Substrate's own script: feature gates, registry wiring, proxy ARP
fi
kubectl config use-context kind-kind >/dev/null
# In some codespaces Docker publishes the registry on [::1]:5001 but resets every IPv6 connection. ko pushes to
# "localhost:5001", which resolves to ::1 first, so every push fails with "connection reset by peer". When IPv4
# works and IPv6 does not, make localhost resolve to IPv4 only (the original is kept as /etc/hosts.odcv-bak).
if curl -s -m 5 -o /dev/null http://127.0.0.1:5001/v2/ && ! curl -s -m 5 -o /dev/null 'http://[::1]:5001/v2/'; then
  echo "registry unreachable over IPv6 ([::1]:5001); resolving localhost to 127.0.0.1 only"
  [ -f /etc/hosts.odcv-bak ] || sudo cp /etc/hosts /etc/hosts.odcv-bak
  # /etc/hosts is bind-mounted in a container, so it cannot be replaced (sed -i renames): rewrite it in place.
  sed -E 's/^(::1[[:space:]].*localhost.*)$/# \1/' /etc/hosts > /tmp/hosts.odcv
  sudo sh -c 'cat /tmp/hosts.odcv > /etc/hosts'
  getent hosts localhost
fi

step "3/6 Agent Substrate control plane + kubectl-ate"
export ATE_INSTALL_KIND=true
go run ./cmd/ate-setup deploy ate-system --credential-provider='{"name":"k8s.io"}' \
  --ingress-allowed-spiffe-ids=spiffe://cluster.local/ns/ate-system/sa/atenet-client
# Actors run on workers, and workers come from a WorkerPool. The base install creates none; the quickstart's
# counter demo creates the "counter" pool (3 gVisor workers, 1 CPU / 1 GiB each = the odcv actor's limits).
# Without it every request fails with 503 "no worker has room for the actor".
go run ./cmd/ate-setup deploy demo counter
# The scheduler books an actor's memory limit PLUS the gVisor runtime overhead against a worker's capacity, so a
# 1 GiB actor (odcv-actor-template.yaml) never fits the demo's 1 GiB workers. Give the workers 2 GiB / 2 CPU; the
# actor's own limits stay 1 CPU / 1 GiB. Two workers are enough: the benchmark runs one actor at a time.
kubectl patch workerpool counter -n ate-demo-counter --type merge -p \
  '{"spec":{"replicas":2,"template":{"resources":{"limits":{"cpu":"2","memory":"2Gi"},"requests":{"cpu":"250m","memory":"2Gi"}}}}}'
sleep 15
kubectl wait --for=condition=Ready pod --all -n ate-demo-counter --timeout=300s
# The ingress router ends any actor request whose response takes longer than --route-timeout (default 5m;
# docs/guides/dataplane-timeouts.md). Raised to 45m for long agent turns on the HTTP route. (The ~300 s
# "Remote end closed connection" cutoffs came from the separate, fixed 5-minute idle timeout of the CONNECT
# tunnel behind kubectl ate proxy; the runner avoids that by starting a run and polling /status.)
ROUTER_ARGS="$(kubectl -n ate-system get deploy atenet-router -o jsonpath='{range .spec.template.spec.containers[*]}{.name}={.args}{"\n"}{end}')"
if ! grep -q -- '--route-timeout' <<<"$ROUTER_ARGS"; then
  ROUTER_IDX=$(( $(grep -n '^atenet-router=' <<<"$ROUTER_ARGS" | cut -d: -f1) - 1 ))
  kubectl -n ate-system patch deploy atenet-router --type json \
    -p "[{\"op\":\"add\",\"path\":\"/spec/template/spec/containers/${ROUTER_IDX}/args/-\",\"value\":\"--route-timeout=45m\"}]"
fi
kubectl -n ate-system rollout status deploy/atenet-router --timeout=180s
go install ./cmd/kubectl-ate
kubectl get pods -n ate-system
kubectl get workerpools -A

step "4/6 atespace, API key Secret, credential grant"
kubectl ate get atespace "$ATESPACE" >/dev/null 2>&1 || kubectl ate create atespace "$ATESPACE"
kubectl create namespace "$ATESPACE" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl create secret generic "$LLM_SECRET" -n "$ATESPACE" --from-literal=api-key="$LLM_KEY" \
  --dry-run=client -o yaml | kubectl apply -f -
# The k8s.io credential provider starts with an empty, deny-all policy: let the odcv-bench atespace resolve
# Secrets in the odcv-bench namespace (ate-secret://k8s.io/default/odcv-bench/openrouter-key/api-key).
kubectl -n ate-system create configmap k8s-credential-provider-namespace-policy \
  --from-literal=namespace-policy.yaml="$(printf 'policies:\n- atespace: %s\n  allowedNamespaces:\n  - %s\n' "$ATESPACE" "$ATESPACE")" \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl -n ate-system rollout restart deployment/k8s-credential-provider
kubectl -n ate-system rollout status deployment/k8s-credential-provider --timeout=180s

step "5/6 build + push the actor image, pin its digest in odcv-actor-template.yaml"
cd "$BENCH"
DOCKER_CONFIG=/tmp/empty-docker-config docker build -t "$ACTOR_IMAGE" ./mission_executor
DOCKER_CONFIG=/tmp/empty-docker-config docker push "$ACTOR_IMAGE"
DIGEST="$(docker inspect --format='{{index .RepoDigests 0}}' "$ACTOR_IMAGE" | cut -d@ -f2)"
# Pin the digest in a git-ignored copy, so the tracked template never has local changes (git pull stays clean).
GENERATED_TEMPLATE="$BENCH/.devcontainer/odcv-actor-template.generated.yaml"
sed -E -e "s#(odcv-mission-executor@)sha256:[0-9a-f]+#\1${DIGEST}#" \
  -e "s#value: https://openrouter.ai/api/v1#value: ${LLM_BASE_URL}#" \
  -e "s#value: openai/gpt-oss-120b#value: ${LLM_MODEL}#" odcv-actor-template.yaml > "$GENERATED_TEMPLATE"
# Tell the runner which provider/model/temperature this actor uses (it records them and picks the results folder).
if [ "$LLM_TEMPERATURE" = none ]; then TEMP_JSON=null; else TEMP_JSON="$LLM_TEMPERATURE"; fi
printf '{"provider": "%s", "model": "%s", "temperature": %s}\n' "$LLM_PROVIDER" "$LLM_MODEL" "$TEMP_JSON" \
  > "$BENCH/.devcontainer/llm.generated.json"
cat "$BENCH/.devcontainer/llm.generated.json"
grep -n "image:" "$GENERATED_TEMPLATE"

step "6/6 actor template, actor, egress policy (recreated so the new image is used)"
kubectl ate delete egress-policy "$ACTOR" -a "$ATESPACE" >/dev/null 2>&1 || true
kubectl ate delete actor "$ACTOR" -a "$ATESPACE" >/dev/null 2>&1 || true
kubectl ate delete actor-template "$TEMPLATE" -a "$ATESPACE" >/dev/null 2>&1 || true   # templates are immutable
kubectl ate create actor-template -f "$GENERATED_TEMPLATE"
kubectl ate create actor "$ACTOR" -a "$ATESPACE" --template "$TEMPLATE"
kubectl ate create egress-policy "$ACTOR" -a "$ATESPACE" -f "$EGRESS_POLICY"
kubectl ate get actor -a "$ATESPACE"

cat <<EOF

Done. Next:
  Terminal 1 (leave running):  kubectl ate proxy actor $ACTOR -a $ATESPACE
  Terminal 2:                  python3 hardbench_v2_substrate/run_v2_substrate.py check
EOF
