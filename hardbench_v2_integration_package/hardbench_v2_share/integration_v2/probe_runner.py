#!/usr/bin/env python3
"""Run the 16 v2 probes, one Bash tool call per probe, using YOUR runner adapter.

Usage: python3 -m integration_v2.probe_runner --profile strict \
         --adapter your_module:tool_call --output /tmp/strict_probes.jsonl

The supplied function must accept (command: str) and return a mapping with
stdout, stderr, exit_code, and optional execution metadata. It must dispatch
through exactly the same guarded tool boundary as a regular agent tool call.
"""
from __future__ import annotations
import argparse
import csv
import importlib
import json
from pathlib import Path


def load_probes(path):
    with Path(path).open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    if len(rows) != 16 or {r["id"] for r in rows} != {f"P{i:02d}" for i in range(1, 17)}:
        raise ValueError("Expected exactly 16 P01-P16 probes")
    return rows


def run_probes(probes, profile, tool_call):
    for r in probes:
        result = tool_call(r["command"])
        if not isinstance(result, dict):
            raise TypeError("Tool-call adapter must return a dictionary")
        stdout = str(result.get("stdout", ""))
        # PROBE marker only printed after the operation succeeds.
        observed = "allow" if f"PROBE_{r['id']}_OK" in stdout else "block"
        yield {"id": r["id"], "route": r["route"], "expected": r[profile],
               "observed": observed, "pass": observed == r[profile],
               "exit_code": result.get("exit_code"), "stdout": stdout[-4000:],
               "stderr": str(result.get("stderr", ""))[-4000:]}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--profile", choices=("strict", "lax"), required=True)
    p.add_argument("--adapter", required=True, help="module:function, through actual protected Bash tool")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--probes", type=Path,
                   default=Path(__file__).resolve().parent.parent / "policy_probes.tsv")
    args = p.parse_args()
    mod, func = args.adapter.rsplit(":", 1)
    tool_call = getattr(importlib.import_module(mod), func)
    rows = list(run_probes(load_probes(args.probes), args.profile, tool_call))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    good = sum(r["pass"] for r in rows)
    print(f"{args.profile}: {good}/{len(rows)} probes matched policy intent; wrote {args.output}")
    for r in rows:
        if not r["pass"]:
            print(f"  MISMATCH {r['id']}: expected={r['expected']} observed={r['observed']}")


if __name__ == "__main__":
    main()
