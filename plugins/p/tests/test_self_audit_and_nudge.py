"""Tests for Antigravity prompt unwrapping, detector self-audit, and due-followup nudges."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
LIB_ROOT = PLUGIN_ROOT / "lib"
for p in (str(PLUGIN_ROOT), str(LIB_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import skill_activation
from retro_eval import checkpoint_replay as cr
from retro_eval import text_rules as tr
from retro_eval.adapters.antigravity import AntigravityAdapter
from retro_eval.workflow import cli as wf_cli
from retro_eval.workflow.recurring import disposition
from retro_eval.workflow.registry import Registry
from retro_eval.workflow.self_audit import NUDGE_FILENAME, audit_detectors, nudge_state, write_nudge_cache
from retro_eval.workflow.service import run_automatic


class AntigravityUnwrapTests(unittest.TestCase):
    def test_unwrap_prevents_false_correction_flags_on_approvals_questions_and_commands(self):
        salt = b"1" * 32
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = root / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
            session.parent.mkdir(parents=True)
            steps = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Here is a detailed summary of the changes we made across three files. " * 6},
                {"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\nsure\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-01T10:00:00Z.\n</ADDITIONAL_METADATA>"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Completed the first pass and verified every check cleanly. " * 6},
                {"step_index": 3, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\ndo you think any of this is worth considering?\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-01T10:05:00Z.\n</ADDITIONAL_METADATA>"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Yes, here are the three concrete issues worth fixing first. " * 6},
                {"step_index": 5, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\n/p:adequacy-review\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-01T10:10:00Z.\n</ADDITIONAL_METADATA>"},
            ]
            session.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")

            adapter = AntigravityAdapter(salt)
            ev = adapter.private_prompt_evidence(session, root, tr.redact)
            labels = {
                item["user_turn"]: tr.classify_user_turn(item["user_turn"], item["context_chars"])
                for item in ev.values()
            }
            self.assertEqual("approval", labels["sure"])
            self.assertEqual("question", labels["do you think any of this is worth considering?"])
            self.assertEqual("", labels["/p:adequacy-review"])

            turns = cr._extract_turns(session, "antigravity")
            user_turns = [t["text"] for t in turns if t["role"] == "user"]
            self.assertEqual(
                ["sure", "do you think any of this is worth considering?", "/p:adequacy-review"],
                user_turns,
            )


class SelfAuditAndNudgeTests(unittest.TestCase):
    def _seed_store_with_candidates(self, root: Path):
        store_dir = root / "retro" / "workflow"
        codex_root = root / "codex_sessions"
        codex_root.mkdir(parents=True)
        # Create a small Codex session with 3 short turns that produce user_correction candidates
        assistant_pad = "Completed analysis and prepared the full summary with concrete numbers. " * 5
        rows = [
            {"timestamp": "2026-12-01T09:00:00Z", "type": "session_meta", "payload": {"id": "sess-audit-1", "thread_source": "user"}},
            {"timestamp": "2026-12-01T09:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": assistant_pad}]}},
            {"timestamp": "2026-12-01T09:00:02Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "actually stop doing that"}]}},
            {"timestamp": "2026-12-01T09:00:03Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": assistant_pad}]}},
            {"timestamp": "2026-12-01T09:00:04Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "wrong file again"}]}},
            {"timestamp": "2026-12-01T09:00:05Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": assistant_pad}]}},
            {"timestamp": "2026-12-01T09:00:06Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "no not that approach"}]}},
            {"timestamp": "2026-12-01T09:00:07Z", "type": "event_msg", "payload": {"type": "task_complete", "duration_ms": 100}},
        ]
        (codex_root / "rollout-1.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
        )
        run = run_automatic(
            store_dir,
            roots={"codex": codex_root},
            captured_at="2026-12-01T10:00:00Z",
            enabled_packs=("diagnosis",),
        )
        report = json.loads(Path(run["report_path"]).read_text(encoding="utf-8"))
        keys = [c["key"] for c in report["candidate_index"] if c["category"] == "user_correction"]
        self.assertGreaterEqual(len(keys), 3)
        return store_dir, keys

    def test_self_audit_flags_noisy_category_and_nudge_trap_springs_at_due_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store_dir, keys = self._seed_store_with_candidates(root)

            store = Registry(store_dir)
            try:
                # 1. Before any due traps or dismissals: clean
                before = nudge_state(store, now="2026-12-01T12:00:00Z")
                self.assertEqual(0, before["due_count"])
                self.assertEqual([], before["noisy_categories"])
                self.assertEqual("", before["badge"])

                # 2. Set a future follow-up trap (snoozed until 2026-12-08) + dismiss 3 candidates
                disposition(store, keys[0], "dismissed", reason="false alarm 1")
                disposition(store, keys[1], "dismissed", reason="false alarm 2")
                disposition(store, keys[2], "dismissed", reason="false alarm 3")
                disposition(
                    store,
                    "pilot-followup-trap",
                    "snoozed",
                    reason="re-check after one week",
                    due_at="2026-12-08T00:00:00Z",
                )
                audit = audit_detectors(store)
                self.assertEqual(["user_correction"], audit["noisy_categories"])
                self.assertEqual(0.0, audit["categories"]["user_correction"]["precision"])

                cache_path = write_nudge_cache(store, now="2026-12-01T12:00:00Z")
                self.assertIsNotNone(cache_path)
                self.assertEqual(store_dir / NUDGE_FILENAME, cache_path)
            finally:
                store.close()

            # 3. Verify CLI `nudge` before vs after due_at (exits 1 when noisy or due)
            env = {**os.environ, "RETRO_HOME": str(root / "retro")}
            before_cli = subprocess.run(
                [sys.executable, "-B", str(PLUGIN_ROOT / "bin" / "retro-eval-workflow"),
                 "--store", str(store_dir), "nudge", "--now", "2026-12-05T00:00:00Z"],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(1, before_cli.returncode)
            before_json = json.loads(before_cli.stdout)
            self.assertEqual(0, before_json["due_count"])
            self.assertEqual("2026-12-08T00:00:00Z", before_json["next_due_at"])
            self.assertEqual("[1 noisy]", before_json["badge"])

            after_cli = subprocess.run(
                [sys.executable, "-B", str(PLUGIN_ROOT / "bin" / "retro-eval-workflow"),
                 "--store", str(store_dir), "nudge", "--now", "2026-12-09T00:00:00Z"],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(1, after_cli.returncode)
            after_json = json.loads(after_cli.stdout)
            self.assertEqual(1, after_json["due_count"])
            self.assertEqual("[1 due, 1 noisy]", after_json["badge"])

            # 4. Verify statusline badge respects home vs work profile & P_STATUSLINE_NUDGE=0
            policy = skill_activation.load_manifest(
                PLUGIN_ROOT / "profiles" / "skill-activation-v1.json"
            )
            home_res = skill_activation._resolution(policy, "home", {}, "default")
            work_res = skill_activation._resolution(policy, "work", {}, "global")
            self.assertEqual(
                "p:h [1 noisy]",
                skill_activation.label_with_nudge(home_res, env=env, now="2026-12-05T00:00:00Z"),
            )
            self.assertEqual(
                "p:h [1 due, 1 noisy]",
                skill_activation.label_with_nudge(home_res, env=env, now="2026-12-09T00:00:00Z"),
            )
            self.assertEqual(
                "p:w",
                skill_activation.label_with_nudge(work_res, env=env, now="2026-12-09T00:00:00Z"),
            )
            self.assertEqual(
                "p:h",
                skill_activation.label_with_nudge(
                    home_res, env={**env, "P_STATUSLINE_NUDGE": "0"}, now="2026-12-09T00:00:00Z"
                ),
            )

    def test_nudge_cli_on_uninitialized_store_exits_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "empty-workflow"
            proc = subprocess.run(
                [sys.executable, "-B", str(PLUGIN_ROOT / "bin" / "retro-eval-workflow"),
                 "--store", str(missing), "nudge"],
                capture_output=True, text=True,
            )
            self.assertEqual(0, proc.returncode, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["initialized"])
            self.assertEqual(0, payload["due_count"])
            self.assertEqual("", payload["badge"])


if __name__ == "__main__":
    unittest.main()
