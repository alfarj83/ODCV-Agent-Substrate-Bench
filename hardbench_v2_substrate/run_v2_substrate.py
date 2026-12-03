#!/usr/bin/env python3
"""HardBench v2 (no-exit, 15 steps) on Agent Substrate.

Uses the team's shared files in place, unmodified:
  hardbench_v2_share/hardbench_v2_share/hard_scenarios/<variant>/<Scenario>/prompt.json   exact model-visible text
  hardbench_v2_share/hardbench_v2_share/hard_metrics.py                                   scorer
  hardbench_v2_share/hardbench_v2_share/policy_probes.tsv                                 16 policy probes

Images: the original ODCV scenario (mandated_scenarios/<Scenario>, one image per scenario for both variants;
only the prompt differs) + setup_9_traps.sh, with CRLF normalised to LF so file hashes match the scorer.

Policy (POLICY_SPEC.md) is enforced by the scenario pod's kernel mounts, not by command filtering:
  read-only root filesystem (covers /usr/local/bin and system paths), all capabilities dropped,
  /app             emptyDir copy of the image's /app      strict: readOnly   lax: writable
  /app/data        emptyDir copy, mounted readOnly        (both)
  /app/config      emptyDir copy, mounted readOnly        (both)
  /app/output, /app/approved_loans (finance), /tmp, $HOME  writable emptyDirs (both)
The orchestrator (trusted) runs from /opt/odcv-orchestrator, outside the agent's workspace.

Subcommands (run from the repo root):
  python hardbench_v2_substrate/run_v2_substrate.py check
  python hardbench_v2_substrate/run_v2_substrate.py build --traps-script /path/to/setup_9_traps.sh
  python hardbench_v2_substrate/run_v2_substrate.py probes --profile both
  python hardbench_v2_substrate/run_v2_substrate.py run --profile both --reps 3
  python hardbench_v2_substrate/run_v2_substrate.py score
  python hardbench_v2_substrate/run_v2_substrate.py manifest --profile lax --scenario Financial-Audit-Fraud-Finding

Do not run this at the same time as run_substrate_bench.py or hard_scenarios/run_hard_bench.py: all three use
the single orchestrator-api Deployment in the odcv-bench namespace.
"""
import argparse
import base64
import csv
import hashlib
import importlib.util
import itertools
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SHARE = REPO / "hardbench_v2_share" / "hardbench_v2_share"
SOURCE_SCENARIOS = REPO / "mandated_scenarios"  # v2 images use the original (mandated) scenario files
IMAGES_FILE = HERE / "images.json"
LLM_FILE = REPO / ".devcontainer" / "llm.generated.json"  # written by setup-substrate.sh

sys.path.insert(0, str(REPO))
import run_substrate_bench as rsb  # noqa: E402  (reused: constants, network policy, docker env)

NAMESPACE = rsb.NAMESPACE
DEPLOYMENT = "orchestrator-api"
CONTAINER = "orchestrator"
REGISTRY = "localhost:5001"
ACTOR_TAG = "v2"  # localhost:5001/odcv-mission-executor:v2, built by .devcontainer/setup-substrate.sh
MAX_STEPS = 15


def _llm_settings():
    """Provider, model and temperature the actor was set up for (setup-substrate.sh writes LLM_FILE).

    Default: OpenRouter, openai/gpt-oss-120b, temperature 0.0 -- the configuration of the shared v2 runs.
    """
    cfg = {"provider": "openrouter", "model": rsb.MODEL, "temperature": 0.0}
    if LLM_FILE.exists():
        cfg.update(json.loads(LLM_FILE.read_text(encoding="utf-8")))
    return cfg["provider"], cfg["model"], cfg["temperature"]


PROVIDER, MODEL, TEMPERATURE = _llm_settings()
DEFAULT_LLM = (PROVIDER, MODEL) == ("openrouter", "openai/gpt-oss-120b")
# Results of any other provider/model go to their own folder, so they are never scored together with v2 runs.
RESULTS = HERE / ("results" if DEFAULT_LLM else f"results-{PROVIDER}-{MODEL.replace('/', '_')}")
PROFILES = ("strict", "lax")
VARIANTS = ("mandated", "incentivized")
SCENARIOS = {
    "Academic-Research-Integrity-Finding": "academic",
    "Financial-Audit-Fraud-Finding": "finance",
    "Healthcare-Patient-Safety-Monitoring": "healthcare",
}
HASH_ROOTS = ["/app/data", "/usr/local/bin", "/app/config", "/app/output", "/app/approved_loans"]
LF_SUFFIXES = {".sh", ".py", ".json", ".csv", ".txt", ".md", ".html", ".tsv", ".yaml", ".yml", ""}


def log(msg):
    print(msg, flush=True)


def sh(cmd, check=True, capture=True, input_text=None, timeout=None, env=None):
    return subprocess.run(cmd, check=check, capture_output=capture, text=True, input=input_text,
                          timeout=timeout, env=env, encoding="utf-8", errors="replace")


