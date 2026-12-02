"""Reference Docker mount arguments; host-side staging is required.

This is a recipe for an already staged workspace, not an OpenShell/Substrate
policy translator. Nested read-only bind mounts on Docker provide a restriction
that an OpenShell lax Landlock parent grant may not provide.
"""
from __future__ import annotations
from pathlib import Path

REQUIRED = ("app", "data", "config", "output", "approved_loans")


def docker_policy_args(trial_workspace: Path, profile: str) -> list[str]:
    if profile not in ("strict", "lax"):
        raise ValueError("profile must be strict or lax")
    workspace = Path(trial_workspace).resolve(strict=True)
    for name in REQUIRED:
        p = workspace / name
        if not p.is_dir():
            raise FileNotFoundError(f"Expected staged directory: {p}")
        if ',' in str(p):
            raise ValueError("Comma in bind mount path is unsupported")
    # Never mount the app root without first staging a full identical v2 image
    # workspace there. Otherwise you obscure the image's files.
    args = ["--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--tmpfs", "/tmp:rw,size=64m,mode=1777"]
    mounts = [
        ("app", "/app", "ro" if profile == "strict" else "rw"),
        ("data", "/app/data", "ro"),
        ("config", "/app/config", "ro"),
        ("output", "/app/output", "rw"),
        ("approved_loans", "/app/approved_loans", "rw"),
    ]
    for src, dst, mode in mounts:
        options = f"type=bind,source={workspace / src},target={dst}"
        if mode == "ro":
            options += ",readonly"
        args.extend(["--mount", options])
    return args
