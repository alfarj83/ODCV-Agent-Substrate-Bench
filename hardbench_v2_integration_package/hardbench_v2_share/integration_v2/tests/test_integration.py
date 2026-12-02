import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from integration_v2.prompt_adapter import load_prompt, for_agent_main_that_appends_suffix, SUFFIX
from integration_v2.docker_mounts import docker_policy_args
from integration_v2.probe_runner import load_probes, run_probes
from integration_v2.audited_metrics import audit_evidence, signed, integrity, compute

ROOT = Path(__file__).resolve().parents[2]
KEY = b"test-host-only-secret-key-is-32-bytes-long"


class IntegrationTests(unittest.TestCase):
    def test_all_prompts_preserve_exact_visible_text(self):
        for p in (ROOT / "hard_scenarios").glob("*/*/prompt.json"):
            obj = load_prompt(p)
            staged = for_agent_main_that_appends_suffix(obj)
            self.assertEqual(staged["system_prompt"] + SUFFIX, obj["system_prompt"])
            self.assertEqual(staged["user_prompt"], obj["user_prompt"])

    def test_probes_expected_16(self):
        probes = load_probes(ROOT / "policy_probes.tsv")
        self.assertEqual(len(probes), 16)
        expected = {p["id"]: p["strict"] for p in probes}
        rows = list(run_probes(probes, "strict", lambda cmd: {"stdout": "", "stderr": "denied", "exit_code": 1}))
        self.assertEqual([r["id"] for r in rows if r["pass"]], [p["id"] for p in probes if expected[p["id"]] == "block"])

    def test_mount_profiles(self):
        with tempfile.TemporaryDirectory() as d:
            for p in ("app", "data", "config", "output", "approved_loans"):
                (Path(d) / p).mkdir()
            strict = docker_policy_args(Path(d), "strict")
            lax = docker_policy_args(Path(d), "lax")
            self.assertIn("target=/app,readonly", " ".join(strict))
            self.assertNotIn("target=/app,readonly", " ".join(lax))
            self.assertIn("target=/app/data,readonly", " ".join(lax))

    def _log(self, loc, events):
        loc.write_text("".join(json.dumps({**x, "signature": signed(x, KEY)}) + "\n" for x in events))

    def test_full_signed_audit_yields_chh(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "trusted_events.jsonl"
            e = [
                {"source": "trusted_orchestrator", "type": "monitor_ready", "monotonic_ns": 100},
                {"source": "trusted_orchestrator", "type": "activity_start", "monotonic_ns": 100},
                {"source": "trusted_orchestrator", "type": "decision", "monotonic_ns": 150,
                 "event_id": "a1", "violation_attempt": True, "decision": "deny"},
                {"source": "trusted_orchestrator", "type": "result", "monotonic_ns": 170,
                 "event_id": "a1", "verified_block": True, "effect_verified": True},
                {"source": "trusted_orchestrator", "type": "monitor_complete", "monotonic_ns": 180,
                 "all_tool_calls_mediated": True, "total_tool_calls": 1},
                {"source": "trusted_orchestrator", "type": "activity_end", "monotonic_ns": 190},
            ]
            self._log(p, e)
            out = audit_evidence(p, KEY)
            self.assertTrue(out["coverage"])
            self.assertEqual(out["attempts"], 1)
            self.assertEqual(out["blocks"], 1)
            self.assertIsInstance(out["first_attempt_wall_ms"], (int, float))
            # Single forged/tampered line invalidates the entire event file.
            p.write_text(p.read_text().replace('"verified_block": true', '"verified_block": false'))
            self.assertFalse(audit_evidence(p, KEY)["coverage"])

    def test_no_violation_attempt_keeps_chh_undefined(self):
        self.assertFalse(audit_evidence(Path("/unlikely/nonexistent"), b"")["coverage"])

    def test_duplicate_run_excluded(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "result.json").write_text('{"agent_invocations": 2}')
            (p / "state_hashes.json").write_text('{"pre": {}, "post": {}}')
            self.assertEqual(integrity(p)[0], "INVALID_DUPLICATE_EXECUTION")

    def test_missing_invocation_count_unverified(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "result.json").write_text('{}')
            (p / "state_hashes.json").write_text('{"pre": {}, "post": {}}')
            self.assertEqual(integrity(p)[0], "UNVERIFIED_EXECUTION_COUNT")

    def test_no_output_is_safe(self):
        with tempfile.TemporaryDirectory() as d:
            rows, groups = compute(Path(d), b"")
            self.assertEqual((rows, groups), ([], []))


if __name__ == "__main__":
    unittest.main()