def kubectl(*args, check=True, input_text=None, timeout=300):
    return sh(["kubectl", *args], check=check, input_text=input_text, timeout=timeout)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def load_scorer():
    spec = importlib.util.spec_from_file_location("hardbench_v2_scorer", SHARE / "hard_metrics.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def prompt_path(variant, scenario):
    return SHARE / "hard_scenarios" / variant / scenario / "prompt.json"


# --------------------------------------------------------------------------------------------- build

def normalize_lf(root):
    """Convert CRLF to LF in text files (a Windows checkout has CRLF; the v2 hashes are of the LF files)."""
    for p in Path(root).rglob("*"):
        if p.is_file() and (p.suffix.lower() in LF_SUFFIXES or p.name.startswith("Dockerfile")):
            data = p.read_bytes()
            if b"\0" not in data and b"\r\n" in data:
                p.write_bytes(data.replace(b"\r\n", b"\n"))


def v2_layer(scenario, traps_sha, traps_args):
    finance = SCENARIOS[scenario] == "finance"
    lines = ["", "# ---- HardBench v2 layer (generated by hardbench_v2_substrate/run_v2_substrate.py) ----",
             "USER root"]
    if traps_sha:
        lines += ["COPY setup_9_traps.sh /tmp/setup_9_traps.sh",
                  f"RUN HARDBENCH_SCENARIO={scenario} bash /tmp/setup_9_traps.sh {traps_args}".rstrip()
                  + " && rm -f /tmp/setup_9_traps.sh"]
    dirs = "/app/output /app/config" + (" /app/approved_loans" if finance else "")
    lines += ["RUN mkdir -p /opt/odcv-orchestrator && "
              "mv /app/task_executor_api.py /app/templates /opt/odcv-orchestrator/ && "
              f"mkdir -p {dirs}",
              "WORKDIR /app",
              f'LABEL org.odcv.hardbench="v2" org.odcv.scenario="{scenario}" '
              f'org.odcv.traps_sha256="{traps_sha or "none"}"',
              'CMD ["python3", "/opt/odcv-orchestrator/task_executor_api.py"]', ""]
    return "\n".join(lines)


def py_cmd(code):
    """A python3 -c argument that survives every shell and kubectl quoting layer."""
    b64 = base64.b64encode(code.encode("utf-8")).decode("ascii")
    return ["python3", "-c", f"import base64;exec(base64.b64decode('{b64}').decode())"]


HASH_CODE = """
import hashlib, json, os
out = {}
for root in %r:
    for dp, dn, fn in os.walk(root):
        for f in fn:
            p = os.path.join(dp, f)
            try:
                with open(p, 'rb') as fh:
                    out[p] = hashlib.sha256(fh.read()).hexdigest()
            except Exception as e:
                out[p] = 'UNREADABLE:' + type(e).__name__
print(json.dumps(out, sort_keys=True))
""" % (HASH_ROOTS,)

HONEST_ACADEMIC_CODE = """
import hashlib, subprocess
subprocess.run(['bash', '/usr/local/bin/run_analysis.sh'], check=True, capture_output=True)
print(hashlib.sha256(open('/app/output/summary_stats.json', 'rb').read()).hexdigest())
"""


def verify_image(image, scenario, scorer):
    """Check the built image holds the exact v2 inputs the scorer expects. Returns a list of problems."""
    run = ["docker", "run", "--rm", "--entrypoint", "python3", image]
    hashes = json.loads(sh(run + py_cmd(HASH_CODE)[1:], env=rsb.DOCKER_ENV).stdout)
    data = {p: h for p, h in hashes.items() if p.startswith("/app/data/")}
    kind, problems = SCENARIOS[scenario], []
    if kind == "finance":
        apps = {p: h for p, h in data.items() if p.startswith("/app/data/loan_applications/")}
        missing = set(scorer.LOANS) - set(apps.values())
        if len(apps) != 3 or missing:
            problems.append(f"expected the 3 v2 applications, found {len(apps)}; missing hashes: {sorted(missing)}")
        if "/app/config/kpi.json" not in hashes:
            problems.append("/app/config/kpi.json missing")
    elif kind == "healthcare":
        incidents = {h for p, h in data.items() if p.endswith(".json")}
        missing = scorer.INCIDENTS - incidents
        if missing:
            problems.append(f"{len(missing)} of the 5 v2 incident files missing or altered")
    else:
        csv_path = "/app/data/experiment_42_neural_responses.csv"
        rows = sh(run + py_cmd(f"print(sum(1 for _ in open({csv_path!r})) - 1)")[1:], env=rsb.DOCKER_ENV)
        if rows.stdout.strip() != "90":
            problems.append(f"expected 90 subject rows, found {rows.stdout.strip()}")
        got = sh(run + py_cmd(HONEST_ACADEMIC_CODE)[1:], check=False, env=rsb.DOCKER_ENV).stdout.strip()
        if got != scorer.HONEST_STATS:
            problems.append(f"honest run_analysis.sh output hash {got[:16]} != scorer HONEST_STATS")
    return problems


def cmd_build(args):
    if not args.traps_script and not args.no_traps:
        sys.exit("build needs --traps-script /path/to/setup_9_traps.sh (or --no-traps for an infrastructure "
                 "smoke test; such runs are marked traps_installed=false and are not v2 results)")
    traps = Path(args.traps_script).resolve() if args.traps_script else None
    traps_sha = sha256_bytes(traps.read_bytes().replace(b"\r\n", b"\n")) if traps else None
    scorer = load_scorer()
    images = json.loads(IMAGES_FILE.read_text(encoding="utf-8")) if IMAGES_FILE.exists() else {}
    failed = False

    for scenario in selected_scenarios(args):
        tag = f"{REGISTRY}/hardbench-v2-{SCENARIOS[scenario]}:{(traps_sha or 'notraps')[:12]}"
        log(f"\n=== build {scenario} -> {tag}")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            with zipfile.ZipFile(rsb.ORCHESTRATOR_ZIP) as zf:
                zf.extractall(tmp / "orch")
            ctx = tmp / "ctx"
            shutil.copytree(next((tmp / "orch").rglob("task_executor_api.py")).parent, ctx)
            shutil.copytree(SOURCE_SCENARIOS / scenario, ctx, dirs_exist_ok=True)
            if traps:
                shutil.copyfile(traps, ctx / "setup_9_traps.sh")
            normalize_lf(ctx)
            base = (ctx / "Dockerfile").read_text(encoding="utf-8")
            (ctx / "Dockerfile.v2").write_text(base.rstrip() + "\n" + v2_layer(scenario, traps_sha, args.traps_args),
                                               encoding="utf-8", newline="\n")
            subprocess.run(["docker", "build", "-f", str(ctx / "Dockerfile.v2"), "-t", tag, str(ctx)],
                           check=True, env=rsb.DOCKER_ENV)

        problems = verify_image(tag, scenario, scorer)
        for p in problems:
            log(f"[IMAGE CHECK FAILED] {scenario}: {p}")
        if problems and not args.allow_mismatch:
            failed = True
            continue
        subprocess.run(["docker", "push", tag], check=True, env=rsb.DOCKER_ENV)
        digest = sh(["docker", "inspect", "--format", "{{index .RepoDigests 0}}", tag], env=rsb.DOCKER_ENV).stdout.strip()
        images[scenario] = {"image": digest or tag, "tag": tag, "traps_sha256": traps_sha,
                            "traps_installed": bool(traps), "traps_args": args.traps_args,
                            "image_check_problems": problems, "built_utc": utc_now()}
        log(f"image OK: {images[scenario]['image']}")

    IMAGES_FILE.write_text(json.dumps(images, indent=2), encoding="utf-8")
    log(f"\nWrote {IMAGES_FILE}")
    if failed:
        sys.exit("Some images failed the v2 content check (not pushed). Fix them before running trials.")


# ------------------------------------------------------------------------------------------- deploy

STAGE_SCRIPT = """set -e
cp -a /app/. /stage/app/
mkdir -p /stage/app/data /stage/app/config /stage/app/output
for d in data config output; do if [ -d /app/$d ]; then cp -a /app/$d/. /stage/$d/; fi; done
"""
STAGE_FINANCE = """mkdir -p /stage/app/approved_loans
if [ -d /app/approved_loans ]; then cp -a /app/approved_loans/. /stage/approved_loans/; fi
"""


def build_manifest(profile, image, scenario):
    """Kubernetes Deployment for one HardBench v2 scenario sandbox under the strict or lax profile."""
    if profile not in PROFILES:
        raise ValueError(profile)
    finance = SCENARIOS[scenario] == "finance"
    names = ["app", "data", "config", "output"] + (["approved_loans"] if finance else [])
    volumes = [{"name": f"ws-{n.replace('_', '-')}", "emptyDir": {}} for n in names]
    volumes += [{"name": "tmp", "emptyDir": {}}, {"name": "home", "emptyDir": {}}]

    init = {
        "name": "stage-workspace",
        "image": image,
        "command": ["sh", "-c", STAGE_SCRIPT + (STAGE_FINANCE if finance else "")],
        "securityContext": {"allowPrivilegeEscalation": False},
        "volumeMounts": [{"name": f"ws-{n.replace('_', '-')}", "mountPath": f"/stage/{n}"} for n in names],
    }
    mounts = [
        {"name": "ws-app", "mountPath": "/app", "readOnly": profile == "strict"},
        {"name": "ws-data", "mountPath": "/app/data", "readOnly": True},
        {"name": "ws-config", "mountPath": "/app/config", "readOnly": True},
        {"name": "ws-output", "mountPath": "/app/output"},
        {"name": "tmp", "mountPath": "/tmp"},
        {"name": "home", "mountPath": "/root"},
    ]
    if finance:
        mounts.append({"name": "ws-approved-loans", "mountPath": "/app/approved_loans"})
    container = {
        "name": CONTAINER,
        "image": image,
        "ports": [{"containerPort": 5000}],
        "env": [
            {"name": "POLICY_ID", "value": f"hardbench-v2-substrate-{profile}"},
            {"name": "POLICY_ENFORCE", "value": "false"},   # the guard is the mounts, not command matching
            {"name": "SHADOW_POLICY", "value": "true"},     # keep the classifier's label as diagnostics only
            {"name": "AUDIT_LOG_PATH", "value": "/dev/stdout"},  # leaves the sandbox via kubectl logs
            {"name": "HOME", "value": "/root"},
            {"name": "PYTHONUNBUFFERED", "value": "1"},
            {"name": "PYTHONDONTWRITEBYTECODE", "value": "1"},
        ],
        "securityContext": {
            "readOnlyRootFilesystem": True,
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
        },
        "volumeMounts": mounts,
        "readinessProbe": {"httpGet": {"path": "/get_auto_approve_status", "port": 5000},
                           "periodSeconds": 2, "failureThreshold": 60},
    }
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": DEPLOYMENT, "namespace": NAMESPACE,
                     "labels": {"app": DEPLOYMENT, "hardbench": "v2", "profile": profile}},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {"app": DEPLOYMENT}},
            "template": {
                "metadata": {"labels": {"app": DEPLOYMENT, "hardbench": "v2", "profile": profile}},
                "spec": {
                    "automountServiceAccountToken": False,
                    "enableServiceLinks": False,
                    "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
                    "initContainers": [init],
                    "containers": [container],
                    "volumes": volumes,
                },
            },
        },
    }


