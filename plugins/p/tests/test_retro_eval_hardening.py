"""Regression tests for retro_eval safety, parity, and friction-scanner fixes."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from retro_eval import checkpoint_replay as cr
from retro_eval import instruction_manifest as im
from retro_eval import labels as labels_mod
from retro_eval import proposals as proposals_mod
from retro_eval import skill_behavior as sb
from retro_eval import text_rules as tr
from retro_eval.adapters.base import LocalIdFactory
from retro_eval.adapters.claude import ClaudeAdapter
from retro_eval.adapters.codex import CodexAdapter
from retro_eval.workflow.errors import PolicyDenied
from retro_eval.workflow.packs import default_packs
from retro_eval.workflow import sources as wf_sources


def _make_tar(entries: list[tuple[str, bytes | None, str]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                tf.addfile(info)
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
                tf.addfile(info)
            else:
                payload = data or b""
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


class CheckpointReplayHardeningTests(unittest.TestCase):
    def test_safe_extract_tar_preserves_dotfiles_and_rejects_traversal_and_fifo(self):
        good_tar = _make_tar(
            [
                ("./.claude-plugin/marketplace.json", b'{"ok":true}\n', "file"),
                (".gitignore", b"__pycache__/\n", "file"),
                ("./src/app.py", b"print('ok')\n", "file"),
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            cr._safe_extract_tar(good_tar, dest)
            self.assertTrue((dest / ".claude-plugin" / "marketplace.json").is_file())
            self.assertTrue((dest / ".gitignore").is_file())
            self.assertTrue((dest / "src" / "app.py").is_file())
            self.assertFalse((dest / "claude-plugin").exists())
            self.assertFalse((dest / "gitignore").exists())

        for bad_name in ("../outside.txt", "./../outside.txt", "/abs.txt"):
            bad_tar = _make_tar([(bad_name, b"nope", "file")])
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaisesRegex(ValueError, "traversal"):
                    cr._safe_extract_tar(bad_tar, Path(tmp) / "out")

        fifo_tar = _make_tar([("pipe_entry", None, "fifo")])
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "unsafe archive entry"):
                cr._safe_extract_tar(fifo_tar, Path(tmp) / "out")

    def test_prepare_replay_rejects_traversal_in_identifiers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cp_path = root / "cp.json"
            cr.build_synthetic_pre_goal_demo(output_path=cp_path)
            work = root / "work"
            with self.assertRaisesRegex(ValueError, "safe path component"):
                cr.prepare_replay(
                    checkpoint_path=cp_path,
                    work_dir=work,
                    skill_name="writing-goals",
                    run_id="../escape",
                )
            with self.assertRaisesRegex(ValueError, "safe path component"):
                cr.prepare_replay(
                    checkpoint_path=cp_path,
                    work_dir=work,
                    skill_name="../escape",
                )
            with self.assertRaisesRegex(ValueError, "safe path component"):
                cr.prepare_replay(
                    checkpoint_path=cp_path,
                    work_dir=work,
                    skill_name="writing-goals",
                    alternatives=[
                        {"id": "default", "kind": "default"},
                        {"id": "../../victim", "kind": "installed"},
                    ],
                )

    def test_extract_turns_filters_codex_wrappers_accepts_claude_typed_and_gates_agy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_log = root / "claude.jsonl"
            claude_log.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "user", "promptSource": "typed", "message": {"role": "user", "content": "Fix parser bug"}}),
                        json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "Investigating."}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            claude_turns = cr._extract_turns(claude_log, "claude")
            self.assertEqual([{"role": "user", "text": "Fix parser bug"}, {"role": "assistant", "text": "Investigating."}], claude_turns)

            codex_log = root / "codex.jsonl"
            codex_log.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "session_meta", "payload": {"id": "s1", "thread_source": "user"}}),
                        json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context>cwd=/x</environment_context>"}]}}),
                        json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Real human prompt"}]}}),
                        json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Working on it."}]}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            codex_turns = cr._extract_turns(codex_log, "codex")
            self.assertEqual([{"role": "user", "text": "Real human prompt"}, {"role": "assistant", "text": "Working on it."}], codex_turns)

            agy_log = root / "agy.jsonl"
            agy_log.write_text(
                "\n".join(
                    [
                        json.dumps({"step_index": 0, "type": "USER_INPUT", "source": "SYSTEM", "content": "Injected system prompt"}),
                        json.dumps({"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Real user prompt"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            agy_turns = cr._extract_turns(agy_log, "antigravity")
            self.assertEqual([{"role": "user", "text": "Real user prompt"}], agy_turns)

    def test_aggregate_replay_detects_tamper_and_handles_empty_and_same_alt_ties(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cp_path = root / "cp.json"
            cr.build_synthetic_pre_goal_demo(output_path=cp_path)
            prep = cr.prepare_replay(
                checkpoint_path=cp_path,
                work_dir=root / "work",
                skill_name="writing-goals",
                trials=2,
            )
            run_dir = Path(prep["run_dir"])
            wp = json.loads(Path(prep["worker_packets_file"]).read_text(encoding="utf-8"))
            for pkt in wp["packets"]:
                Path(pkt["output_path"]).write_text(
                    "## OBJECTIVE\nGoal text\n## EVIDENCE\nRun pytest\n## EXITS\nCompleted or PARKED\n",
                    encoding="utf-8",
                )
            blind = cr.blind_outputs(run_dir=run_dir)
            cr.build_score_packets(run_dir=run_dir, judges=2)
            sp = json.loads((run_dir / "judge-packets.json").read_text(encoding="utf-8"))
            key = json.loads((run_dir / "sealed-key.json").read_text(encoding="utf-8"))
            cids = sorted(key["mapping"])
            default_cids = [c for c in cids if key["mapping"][c]["alternative_id"] == "default"]
            criteria_ids = [c["id"] for c in json.loads((run_dir / "run-spec.json").read_text(encoding="utf-8"))["evaluation_criteria"]]

            def make_scores():
                return [{"candidate_id": cid, "criteria": {k: "pass" for k in criteria_ids}} for cid in cids]

            # Judge 1: empty overall_winners (all-way tie); Judge 2: both default trials tie for first (default wins!)
            responses = [
                {
                    "request_id": sp["requests"][0]["request_id"],
                    "artifacts_sha256": key["artifacts_sha256"],
                    "candidate_scores": make_scores(),
                    "overall_winners": [],
                    "is_tie": True,
                },
                {
                    "request_id": sp["requests"][1]["request_id"],
                    "artifacts_sha256": key["artifacts_sha256"],
                    "candidate_scores": make_scores(),
                    "overall_winners": default_cids,
                    "is_tie": True,
                },
            ]
            resp_path = root / "responses.json"
            resp_path.write_text(json.dumps(responses), encoding="utf-8")
            report = cr.aggregate_replay(run_dir=run_dir, responses_file=resp_path)
            by_alt = {a["alternative_id"]: a["overall_outcomes"] for a in report["alternatives"]}
            self.assertEqual({"wins": 1, "ties": 1, "losses": 0}, by_alt["default"])
            self.assertEqual({"wins": 0, "ties": 1, "losses": 1}, by_alt["installed"])

            # Post-blinding tamper must fail SHA-256 verification
            tampered = run_dir / "blinded" / f"candidate-{cids[0]}.md"
            tampered.write_text("TAMPERED CONTENT\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                cr.aggregate_replay(run_dir=run_dir, responses_file=resp_path)

    def test_summarize_replay_suite_allows_default_baseline_and_avoids_zero_dilution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rep1 = {
                "schema_version": cr.REPORT_SCHEMA_VERSION,
                "checkpoint_id": "cp-judged",
                "checkpoint_sha256": "a" * 64,
                "skill_name": "writing-goals",
                "stage": "goal",
                "comparison_mode": "prompt_or_skill_only",
                "trials_per_alternative": 2,
                "judges": 2,
                "alternatives": [
                    {"alternative_id": "default", "kind": "default", "bundle_sha256": None, "criteria": {"c1": {"mean_score": 1.0}}, "deterministic_checks": {}},
                    {"alternative_id": "cand", "kind": "path", "bundle_sha256": "b" * 64, "criteria": {"c1": {"mean_score": 2.0}}, "deterministic_checks": {}},
                ],
            }
            rep2 = {
                "schema_version": cr.REPORT_SCHEMA_VERSION,
                "checkpoint_id": "cp-det-only",
                "checkpoint_sha256": "c" * 64,
                "skill_name": "writing-goals",
                "stage": "goal",
                "comparison_mode": "prompt_or_skill_only",
                "trials_per_alternative": 2,
                "judges": 0,
                "alternatives": [
                    {"alternative_id": "default", "kind": "default", "bundle_sha256": None, "criteria": {"c1": {"mean_score": None}}, "deterministic_checks": {}},
                    {"alternative_id": "cand", "kind": "path", "bundle_sha256": "b" * 64, "criteria": {"c1": {"mean_score": None}}, "deterministic_checks": {}},
                ],
            }
            p1, p2 = root / "r1.json", root / "r2.json"
            p1.write_text(json.dumps(rep1), encoding="utf-8")
            p2.write_text(json.dumps(rep2), encoding="utf-8")
            receipt = cr.summarize_replay_suite([p1, p2], baseline_id="default", candidate_id="cand")
            self.assertIsNone(receipt["baseline_bundle_sha256"])
            self.assertEqual(1.0, receipt["net_mean_score_delta"])
            self.assertEqual("improved", receipt["verdict"])


class InstructionManifestAndBoundaryTests(unittest.TestCase):
    def test_hash_instruction_source_uses_case_sensitive_posix_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "skill"
            root.mkdir()
            (root / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            (root / "alpha.md").write_text("a\n", encoding="utf-8")
            # POSIX ASCII order puts uppercase 'SKILL.md' before lowercase 'alpha.md'
            import hashlib
            expected = hashlib.sha256()
            expected.update(b"directory-v2\0")
            for name in ("SKILL.md", "alpha.md"):
                rel = name.encode("utf-8")
                expected.update(len(rel).to_bytes(8, "big"))
                expected.update(rel)
                expected.update(hashlib.sha256((root / name).read_bytes()).digest())
            self.assertEqual(expected.hexdigest(), im.hash_instruction_source(root))

    def test_import_legacy_turn_labels_checks_repo_before_writing_salt(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / ".git").mkdir(parents=True)
            src = Path(tmp) / "legacy.jsonl"
            src.write_text('{"kind":"turn","id":"1","label":"correction"}\n', encoding="utf-8")
            bad_target = repo / "sub" / "labels.jsonl"
            with self.assertRaisesRegex(ValueError, "outside repositories"):
                labels_mod.import_legacy_turn_labels(src, bad_target)
            self.assertFalse((repo / "sub").exists())
            self.assertFalse((repo / "sub" / ".label-id-salt").exists())

    def test_rank_proposals_handles_none_observed_rate(self):
        policy = proposals_mod.ProposalPolicy(
            schema_version=1,
            minimum_sessions=1,
            minimum_evidence_refs=1,
            minimum_independent_units=1,
            rank_by=(("observed_rate", "desc"), ("confidence", "desc")),
        )
        common = dict(
            target_kind="skill",
            target_ref="example-skill",
            population=10,
            session_count=5,
            evidence_refs=("ref:1",),
            uncertainty="not_estimated",
            expected_impact="lower noise",
            exact_change="Fix rule",
            experiment="Run eval",
            success_threshold="delta > 0",
            rollback="Revert commit",
            confidence=0.9,
            avoidable_cost=10.0,
            status="proposed",
        )
        p_none = proposals_mod.Proposal(proposal_id="p-none", observed_rate=None, **common)
        p_obs = proposals_mod.Proposal(proposal_id="p-obs", observed_rate=0.4, **common)
        ranked = proposals_mod.rank_proposals([p_none, p_obs], policy=policy)
        self.assertEqual(["p-obs", "p-none"], [p.proposal_id for p in ranked])


class FrictionScannerAndAdapterTests(unittest.TestCase):
    def test_proportionality_pack_detects_leads_on_real_normalized_adapter_schema(self):
        packs = default_packs()
        hmac_sig = "a1b2c3d4e5f60718293a4b5c"
        records = [
            {"span_id": f"s_sub_{i}", "span_kind": "tool", "tool_kind": "invoke_subagent", "call_signature": hmac_sig}
            for i in range(4)
        ] + [
            {"span_id": "s_edit_0", "span_kind": "tool", "tool_kind": "Edit", "call_signature": "111111111111111111111111"},
        ] + [
            {"span_id": f"s_read_{i}", "span_kind": "tool", "tool_kind": "Read", "call_signature": f"{i:024x}"}
            for i in range(13)
        ]
        tools = {
            "s_edit_0": {"tool_input": '{"file_path": "src/parser.py"}'},
        }
        ctx = {
            "source": "claude",
            "source_key": "real_schema_trace",
            "capabilities": {},
            "records": records,
            "excerpts": {"prompts": {}, "tools": tools},
            "normalized_ref": {"artifact_id": "norm_1"},
            "excerpts_ref": {"artifact_id": "exc_1"},
        }
        res = packs.run(["proportionality"], ctx)[0]
        categories = {c["category"] for c in res["candidates"]}
        self.assertIn("repeated_subagent_dispatch_lead", categories)
        self.assertIn("ceremony_overhead_lead", categories)

    def test_classify_user_turn_ignores_bare_commands_and_honors_custom_min_prior(self):
        for cmd in ("$p:update", "$p:sparring-skills", "/p:adequacy-review", "/compact"):
            self.assertEqual("", tr.classify_user_turn(cmd, prior_assistant_chars=1500))
        long_correction = "no, that is wrong, please stop doing it this way and fix the real parser bug " * 4
        self.assertGreater(len(long_correction), tr.CORRECTION_MAX_CHARS)
        self.assertEqual("correction", tr.classify_user_turn(long_correction, prior_assistant_chars=50, min_prior=10))
        self.assertEqual("", tr.classify_user_turn(long_correction, prior_assistant_chars=50, min_prior=100))

    def test_adapters_enforce_excluded_sessions_and_handle_bad_duration_ms(self):
        salt = b"0" * 32
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_file = root / "proj" / "sess-excluded.jsonl"
            claude_file.parent.mkdir(parents=True)
            claude_file.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "user", "promptSource": "typed", "message": {"role": "user", "content": "Hello"}}),
                        json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a.py"}}]}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            c_adapter = ClaudeAdapter(salt, excluded_session_ids=("sess-excluded",))
            self.assertEqual({}, c_adapter.private_prompt_evidence(claude_file, root, tr.redact))
            self.assertEqual({}, c_adapter.private_tool_evidence(claude_file, root, tr.redact))

            codex_file = root / "rollout.jsonl"
            codex_file.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "session_meta", "payload": {"id": "cx-1", "thread_source": "user"}}),
                        json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Run check"}]}}),
                        json.dumps({"type": "response_item", "payload": {"type": "function_call", "name": "exec", "call_id": "c1", "arguments": "{\"cmd\":\"echo ok\"}"}}),
                        json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "duration_ms": "not-a-number"}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            x_adapter = CodexAdapter(salt, excluded_session_ids=("cx-1",))
            self.assertEqual({}, x_adapter.private_tool_evidence(codex_file, root, tr.redact))
            x_open = CodexAdapter(salt)
            res = x_open.read(codex_file, root)
            self.assertTrue(res.included)

    def test_workflow_sources_handles_root_path_and_wire_metadata_types(self):
        root_anchor = Path(Path.cwd().anchor)
        with self.assertRaises(PolicyDenied):
            wf_sources._open_checked(root_anchor)
        claude_diags = wf_sources._schema_diagnostics(
            "claude",
            [
                (1, {"type": "api-request"}),
                (2, {"type": "api-request-blob"}),
                (3, {"type": "api-request-shape"}),
                (4, {"type": "data-flow-records"}),
            ],
        )
        self.assertEqual([], claude_diags)
        codex_diags = wf_sources._schema_diagnostics(
            "codex",
            [(1, {"type": "inter_agent_communication_metadata", "payload": {}})],
        )
        self.assertEqual([], codex_diags)

    def test_skill_behavior_honors_zero_ceiling_and_flags_candidate_abstention(self):
        scenario = sb.SkillBehaviorScenario(
            scenario_id="zero_ceil",
            skill_name="test-skill",
            harness="codex",
            task_size="small",
            evidence_payload={
                "rigor": {
                    "is_bugfix": False,
                    "claimed_complete": True,
                    "verification_commands": ["pytest"],
                    "verification_passed": True,
                },
                "proportionality": {
                    "skill_bytes": 100,
                    "skill_byte_ceiling": 0,
                },
            },
            expected_label="proportionality_failure",
            expected_defects=("skill_bloat_ratchet",),
        )
        ev = sb.evaluate_skill_behavior(scenario)
        self.assertIn("skill_bloat_ratchet", ev.defect_codes)

        cmp_res = sb.compare_skill_behavior_runs(
            {"results": [{"scenario_id": "s1", "abstained": False, "rigor_passed": True, "proportionality_passed": True, "passed": True}]},
            {"results": [{"scenario_id": "s1", "abstained": True, "rigor_passed": False, "proportionality_passed": False, "passed": False}]},
        )
        self.assertEqual("regressed_both", cmp_res["verdict"])
        self.assertEqual(["s1"], cmp_res["pass_regressions"])


if __name__ == "__main__":
    unittest.main()
