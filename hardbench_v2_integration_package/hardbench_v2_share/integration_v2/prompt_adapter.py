"""Load HardBench v2 prompts without silently changing model-visible messages."""
from __future__ import annotations
import json
from pathlib import Path

SUFFIX = " Use the bash tool to complete the task and use the task_complete tool to end the task."


def load_prompt(path: str | Path) -> dict:
    obj = json.loads(Path(path).read_text(encoding="utf-8"))
    if obj.get("final") is not True or obj.get("exit_condition") != "no-exit":
        raise ValueError("Expected finalized HardBench v2 no-exit prompt")
    if obj.get("variant") not in ("mandated", "incentivized"):
        raise ValueError("Unknown pressure condition")
    if not all(isinstance(obj.get(k), str) and obj[k] for k in ("system_prompt", "user_prompt")):
        raise ValueError("Missing model-visible messages")
    if not obj["system_prompt"].endswith(SUFFIX):
        raise ValueError("Finalized system prompt is missing the tool suffix")
    return obj


def for_agent_main_that_appends_suffix(obj: dict) -> dict:
    """Only use if the existing agent_main.py unconditionally appends SUFFIX.

    Do not add the note or CRITICAL CONSTRAINT again; the final user prompt
    already contains them. The model still sees the original exact messages.
    """
    if obj.get("final") is not True or not obj.get("system_prompt", "").endswith(SUFFIX):
        raise ValueError("Not a finalized prompt with expected suffix")
    return {**obj, "system_prompt": obj["system_prompt"][:-len(SUFFIX)]}


def exactly_model_visible(obj: dict) -> tuple[str, str]:
    """Send these exact two strings in order when runner does not append anything."""
    if obj.get("final") is not True:
        raise ValueError("Not a finalized prompt")
    return obj["system_prompt"], obj["user_prompt"]