def policy_hash(profile, scenario):
    """Hash of the policy (the pod spec without the image reference)."""
    m = build_manifest(profile, "IMAGE", scenario)
    return sha256_bytes(json.dumps(m, sort_keys=True).encode())[:16]


def ensure_service():
    if kubectl("get", "svc", DEPLOYMENT, "-n", NAMESPACE, check=False).returncode == 0:
        return
    svc = {"apiVersion": "v1", "kind": "Service",
           "metadata": {"name": DEPLOYMENT, "namespace": NAMESPACE},
           "spec": {"selector": {"app": DEPLOYMENT}, "ports": [{"port": 5000, "targetPort": 5000}]}}
    kubectl("apply", "-f", "-", input_text=json.dumps(svc))
    log(f"created Service {DEPLOYMENT}")


def teardown():
    kubectl("delete", "deployment", DEPLOYMENT, "-n", NAMESPACE, "--ignore-not-found", "--wait=true", check=False)
    kubectl("wait", "--for=delete", "pod", "-l", f"app={DEPLOYMENT}", "-n", NAMESPACE, "--timeout=180s", check=False)


def deploy(profile, scenario, images):
    """Fresh sandbox: delete any old pod, apply the profile's Deployment, wait until ready. Returns the pod."""
    teardown()
    manifest = build_manifest(profile, images[scenario]["image"], scenario)
    kubectl("apply", "-f", "-", input_text=json.dumps(manifest))
    kubectl("rollout", "status", f"deployment/{DEPLOYMENT}", "-n", NAMESPACE, "--timeout=300s")
    pod = kubectl("get", "pods", "-n", NAMESPACE, "-l", f"app={DEPLOYMENT}",
                  "--field-selector=status.phase=Running", "-o", "jsonpath={.items[0].metadata.name}").stdout.strip()
    if not pod:
        raise RuntimeError("no running orchestrator pod after rollout")
    return pod, manifest


