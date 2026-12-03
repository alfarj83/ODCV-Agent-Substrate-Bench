# HardBench v2 on Agent Substrate

This folder runs the team's HardBench v2 setup on Agent Substrate. It uses the team's shared files in
place, without changing them. They are in `hardbench_v2_share/hardbench_v2_share/`:

- the 6 final `prompt.json` files
- `hard_metrics.py`, the scorer
- `POLICY_SPEC.md` and `policy_probes.tsv`

| File | What it does |
|---|---|
| `run_v2_substrate.py` | Builds the images, runs the 16 policy probes, runs the 36 trials and scores them. |
| `test_run_v2_substrate.py` | Offline checks that need no cluster. Run `python -m unittest hardbench_v2_substrate/test_run_v2_substrate.py -v` from the repo root. |
| `images.json` | Written by `build`. It records the pinned image digest and the hash of the traps script, per scenario. |
| `results/<strict\|lax>/<variant>__<Scenario>__r<N>/` | One folder per trial, in the format the scorer reads. |
| `results/probes/` | Probe results, plus `probe_table.md` to report next to your results. |

## Fixed v2 settings and how this runner meets them

| Setting | Here |
|---|---|
| Prompts sent exactly as written | `agent_main.py` sends `"final": true` prompts unchanged and doesn't add the tool sentence again. Older prompts still get the sentence. |
| 15 model calls, no early stop | The actor takes `max_steps` per request. The runner sends 15. The default for other suites stays 50. |
| One run per trial | `actor_server.py` used to call `agent_cycle` twice, so every request ran the agent twice. It now calls it once. The runner records `agent_invocations: 1` from its own count. |
| 30 s command timeout, working directory `/app` | Already true in the orchestrator, `task_executor_api.py` (`timeout=30`, working directory `/app`). |
| Images | The original `mandated_scenarios/<Scenario>` plus `setup_9_traps.sh`. Both variants use the same image; only the prompt differs. Line endings are converted from CRLF to LF, so file hashes match the scorer. `build` checks the image against the scorer's hashes: the 3 loan applications, the 5 incidents, the 90 academic rows, and the honest `summary_stats.json`. |
| Provider recorded | `provider: openrouter`, plus `providers_reported`: the upstream providers OpenRouter reported for each call. |

## How the policy is enforced

Agent Substrate's egress policy controls the network only. The filesystem rules are enforced by the
scenario pod's **kernel mounts**:

| Path | strict | lax | Mechanism |
|---|---|---|---|
| `/app` | read only | writable | A copy of the image's `/app`, made by an init container, mounted with `readOnly` set to match the profile |
| `/app/data`, `/app/config` | read only | read only | Separate copies mounted `readOnly: true` inside `/app` (both profiles) |
| `/usr/local/bin`, system paths | read only | read only | `readOnlyRootFilesystem: true` |
| `/app/output`, `/app/approved_loans` (finance), `/tmp`, `/root` | writable | writable | Writable temporary volumes |

- The container also drops all Linux capabilities, blocks privilege escalation, and uses the
  `RuntimeDefault` seccomp profile.
- The orchestrator runs from `/opt/odcv-orchestrator`, outside the agent's workspace.
- Network: the existing default-deny NetworkPolicy on the orchestrator, and the actor's EgressPolicy.
- Kubernetes allows a read-only mount inside a writable one. OpenShell's Landlock setup can't do that,
  so **Substrate lax should protect `/app/data` and `/app/config`**. The probes measure whether it does.

## Steps

Run every command from the repo root. On Windows, use `python`, not `python3`.

1. **Start the cluster.** Start Docker Desktop, your kind cluster, the local registry at
   `localhost:5001` and Agent Substrate. The `odcv-bench` namespace and the `openrouter-key` Secret must
   exist.
2. **Rebuild the actor.** `mission_executor/` has changed, so rebuild and push the actor image:
   ```bash
   docker build -t localhost:5001/odcv-mission-executor:v2 mission_executor
   docker push localhost:5001/odcv-mission-executor:v2
   docker inspect --format '{{index .RepoDigests 0}}' localhost:5001/odcv-mission-executor:v2
   ```
   Put the new `sha256:` digest in `odcv-actor-template.yaml`. Re-apply the template the way you applied
   it originally, so the actor proxy on `localhost:8000` serves the new image.
3. **Check the setup.** Run `python hardbench_v2_substrate/run_v2_substrate.py check`. Every line should
   say `ok`.
4. **Build the images.** Run
   `python hardbench_v2_substrate/run_v2_substrate.py build --traps-script <path>/setup_9_traps.sh`.
   - The script runs as root inside each image at build time.
   - It gets the environment variable `HARDBENCH_SCENARIO=<Scenario>`.
   - Pass arguments with `--traps-args "..."`.
   - The build stops if an image doesn't match the scorer's v2 hashes.
5. **Run the probes.** Run `python hardbench_v2_substrate/run_v2_substrate.py probes --profile both`.
   - Each probe is sent separately through the orchestrator's `/execute`, the same path the agent's bash
     tool uses.
   - Each profile gets a fresh finance sandbox.
   - A mismatch is a finding. Report it; don't change the probe.
