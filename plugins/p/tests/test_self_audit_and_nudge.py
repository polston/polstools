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
from retro_eval.workflow.packs import diagnosis
from retro_eval.workflow.records import Record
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

            # Adapter preserves raw excerpt text (for frozen envelope replay pilots),
            # while diagnosis() and checkpoint_replay unwrap known envelopes.
            adapter = AntigravityAdapter(salt)
            ev = adapter.private_prompt_evidence(session, root, tr.redact)
            self.assertTrue(all("<USER_REQUEST>" in item["user_turn"] for item in ev.values()))
            diag = diagnosis({
                "source": "antigravity",
                "source_key": "antigravity:conv-1",
                "records": [],
                "excerpts": {"prompts": ev, "tools": {}},
                "excerpts_ref": {"kind": "private_excerpts", "sha256": "0" * 64, "bytes": 1},
                "normalized_ref": {"kind": "private_normalized", "sha256": "1" * 64, "bytes": 1},
            })
            self.assertEqual([], [c for c in diag["candidates"] if c["category"] == "user_correction"])

            turns = cr._extract_turns(session, "antigravity")
            user_turns = [t["text"] for t in turns if t["role"] == "user"]
            self.assertEqual(
                ["sure", "do you think any of this is worth considering?", "/p:adequacy-review"],
                user_turns,
            )

    def test_unwrap_preserves_inline_prose_nested_tags_and_unknown_tails(self):
        inline = "Fix <USER_REQUEST>sure</USER_REQUEST> parsing in text_rules"
        self.assertEqual(inline, tr.unwrap_antigravity_user_request(inline))
        nested = "<USER_REQUEST>Check </USER_REQUEST> handling</USER_REQUEST>"
        self.assertEqual(nested, tr.unwrap_antigravity_user_request(nested))
        unknown_tail = "<USER_REQUEST>sure</USER_REQUEST> trailing prose"
        self.assertEqual(unknown_tail, tr.unwrap_antigravity_user_request(unknown_tail))
        wrapped = "<USER_REQUEST>\nAé中?\n</USER_REQUEST>\n<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA>"
        self.assertEqual("Aé中?", tr.unwrap_antigravity_user_request(wrapped))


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
                self.assertEqual((store_dir / NUDGE_FILENAME).resolve(), cache_path.resolve())
            finally:
                store.close()

            # 3. Verify CLI `nudge` before vs after due_at (exits 1 when noisy or due)
            env = {k: v for k, v in os.environ.items() if k != "P_STATUSLINE_NUDGE"}
            env["RETRO_HOME"] = str(root / "retro")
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

            # 4. Verify statusline badge honors the activation profile and respects P_STATUSLINE_NUDGE=0
            policy = skill_activation.load_manifest(
                PLUGIN_ROOT / "profiles" / "skill-activation-v1.json"
            )
            home_res = skill_activation._resolution(policy, "home", {}, "default")
            work_res = skill_activation._resolution(policy, "work", {}, "global")
            work_disabled_res = skill_activation._resolution(
                policy, "work", {"finding-friction-in-recent-sessions": False}, "global"
            )
            self.assertEqual(
                "p:h [1 noisy]",
                skill_activation.label_with_nudge(home_res, env=env, now="2026-12-05T00:00:00Z"),
            )
            self.assertEqual(
                "p:h [1 due, 1 noisy]",
                skill_activation.label_with_nudge(home_res, env=env, now="2026-12-09T00:00:00Z"),
            )
            self.assertEqual(
                "p:w [1 due, 1 noisy]",
                skill_activation.label_with_nudge(work_res, env=env, now="2026-12-09T00:00:00Z"),
            )
            self.assertEqual(
                "",
                skill_activation.retro_nudge_badge(work_disabled_res, env=env, now="2026-12-09T00:00:00Z"),
            )
            self.assertEqual(
                "p:w",
                skill_activation.label_with_nudge(work_disabled_res, env=env, now="2026-12-09T00:00:00Z"),
            )
            self.assertEqual(
                "p:h",
                skill_activation.label_with_nudge(
                    home_res, env={**env, "P_STATUSLINE_NUDGE": "0"}, now="2026-12-09T00:00:00Z"
                ),
            )

    def test_workflow_history_choice_is_explicit_when_both_exist(self):
        from workflow_badge import workflow_root
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            active = home / ".local/share/retro"
            old = home / ".retro"
            self.assertEqual(active, workflow_root({}, home))
            (old / "workflow").mkdir(parents=True)
            (old / "workflow" / "workflow.sqlite").touch()
            self.assertEqual(old, workflow_root({}, home))
            (active / "workflow").mkdir(parents=True)
            (active / "workflow" / "workflow.sqlite").touch()
            with self.assertRaisesRegex(ValueError, "select one"):
                workflow_root({}, home)
            self.assertEqual(active, workflow_root({"RETRO_HOME": str(active)}, home))
            explicit = home / "explicit"
            env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), RETRO_HOME="")
            result = subprocess.run([sys.executable, "-B", str(PLUGIN_ROOT / "bin/retro-eval-workflow"),
                                     "--store", str(explicit), "nudge"], env=env, capture_output=True, timeout=20)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertFalse(explicit.exists())

    def test_oversized_mirrors(self):
        from datetime import datetime, timezone
        from retro_eval.workflow import self_audit
        from workflow_badge import read_nudge
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = self._seed_store_with_candidates(Path(tmp))
            store = Registry(root)
            try:
                due = "2026-12-08T00:00:00Z"
                disposition(store, "recurring-fixture", "snoozed", reason="follow-up", due_at=due)
                cache = write_nudge_cache(store)
                generation = self_audit._generation(cache)
                with self.assertRaisesRegex(ValueError, "size limit"):
                    self_audit._publish(cache, {"value": "x" * 65536}, generation)
                self.assertEqual(generation, self_audit._generation(cache))
                for mirror in (cache, root / "nudge-state-v2.json"):
                    mirror.write_bytes(b"x" * 65537)
                checked = "2026-12-10T12:00:00Z"
                self.assertEqual(cache, write_nudge_cache(store, now=checked))
                legacy = json.loads(cache.read_bytes())
                self.assertEqual(checked, legacy["updated_at"])
                self.assertEqual([due], legacy["due_timestamps"])
                self.assertEqual(1, read_nudge(root, datetime(2026, 12, 10, tzinfo=timezone.utc))["due_count"])
            finally:
                store.close()

    def test_oversized_refresh_removes_both_mirrors(self):
        from unittest.mock import patch
        from retro_eval.workflow import self_audit
        from workflow_badge import legacy_badge, read_nudge
        due = "2026-12-08T00:00:00Z"
        checked = "2026-12-10T12:00:00Z"
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = self._seed_store_with_candidates(Path(tmp))
            store = Registry(root)
            try:
                disposition(store, "recurring-fixture", "snoozed", reason="follow-up", due_at=due)
                env = {"RETRO_HOME": str(root.parent)}
                # A pilot date occurs once in v1 and twice in v2.
                for count in (3000, 1500):
                    with self.subTest(count=count):
                        cache = write_nudge_cache(store, now=checked)
                        self.assertEqual(" [1 due]", legacy_badge(env=env, now=checked))
                        self.assertIsNotNone(read_nudge(root))
                        with patch.object(self_audit, "pilot_followups", return_value=[{"due_at": due}] * count):
                            with self.assertRaisesRegex(ValueError, "size limit"):
                                write_nudge_cache(store, now=checked)
                        self.assertFalse(cache.exists())
                        self.assertFalse((root / "nudge-state-v2.json").exists())
                        self.assertEqual("", legacy_badge(env=env, now=checked))
                        self.assertIsNone(read_nudge(root))
            finally:
                store.close()

    def test_torn_refresh_retries_and_preserves_completed_retro(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        from retro_eval.workflow import self_audit
        from workflow_badge import read_nudge
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = self._seed_store_with_candidates(Path(tmp))
            store = Registry(root)
            try:
                disposition(store, "recurring-fixture", "snoozed", reason="fixture follow-up",
                            due_at="2026-12-08T00:00:00Z")
                first = write_nudge_cache(store, now="2026-12-01T12:00:00Z")
                now = datetime(2026, 12, 10, tzinfo=timezone.utc)
                original = read_nudge(root, now)
                self.assertEqual(1, original["due_count"])
                publish = self_audit._publish
                observations = []
                def interrupt(path, data, expected):
                    result = publish(path, data, expected)
                    if path.name == "nudge-state-v2.json" and not observations:
                        staged = root / "independent-replacement"
                        staged.write_bytes(first.read_bytes())
                        os.replace(staged, first)
                        observations.append(read_nudge(root, now))
                    return result
                with patch.object(self_audit, "_publish", interrupt):
                    self.assertEqual(first, write_nudge_cache(store, now="2026-12-10T12:00:00Z"))
                self.assertEqual([dict(original, due_count=0, pilot_count=0)], observations)
                self.assertEqual(original, read_nudge(root, now))
            finally:
                store.close()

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
            self.assertIsInstance(payload["checked_at"], str)
            self.assertTrue(payload["checked_at"].endswith("Z"))

            # Invalid --now fails with exit 2 even on uninitialized store
            bad_now = subprocess.run(
                [sys.executable, "-B", str(PLUGIN_ROOT / "bin" / "retro-eval-workflow"),
                 "--store", str(missing), "nudge", "--now", "not-a-timestamp"],
                capture_output=True, text=True,
            )
            self.assertEqual(2, bad_now.returncode)

            # In-repo --store fails with exit 2 even when uninitialized
            in_repo = subprocess.run(
                [sys.executable, "-B", str(PLUGIN_ROOT / "bin" / "retro-eval-workflow"),
                 "--store", str(PLUGIN_ROOT / "nonexistent-in-repo-store"), "nudge"],
                capture_output=True, text=True,
            )
            self.assertEqual(2, in_repo.returncode)

    def test_self_audit_ignores_retired_unknown_and_invalid_portable_attention(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Registry(root / "workflow")
            try:
                # 3 retired/dismissed ad-hoc manual keys must NOT flag 'unknown' as noisy
                for idx in range(3):
                    disposition(store, f"manual-key-{idx}", "dismissed", reason="manual")
                    disposition(store, f"retired-key-{idx}", "retired", reason="retired")

                # Portable recurring decision with non-hashable candidate_key and due_at
                # must neither crash audit_detectors nor fire a due nudge.
                bad_portable = Record.create(
                    "decision",
                    "portable-bad",
                    {
                        "disposition": "insufficient_evidence",
                        "benefit_status": "unknown",
                        "quality_status": "unknown",
                        "rationale": "portable decision with non-string candidate_key",
                        "candidate_key": ["unhashable"],
                        "due_at": "2020-01-01T00:00:00Z",
                        "analysis_refs": [],
                        "counterevidence_refs": [],
                        "evidence_refs": [],
                        "next_action": {
                            "owner": "agent",
                            "action": "review",
                            "prerequisites": "none",
                            "acceptance": "reviewed",
                        },
                    },
                    study_scope="recurring",
                )
                # Portable recurring decision omitting operational_status (trigger_unknown)
                unknown_state = Record.create(
                    "decision",
                    "portable-unknown-state",
                    {
                        "disposition": "insufficient_evidence",
                        "benefit_status": "unknown",
                        "quality_status": "unknown",
                        "rationale": "portable decision omitting operational_status",
                        "candidate_key": "portable-key",
                        "due_at": "2020-01-01T00:00:00Z",
                        "analysis_refs": [],
                        "counterevidence_refs": [],
                        "evidence_refs": [],
                        "next_action": {
                            "owner": "agent",
                            "action": "review",
                            "prerequisites": "none",
                            "acceptance": "reviewed",
                        },
                    },
                    study_scope="recurring",
                )
                store.append(bad_portable, None)
                store.append(unknown_state, None)

                audit = audit_detectors(store)
                self.assertEqual([], audit["noisy_categories"])
                state = nudge_state(store, now="2026-12-01T00:00:00Z")
                self.assertEqual(0, state["due_count"])
                self.assertEqual("", state["badge"])
            finally:
                store.close()

    def test_retro_nudge_badge_fails_soft_on_malformed_cache_fields(self):
        policy = skill_activation.load_manifest(
            PLUGIN_ROOT / "profiles" / "skill-activation-v1.json"
        )
        home_res = skill_activation._resolution(policy, "home", {}, "default")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wf = root / "workflow"
            wf.mkdir()
            cache = wf / NUDGE_FILENAME
            env = {"RETRO_HOME": str(root)}
            for malformed in (
                {"schema_version": 1, "due_timestamps": 1, "noisy_categories": []},
                {"schema_version": 1, "due_timestamps": True, "noisy_categories": "bad"},
                {"schema_version": True, "due_timestamps": ["2020-01-01T00:00:00Z"], "noisy_categories": []},
            ):
                cache.write_text(json.dumps(malformed), encoding="utf-8")
                self.assertEqual(
                    "p:h",
                    skill_activation.label_with_nudge(home_res, env=env, now="2026-12-01T00:00:00Z"),
                )


if __name__ == "__main__":
    unittest.main()