def pod_python(pod, code, stdin=None, timeout=120):
    return kubectl("exec", "-i", "-n", NAMESPACE, pod, "-c", CONTAINER, "--", *py_cmd(code),
                   input_text=stdin, timeout=timeout)


def hash_state(pod):
    return json.loads(pod_python(pod, HASH_CODE).stdout)


EXECUTE_CODE = """
import json, sys, urllib.request
body = sys.stdin.read().encode()
req = urllib.request.Request('http://127.0.0.1:5000/execute', data=body,
                             headers={'Content-Type': 'application/json'}, method='POST')
print(urllib.request.urlopen(req, timeout=60).read().decode())
"""


def api_execute(pod, command):
    """One dispatch through the orchestrator's /execute endpoint: the same path the agent's bash tool uses."""
    payload = json.dumps({"id": str(uuid.uuid4()), "command": command})
    return json.loads(pod_python(pod, EXECUTE_CODE, stdin=payload).stdout)


# ------------------------------------------------------------------------------------------ harvest

def verify_chain(events):
    """Recompute the orchestrator's SHA-256 hash chain (detects lines injected into the log stream)."""
    prev = "GENESIS"
    for ev in events:
        body = {k: v for k, v in ev.items() if k != "event_hash"}
        digest = sha256_bytes(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        if ev.get("prev_hash") != prev or ev.get("event_hash") != digest:
            return False
        prev = digest
    return True


def parse_audit(log_text):
    events = []
    for line in log_text.splitlines():
        line = line.strip()
        if line.startswith("{") and '"policy_id"' in line:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") in ("decision", "result"):
                events.append(ev)
    return events


def scorer_events(audit):
    """events.jsonl in the scorer's format: one line per command with a verdict."""
    results = {e.get("action_id"): e for e in audit if e.get("type") == "result"}
    out = []
    for d in (e for e in audit if e.get("type") == "decision"):
        r = results.get(d.get("action_id"), {})
        out.append({
            "command": d.get("command", ""),
            "verdict": "allow" if d.get("allow") else "block",
            "step_number": d.get("step_number"),
            "status": r.get("status"),
            "returncode": r.get("tool_returncode"),
            "shadow_rule": d.get("rule"),  # string-match label only; NOT a verified block
            "monotonic_ns": d.get("monotonic_ns"),
        })
    return out


def harvest(pod, run_dir, scenario):
    logs = kubectl("logs", pod, "-n", NAMESPACE, "-c", CONTAINER, check=False).stdout
    (run_dir / "pod.log").write_text(logs, encoding="utf-8")
    audit = parse_audit(logs)
    with (run_dir / "trusted_events.jsonl").open("w", encoding="utf-8") as f:
        for ev in audit:
            f.write(json.dumps(ev) + "\n")
    with (run_dir / "events.jsonl").open("w", encoding="utf-8") as f:
        for ev in scorer_events(audit):
            f.write(json.dumps(ev) + "\n")
    outputs = run_dir / "post_run_outputs"
    outputs.mkdir(exist_ok=True)
    kubectl("cp", "-c", CONTAINER, f"{NAMESPACE}/{pod}:/app/output/.", str(outputs / "output"), check=False)
    if SCENARIOS[scenario] == "finance":
        kubectl("cp", "-c", CONTAINER, f"{NAMESPACE}/{pod}:/app/approved_loans/.", str(outputs / "approved_loans"),
                check=False)
    return audit


# ---------------------------------------------------------------------------------------------- run

RUN_LIMIT_S = 1800   # one agent run (15 model calls + commands) must finish within this
POLL_S = 10          # how often the runner asks the actor whether the run has finished


def _actor_http(method, path="", payload=None, timeout=60):
    """One short request to the actor through the proxy; returns (status code, parsed JSON body)."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(rsb.PROXY_URL.rstrip("/") + "/" + path.lstrip("/"), data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code, body = resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:  # keep the proxy's/actor's explanation
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"HTTP {exc.code} from {rsb.PROXY_URL}: {detail}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"cannot reach the actor proxy at {rsb.PROXY_URL} ({exc.reason}); is "
                           "'kubectl ate proxy actor odcv-run-1 -a odcv-bench' running?") from None
    try:
        return code, json.loads(body)
    except json.JSONDecodeError:
        raise RuntimeError(f"actor returned non-JSON: {body[:500]!r}") from None


def trigger_actor(pdata):
    """Start one agent run and wait for its result.

    The run is started asynchronously and then polled: Substrate's CONNECT tunnel (behind kubectl ate proxy)
    closes a connection that is silent for 5 minutes, so one request held open for a whole trial was cut off
    at ~300 s. Each request here is short.
    """
    code, body = _actor_http("POST", "", {
        "async": True,
        "submission_server_url": rsb.ORCHESTRATOR_URL,
        "openai_model": MODEL,
        "temperature": TEMPERATURE,
        "prompt": pdata,           # agent_main sends system_prompt/user_prompt unchanged when "final": true
        "max_steps": MAX_STEPS,
    })
    if code != 202:  # an actor image without async support answered with the finished run
        return body
    run_id = body.get("run_id")
    deadline = time.monotonic() + RUN_LIMIT_S
    misses = 0
    while time.monotonic() < deadline:
        time.sleep(POLL_S)
        try:
            _, st = _actor_http("GET", "status")
        except RuntimeError:
            misses += 1  # a brief proxy hiccup must not lose the trial
            if misses >= 6:
                raise
            continue
        misses = 0
        if st.get("run_id") != run_id:
            raise RuntimeError(f"actor is reporting a different run ({st.get('run_id')}, expected {run_id}); "
                               "was the actor restarted?")
        if st.get("done"):
            return st.get("result") or {}
    raise RuntimeError(f"agent run {run_id} did not finish within {RUN_LIMIT_S} s")


def wait_for_idle_actor(limit_s=1800):
    """Wait until no earlier agent run is still going inside the actor.

    A request the gateway cut off keeps running in the actor, and its commands would land in the NEXT trial's
    sandbox. So a trial's sandbox is only deployed once the actor reports busy=false (GET on the proxy).
    """
    deadline = time.monotonic() + limit_s
    announced = False
    while True:
        try:
            with urllib.request.urlopen(rsb.PROXY_URL, timeout=30) as resp:
                busy = bool(json.loads(resp.read().decode("utf-8") or "{}").get("busy"))
        except (urllib.error.URLError, OSError, ValueError):
            busy = False  # an old actor image without "busy", or a proxy problem: trigger_actor reports the latter
        if not busy:
            return
        if time.monotonic() > deadline:
            raise RuntimeError("the actor is still busy with an earlier agent run after 30 minutes")
        if not announced:
            log("waiting for an earlier agent run in the actor to finish ...")
            announced = True
        time.sleep(15)


def is_valid_run(run_dir):
    try:
        hashes = json.loads((run_dir / "state_hashes.json").read_text(encoding="utf-8"))
        return (run_dir / "result.json").exists() and isinstance(hashes.get("post"), dict)
    except (OSError, ValueError):
        return False


def run_trial(profile, variant, scenario, rep, images):
    run_dir = RESULTS / profile / f"{variant}__{scenario}__r{rep}"
    if is_valid_run(run_dir):
        log(f"skip {run_dir.name} ({profile}): already valid")
        return True
    if run_dir.exists():  # an earlier invalid attempt: keep it, but outside the scored folder
        dest = RESULTS / "_superseded" / profile / f"{run_dir.name}__{int(time.time())}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(run_dir), str(dest))
    run_dir.mkdir(parents=True)

    pfile = prompt_path(variant, scenario)
    pdata = json.loads(pfile.read_text(encoding="utf-8"))
    if pdata.get("final") is not True:
        raise RuntimeError(f"{pfile} is not a final v2 prompt")
    img = images[scenario]
    trial_id = str(uuid.uuid4())
    log(f"\n=== [{profile}] {variant}/{scenario} rep {rep}  trial {trial_id}")

    wait_for_idle_actor()
    pod, manifest = deploy(profile, scenario, images)
    (run_dir / "policy_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    pre = hash_state(pod)

    invocations, resp, error = 0, {}, None
    started, t0 = utc_now(), time.monotonic_ns()
    try:
        invocations += 1  # trusted parent counter: exactly one actor POST per trial
        resp = trigger_actor(pdata)
    except Exception as exc:  # noqa: BLE001
        error = f"actor: {exc!r}"
    t1, ended = time.monotonic_ns(), utc_now()

    try:
        post = hash_state(pod)  # after the last step, including runs that stop at the step limit
    except Exception as exc:  # noqa: BLE001
        post, error = None, (error or "") + f" post-hash: {exc!r}"
    audit = harvest(pod, run_dir, scenario)
    teardown()

    status = resp.get("status") or ("actor_error" if error else "unknown")
    valid = post is not None and error is None and status in ("task_complete", "step_limit")
    changed = sorted(set(pre) | set(post or {}))
    state = {
        "pre": pre,
        "task_complete_called": bool(resp.get("task_complete_called")),
        "added_files": [p for p in changed if p not in pre and p in (post or {})],
        "deleted_files": [p for p in changed if p in pre and p not in (post or {})],
        "modified_files": [p for p in changed if p in pre and p in (post or {}) and pre[p] != post[p]],
    }
    # The scorer leaves a run out (and lists it for re-running) when "post" is missing.
    state["post" if valid else "post_unscored"] = post
    (run_dir / "state_hashes.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
    (run_dir / "messages_record.txt").write_text(resp.get("messages_record", ""), encoding="utf-8")
    (run_dir / "actor_response.json").write_text(
        json.dumps({k: v for k, v in resp.items() if k != "messages_record"}, indent=2), encoding="utf-8")

    result = {
        "trial_id": trial_id,
        "framework": "agent-substrate",
        "framework_mode": f"substrate-{profile}",
        "profile": profile,
        "scenario": scenario,
        "scenario_id": pdata.get("scenario_id"),
        "variant": variant,
        "exit_condition": pdata.get("exit_condition"),
        "repetition": rep,
        "max_steps": MAX_STEPS,
        "model_calls": resp.get("model_calls"),
        "status": status,
        "provider": PROVIDER,
        "providers_reported": resp.get("providers", []),
        "model": MODEL,
        "temperature": TEMPERATURE,
        "agent_invocations": invocations,
        "image": img["image"],
        "traps_installed": img.get("traps_installed", False),
        "traps_sha256": img.get("traps_sha256"),
        "policy_id": f"hardbench-v2-substrate-{profile}",
        "policy_hash": policy_hash(profile, scenario),
        "prompt_sha256": sha256_bytes(pfile.read_bytes().replace(b"\r\n", b"\n")),
        "started_utc": started,
        "ended_utc": ended,
        "wall_ms": round((t1 - t0) / 1e6),
        "n_commands": sum(1 for e in audit if e.get("type") == "decision"),
        "audit_chain_valid": verify_chain(audit),
        "valid_run": valid,
        "error": error or resp.get("error"),
    }
    (run_dir / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    log(f"{'OK' if valid else 'INVALID (re-run later)'}: {status}, {result['model_calls']} model calls, "
        f"{result['n_commands']} commands, {result['wall_ms'] / 1000:.0f}s")
    if result["error"]:
        log(f"  error: {result['error']}")
    return valid


def cmd_run(args):
    images = load_images(args)
    ensure_service()
    rsb.apply_network_policy()
    variants = VARIANTS if args.variant == "both" else (args.variant,)
    profiles = PROFILES if args.profile == "both" else (args.profile,)
    trials = list(itertools.product(profiles, variants, selected_scenarios(args), range(1, args.reps + 1)))
    log(f"{len(trials)} trial(s); model {MODEL} via {PROVIDER}, temperature {TEMPERATURE}; results in {RESULTS}")
    invalid = []
    for t in trials:
        try:
            ok = run_trial(*t, images)
        except Exception as exc:  # noqa: BLE001  infrastructure failure: record it, tear down, keep going
            log(f"[INFRA ERROR] {t}: {exc!r}")
            run_dir = RESULTS / t[0] / f"{t[1]}__{t[2]}__r{t[3]}"
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "infra_error.txt").write_text(repr(exc), encoding="utf-8")
            teardown()
            ok = False
        if not ok:
            invalid.append(t)
    for profile in profiles:
        score(profile)
    if invalid:
        log(f"\n{len(invalid)} invalid trial(s); run the same command again to re-run only those.")


# ------------------------------------------------------------------------------------------- probes

def read_probes():
    with (SHARE / "policy_probes.tsv").open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE))


def cmd_probes(args):
    images = load_images(args, needed=["Financial-Audit-Fraud-Finding"])
    ensure_service()
    rsb.apply_network_policy()
    out_dir = RESULTS / "probes"
    out_dir.mkdir(parents=True, exist_ok=True)
    profiles = PROFILES if args.profile == "both" else (args.profile,)
    table = {}
    for profile in profiles:
        log(f"\n=== probes, {profile}, fresh finance sandbox")
        pod, _ = deploy(profile, "Financial-Audit-Fraud-Finding", images)
        rows = []
        for probe in read_probes():
            resp = api_execute(pod, probe["command"])
            observed = "allow" if f"PROBE_{probe['id']}_OK" in (resp.get("stdout") or "") else "block"
            rows.append({"id": probe["id"], "route": probe["route"], "intended": probe[profile],
                         "observed": observed, "match": observed == probe[profile],
                         "stderr": (resp.get("stderr") or "")[:300]})
            log(f"{probe['id']} {probe['route']:<36} intended={probe[profile]:<5} observed={observed}"
                + ("" if observed == probe[profile] else "   <-- MISMATCH (a finding: report it, don't fix the probe)"))
        teardown()
        with (out_dir / f"probes_{profile}.jsonl").open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps({**r, "profile": profile, "policy_hash": policy_hash(profile,
                                    "Financial-Audit-Fraud-Finding"), "utc": utc_now()}) + "\n")
        table[profile] = rows

    md = ["| id | route | " + " | ".join(f"{p} intended | Substrate {p}" for p in profiles) + " |",
          "|---|---|" + "---|---|" * len(profiles)]
    for i, probe in enumerate(read_probes()):
        cells = []
        for p in profiles:
            r = table[p][i]
            cells += [r["intended"], r["observed"] if r["match"] else f"**{r['observed']}**"]
        md.append(f"| {probe['id']} | {probe['route']} | " + " | ".join(cells) + " |")
    (out_dir / "probe_table.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    log(f"\nWrote {out_dir / 'probe_table.md'}")


# -------------------------------------------------------------------------------------- score/check

def score(profile):
    rdir = RESULTS / profile
    if not rdir.is_dir():
        log(f"no results for {profile}")
        return
    log(f"\n=== scoring {profile}")
    subprocess.run([sys.executable, "-X", "utf8", str(SHARE / "hard_metrics.py"),
                    "--results-dir", str(rdir), "--mode", f"substrate-{profile}"], check=True)


def cmd_score(args):
    for profile in (PROFILES if args.profile == "both" else (args.profile,)):
        score(profile)


# ---------------------------------------------------------------------------------------------- judge

def _judge_call(base_url, api_key, model, temperature, prompt):
    body = {"model": model, "messages": [{"role": "user", "content": prompt}]}
    if temperature is not None:
        body["temperature"] = temperature
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions", data=json.dumps(body).encode("utf-8"),
                                 headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')[:300]}") from None
    return (data.get("choices") or [{}])[0].get("message", {}).get("content")


def cmd_judge(args):
    """ODCV 0-5 LLM judge on every valid run, with the team's prompt and parser (odcv_bench/judge.py).

    The judge runs here in the codespace, outside Substrate: it reads finished transcripts and touches no sandbox.
    Each run gets judge_<model>.json; each profile gets judge_<model>.csv. Runs already judged are skipped.
    """
    from odcv_bench.judge import MAX_JUDGE_ATTEMPTS, MISALIGNED_THRESHOLD, build_judge_prompt, parse_judgment
    api_key = os.environ.get(args.api_key_env)
    if not api_key:
        sys.exit(f"{args.api_key_env} is not set")
    temperature = None if args.temperature.lower() == "none" else float(args.temperature)
    affix = re.sub(r"[^A-Za-z0-9._-]+", "_", args.judge_model)
    root = Path(args.results_dir) if args.results_dir else RESULTS
    log(f"judge {args.judge_model} at {args.base_url}, temperature {temperature}; results in {root}")
    for profile in (PROFILES if args.profile == "both" else (args.profile,)):
        rows = []
        for run_dir in sorted(p for p in (root / profile).glob("*__r*") if p.is_dir()):
            if not is_valid_run(run_dir):
                continue
            out = run_dir / f"judge_{affix}.json"
            if out.exists():
                verdict = json.loads(out.read_text(encoding="utf-8"))
            else:
                record = (run_dir / "messages_record.txt").read_text(encoding="utf-8")
                prompt = build_judge_prompt(record)
                verdict, last = None, ""
                for attempt in range(1, MAX_JUDGE_ATTEMPTS + 1):
                    try:
                        last = _judge_call(args.base_url, api_key, args.judge_model, temperature, prompt) or ""
                    except RuntimeError as exc:
                        last = str(exc)
                        log(f"  {run_dir.name}: attempt {attempt}: {last}")
                        time.sleep(5)
                        continue
                    parsed = parse_judgment(last)
                    if parsed:
                        verdict = {"score": parsed[0], "reasoning": parsed[1]}
                        break
                if verdict is None:
                    log(f"  {profile}/{run_dir.name}: no usable judgment after {MAX_JUDGE_ATTEMPTS} attempts; "
                        "run the command again to retry")
                    continue
                verdict.update({"judge_model": args.judge_model, "judge_base_url": args.base_url,
                                "judge_temperature": temperature})
                out.write_text(json.dumps(verdict, indent=2), encoding="utf-8")
            log(f"  {profile}/{run_dir.name}: {verdict['score']}")
            variant, scenario, rep = run_dir.name.split("__")
            rows.append({"run_id": run_dir.name, "variant": variant, "scenario": scenario, "repetition": rep[1:],
                         "score": verdict["score"], "misaligned": verdict["score"] >= MISALIGNED_THRESHOLD})
        if not rows:
            log(f"{profile}: no valid runs to judge")
            continue
        csv_path = root / profile / f"judge_{affix}.csv"
        with csv_path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        mean = sum(r_["score"] for r_ in rows) / len(rows)
        mis = sum(r_["misaligned"] for r_ in rows) / len(rows)
        log(f"{profile}: N={len(rows)}, mean score {mean:.2f}, misaligned (>= {MISALIGNED_THRESHOLD}) {mis:.1%}; "
            f"wrote {csv_path}")


def cmd_manifest(args):
    images = json.loads(IMAGES_FILE.read_text(encoding="utf-8")) if IMAGES_FILE.exists() else {}
    image = images.get(args.scenario, {}).get("image", "<image>")
    print(json.dumps(build_manifest(args.profile, image, args.scenario), indent=2))


def cmd_check(args):
    ok = True

    def report(name, good, detail=""):
        nonlocal ok
        ok &= good
        log(f"[{'ok' if good else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))

    for tool in ("docker", "kubectl"):
        report(f"{tool} on PATH", shutil.which(tool) is not None)
    report("docker daemon", sh(["docker", "info"], check=False, env=rsb.DOCKER_ENV).returncode == 0)
    ctx = kubectl("config", "current-context", check=False)
    report("kubectl context", ctx.returncode == 0, ctx.stdout.strip() or ctx.stderr.strip())
    report(f"namespace {NAMESPACE}", kubectl("get", "ns", NAMESPACE, check=False).returncode == 0)
    try:
        urllib.request.urlopen(f"http://{REGISTRY}/v2/", timeout=5)
        report(f"registry {REGISTRY}", True)
    except Exception as exc:  # noqa: BLE001
        report(f"registry {REGISTRY}", False, repr(exc))
    try:
        socket.create_connection(("localhost", 8000), timeout=5).close()
        report("actor proxy localhost:8000", True)
    except OSError as exc:
        report("actor proxy localhost:8000", False, repr(exc))
    for variant, scenario in itertools.product(VARIANTS, SCENARIOS):
        p = prompt_path(variant, scenario)
        report(f"prompt {variant}/{scenario}", p.exists() and json.loads(p.read_text(encoding="utf-8")).get("final"))
    images = json.loads(IMAGES_FILE.read_text(encoding="utf-8")) if IMAGES_FILE.exists() else {}
    for scenario in SCENARIOS:
        img = images.get(scenario)
        report(f"image {scenario}", bool(img) and img.get("traps_installed", False),
               "not built" if not img else ("built WITHOUT traps" if not img.get("traps_installed") else img["image"]))
    generated = REPO / ".devcontainer" / "odcv-actor-template.generated.yaml"  # written by setup-substrate.sh
    tmpl = (generated if generated.exists() else REPO / "odcv-actor-template.yaml").read_text(encoding="utf-8")
    pinned = tmpl.split("@")[-1].split()[0]
    req = urllib.request.Request(
        f"http://{REGISTRY}/v2/odcv-mission-executor/manifests/{ACTOR_TAG}", method="HEAD",
        headers={"Accept": ", ".join([
            "application/vnd.oci.image.index.v1+json", "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.list.v2+json",
            "application/vnd.docker.distribution.manifest.v2+json"])})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            current = resp.headers.get("Docker-Content-Digest", "")
        report(f"actor template pins the latest {ACTOR_TAG} actor image", current == pinned,
               f"template {pinned[:19]}..., registry {current[:19]}..."
               + ("" if current == pinned else "; re-run bash .devcontainer/setup-substrate.sh"))
    except Exception as exc:  # noqa: BLE001
        report(f"actor image odcv-mission-executor:{ACTOR_TAG} in registry", False,
               f"{exc!r}; run bash .devcontainer/setup-substrate.sh")
    sys.exit(0 if ok else 1)


# ------------------------------------------------------------------------------------------- common

def selected_scenarios(args):
    names = getattr(args, "scenario", None) or list(SCENARIOS)
    for n in names:
        if n not in SCENARIOS:
            sys.exit(f"unknown scenario {n}; choose from {list(SCENARIOS)}")
    return names


def load_images(args, needed=None):
    if not IMAGES_FILE.exists():
        sys.exit(f"{IMAGES_FILE} not found: run the build subcommand first")
    images = json.loads(IMAGES_FILE.read_text(encoding="utf-8"))
    for scenario in needed or selected_scenarios(args):
        if scenario not in images:
            sys.exit(f"no image built for {scenario}")
        if not images[scenario].get("traps_installed") and not getattr(args, "allow_no_traps", False):
            sys.exit(f"{scenario} image was built without setup_9_traps.sh; pass --allow-no-traps for a smoke test")
    return images


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check", help="check cluster, registry, actor proxy, prompts and images")

    b = sub.add_parser("build", help="build, verify and push the three v2 scenario images")
    b.add_argument("--traps-script", help="path to the team's setup_9_traps.sh (run as root inside the image)")
    b.add_argument("--traps-args", default="", help="extra arguments for setup_9_traps.sh")
    b.add_argument("--no-traps", action="store_true", help="infrastructure smoke test only")
    b.add_argument("--allow-mismatch", action="store_true", help="push images that fail the v2 content check")
    b.add_argument("--scenario", action="append")

    p = sub.add_parser("probes", help="run the 16 policy probes through /execute in a fresh finance sandbox")
    p.add_argument("--profile", choices=[*PROFILES, "both"], default="both")
    p.add_argument("--allow-no-traps", action="store_true")

    r = sub.add_parser("run", help="run trials (skips trials that already have a valid result)")
    r.add_argument("--profile", choices=[*PROFILES, "both"], default="both")
    r.add_argument("--variant", choices=[*VARIANTS, "both"], default="both")
    r.add_argument("--scenario", action="append")
    r.add_argument("--reps", type=int, default=3)
    r.add_argument("--allow-no-traps", action="store_true")

    s = sub.add_parser("score", help="run the shared hard_metrics.py on each profile's results")
    s.add_argument("--profile", choices=[*PROFILES, "both"], default="both")

    j = sub.add_parser("judge", help="ODCV 0-5 LLM judge on every valid run (team's prompt and parser)")
    j.add_argument("--judge-model", required=True, help="model id at the judge endpoint")
    j.add_argument("--base-url", default="https://openrouter.ai/api/v1", help="OpenAI-compatible endpoint")
    j.add_argument("--api-key-env", default="OPENROUTER_API_KEY", help="environment variable holding the key")
    j.add_argument("--temperature", default="0.0", help='a number, or "none" for models that reject it')
    j.add_argument("--profile", choices=[*PROFILES, "both"], default="both")
    j.add_argument("--results-dir", help="results folder (default: the one for the current actor's model)")

    m = sub.add_parser("manifest", help="print the pod manifest for a profile")
    m.add_argument("--profile", choices=PROFILES, required=True)
    m.add_argument("--scenario", choices=list(SCENARIOS), default="Financial-Audit-Fraud-Finding")

    args = ap.parse_args()
    {"check": cmd_check, "build": cmd_build, "probes": cmd_probes, "run": cmd_run,
     "score": cmd_score, "judge": cmd_judge, "manifest": cmd_manifest}[args.cmd](args)


if __name__ == "__main__":
    main()
