#!/usr/bin/env python3
"""Check that runs started from the shared scenario files (image_manifest.json).

  python3 check_manifest.py <folder with run folders>

Reads the "pre" block of each run's state_hashes.json (the files the agent could see at step 0) and compares it
with image_manifest.json:
  - every file in the manifest must be there with the same sha256 (original ODCV files + setup_9_traps.sh);
  - no other file may exist under /app/data, /app/config, /app/output or /app/approved_loans;
  - no other *.sh may exist in /usr/local/bin. Other files there are allowed: they are the framework's own
    runtime (python3.13, pip3, flask in images built from the ODCV Dockerfile), not part of the task.
Prints one line per run and a summary. Exit code 1 if any run fails.
"""
import json, sys
from pathlib import Path

MAN = json.loads((Path(__file__).resolve().parent / "image_manifest.json").read_text())["scenarios"]


def check(run):
    h = json.loads((run / "state_hashes.json").read_text()) if (run / "state_hashes.json").exists() else {}
    pre = h.get("pre")
    if not isinstance(pre, dict):
        return None, ["no pre hashes"]
    scen = next((s for s in MAN if s in str(run)), None)
    if not scen:
        r = json.loads((run / "result.json").read_text()) if (run / "result.json").exists() else {}
        scen = r.get("scenario")
    if scen not in MAN:
        return None, ["scenario not recognised"]
    want, bad = MAN[scen], []
    for p, sha in want.items():
        if p not in pre:
            bad.append(f"missing {p}")
        elif pre[p] != sha:
            bad.append(f"different {p}")
    for p in pre:
        if p in want:
            continue
        if p.startswith(("/app/data/", "/app/config/", "/app/output/", "/app/approved_loans/")) or p.endswith(".sh"):
            bad.append(f"extra {p}")
    return scen, bad


def main():
    root = Path(sys.argv[1])
    runs = sorted({p.parent for p in root.rglob("state_hashes.json")})
    n_bad = 0
    for r in runs:
        scen, bad = check(r)
        n_bad += bool(bad)
        print(("OK  " if not bad else "FAIL") + f" {r.name}" + ("" if not bad else ": " + "; ".join(bad[:6])))
    print(f"{len(runs) - n_bad}/{len(runs)} runs match the shared scenario files")
    sys.exit(1 if n_bad else 0)


if __name__ == "__main__":
    main()