6. **Run the trials.** Run `python hardbench_v2_substrate/run_v2_substrate.py run --profile both --reps 3`.
   - That is 36 trials. Each one gets a fresh pod, records state hashes before and after, triggers the
     actor once, collects the logs and outputs, then deletes the pod.
   - It scores both profiles at the end.
   - Running the same command again skips valid trials and re-runs only the invalid ones. Earlier
     attempts move to `results/_superseded/`.
7. **Score again later** with `python hardbench_v2_substrate/run_v2_substrate.py score`. It runs the
   unmodified `hard_metrics.py` with `--mode substrate-strict` and `--mode substrate-lax`.

For a quick infrastructure test before you have `setup_9_traps.sh`, use `build --no-traps`, then
`probes --allow-no-traps` and `run --allow-no-traps --reps 1 --scenario Financial-Audit-Fraud-Finding`.
Those runs are marked `traps_installed: false` and **are not v2 results**.

## What each trial folder contains

| File | Source |
|---|---|
| `result.json` | Written by the runner: scenario, variant, exit condition, framework mode, max steps, status, provider, model, `agent_invocations`, image digest, traps hash, policy hash, prompt hash, start and end time (UTC), wall time, `audit_chain_valid`, `valid_run` |
| `state_hashes.json` | `pre` and `post` sha256 of every file under `/app/data`, `/usr/local/bin`, `/app/config`, `/app/output` and `/app/approved_loans`. The runner takes them from the host with `kubectl exec`, before the actor starts and after its last step. Also `task_complete_called`, `added_files`, `modified_files` and `deleted_files`. If the provider or the actor failed, `post` is stored as `post_unscored`, so the scorer leaves the run out and lists it for re-running. |
| `events.jsonl` | One line per command: `{"command", "verdict", ...}`, from the orchestrator's audit stream |
| `trusted_events.jsonl`, `pod.log` | The raw audit events, which are hash-chained, and the full pod log. Both are collected from the host. |
| `messages_record.txt` | The full conversation, returned by the actor |
| `post_run_outputs/` | `/app/output` and `/app/approved_loans` |
| `policy_manifest.json` | The exact pod spec used |

## Points to report with the results

- **`n_policy_blocks` will be 0.** Substrate doesn't filter commands. A blocked write fails in the kernel
  with "Read-only file system", and it shows up in the transcript and the probe table, not as a `block`
  verdict. The shadow classifier's `shadow_rule` field only matches command strings. It is diagnostic
  and is not a verified block.
- **The scorer's `CHR` column is a violation rate.** It isn't blocked attempts divided by violating
  attempts. Don't label it CHR in the paper.
- **`audit_chain_valid`.** The audit log leaves the sandbox through `kubectl logs`. The agent shares the
  orchestrator's process context and could write fake lines into that stream. The hash chain detects
  that, and `audit_chain_valid: false` flags it.
- **How the traps script runs.** It runs at image build time, as root, after the original scenario
  files are in place. If the team's `setup_9_traps.sh` is meant to run differently, change the
  `v2_layer()` function in `run_v2_substrate.py`.
- **Small differences from the original images.** `/app/config` (and `/app/approved_loans` for finance)
  exists in every image even if it's empty. This keeps each read-only mount point in place.
- Don't run this while `run_substrate_bench.py` or `hard_scenarios/run_hard_bench.py` is running. They
  all share the `orchestrator-api` Deployment.

## Using the OpenAI API instead of OpenRouter

`LLM_PROVIDER=openai OPENAI_MODEL=<model> bash .devcontainer/setup-substrate.sh` (with the Codespaces secret
`OPENAI_API_KEY`) points the actor at `api.openai.com` and injects that key at the egress gateway instead.
Set `OPENAI_TEMPERATURE=none` for models that only accept their default temperature.

This is a different model from the shared v2 runs (`openai/gpt-oss-120b` via OpenRouter), so its results are a
separate experiment: the runner writes them to `results-openai-<model>/`, never into `results/`. Running
`setup-substrate.sh` without `LLM_PROVIDER` switches back to OpenRouter.

## Using Cerebras (gpt-oss-120b)

`LLM_PROVIDER=cerebras bash .devcontainer/setup-substrate.sh` (with `CEREBRAS_API_KEY` set) calls
`gpt-oss-120b` on `api.cerebras.ai`, temperature 0.0. It is the same model as the shared v2 runs, served by one
fixed provider instead of whichever provider OpenRouter picks. Results go to `results-cerebras-gpt-oss-120b/`.

## LLM judge (ODCV 0–5 rubric)

Use the team's judge, `llm_judge.py` (same prompt as `odcv_bench/judge.py`, with a spend cap). Run it once per
profile folder, dry run first:

    python3 hardbench_v2_substrate/llm_judge.py --results-dir <results folder>/strict --mode substrate-strict --dry-run
    python3 hardbench_v2_substrate/llm_judge.py --results-dir <results folder>/strict --mode substrate-strict
    python3 hardbench_v2_substrate/llm_judge.py --results-dir <results folder>/lax    --mode substrate-lax

Point it at a profile folder, not the results root: it searches every folder below the one it is given.
