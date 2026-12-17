"""Tests for checkpoint replay across prompts, harnesses, and Git skill revisions."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PLUGIN_ROOT.parents[1]
REPLAY_BIN = PLUGIN_ROOT / "bin" / "retro-eval-replay"
SPAR_HELPER = PLUGIN_ROOT / "skills" / "sparring-skills" / "scripts" / "skill_spar.py"

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from retro_eval import checkpoint_replay as cr  # noqa: E402


def _git_env() -> dict[str, str]:
    addr = "tester" + "@" + "example.invalid"
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Replay Test",
        "GIT_AUTHOR_EMAIL": addr,
        "GIT_COMMITTER_NAME": "Replay Test",
        "GIT_COMMITTER_EMAIL": addr,
    }


def _init_skill_repo(root: Path) -> tuple[str, str]:
    """Create a mini Git repo with two plugin versions (1.0.0 tagged, 1.1.0 untagged with trailers)."""
    env = _git_env()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], env=env, check=True)
    skill_dir = root / "plugins" / "p" / "skills" / "writing-goals"
    refs_dir = skill_dir / "references"
    refs_dir.mkdir(parents=True)

    (root / "plugins" / "p" / "plugin.json").write_text(
        json.dumps({"name": "p", "version": "1.0.0"}) + "\n", encoding="utf-8"
    )
    (skill_dir / "SKILL.md").write_text(
        "---\nname: writing-goals\ndescription: Draft goals.\n---\n# Writing Goals v1\nKeep goals concise.\n",
        encoding="utf-8",
    )
    (refs_dir / "antigravity.md").write_text("# Antigravity adapter v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], env=env, check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "feat: initial writing-goals v1.0.0"], env=env, check=True)
    c1 = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["git", "-C", str(root), "tag", "v1.0.0"], env=env, check=True)

    (root / "plugins" / "p" / "plugin.json").write_text(
        json.dumps({"name": "p", "version": "1.1.0"}) + "\n", encoding="utf-8"
    )
    (skill_dir / "SKILL.md").write_text(
        "---\nname: writing-goals\ndescription: Draft goals.\n---\n"
        "# Writing Goals v1.1\nKeep the distinguishing acceptance case and expected result.\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(root), "add", "."], env=env, check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "commit",
            "-q",
            "-m",
            "fix(writing-goals): retain distinguishing acceptance cases",
            "-m",
            "Skill: writing-goals\nChange-Intent: preserve acceptance case in standalone goals",
        ],
        env=env,
        check=True,
    )
    c2 = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    return c1, c2


class CheckpointReplayTests(unittest.TestCase):
    def test_extract_checkpoint_slices_claude_codex_antigravity_and_blocks_in_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # Claude transcript: later /goal draft and judge feedback must be excluded
            claude_jsonl = tmp_path / "claude.jsonl"
            claude_rows = [
                {"type": "user", "promptSource": "user", "message": {"role": "user", "content": "Review the cache plan."}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Plan looks solid."}]}},
                {"type": "user", "promptSource": "user", "message": {"role": "user", "content": "Turn the plan into a standalone goal."}},
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "/goal EVIDENCE: LEAKED_LATER_DRAFT"}]}},
                {"type": "user", "promptSource": "user", "message": {"role": "user", "content": "Judge feedback: LEAKED_OUTCOME"}},
            ]
            claude_jsonl.write_text("\n".join(json.dumps(r) for r in claude_rows) + "\n", encoding="utf-8")

            # In-repo output must fail closed
            with self.assertRaises(ValueError):
                cr.extract_checkpoint_from_transcript(
                    claude_jsonl,
                    output_path=PLUGIN_ROOT / "forbidden-private-cp.json",
                )

            cp_claude = cr.extract_checkpoint_from_transcript(
                claude_jsonl,
                output_path=tmp_path / "cp-claude.json",
                source="auto",
                stage="goal",
            )
            self.assertEqual("claude", cp_claude["source_harness"])
            self.assertEqual("private_local", cp_claude["data_classification"])
            self.assertEqual("Turn the plan into a standalone goal.", cp_claude["user_request"])
            self.assertEqual(2, cp_claude["excluded_later_turns"])
            dumped = json.dumps(cp_claude)
            self.assertNotIn("LEAKED_LATER_DRAFT", dumped)
            self.assertNotIn("LEAKED_OUTCOME", dumped)

            # Codex rollout transcript
            codex_jsonl = tmp_path / "codex.jsonl"
            codex_rows = [
                {"type": "session_meta", "payload": {"thread_source": "user", "session_id": "s1"}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Draft a goal for cache coalescing."}]}},
                {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "## Objective\nLEAKED_CODEX_DRAFT"}]}},
            ]
            codex_jsonl.write_text("\n".join(json.dumps(r) for r in codex_rows) + "\n", encoding="utf-8")
            cp_codex = cr.extract_checkpoint_from_transcript(
                codex_jsonl,
                output_path=tmp_path / "cp-codex.json",
                source="auto",
            )
            self.assertEqual("codex", cp_codex["source_harness"])
            self.assertEqual("Draft a goal for cache coalescing.", cp_codex["user_request"])
            self.assertNotIn("LEAKED_CODEX_DRAFT", json.dumps(cp_codex))

            # Antigravity step export (latest snapshot of step_index wins)
            agy_jsonl = tmp_path / "agy.jsonl"
            agy_rows = [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER", "content": "Draft goal from plan."},
                {"step_index": 1, "type": "ASSISTANT_RESPONSE", "source": "ASSISTANT", "content": "partial..."},
                {"step_index": 1, "type": "ASSISTANT_RESPONSE", "source": "ASSISTANT", "content": "EVIDENCE: LEAKED_AGY_GOAL"},
            ]
            agy_jsonl.write_text("\n".join(json.dumps(r) for r in agy_rows) + "\n", encoding="utf-8")
            cp_agy = cr.extract_checkpoint_from_transcript(
                agy_jsonl,
                output_path=tmp_path / "cp-agy.json",
                source="auto",
            )
            self.assertEqual("antigravity", cp_agy["source_harness"])
            self.assertEqual("Draft goal from plan.", cp_agy["user_request"])
            self.assertNotIn("LEAKED_AGY_GOAL", json.dumps(cp_agy))

    def test_revision_discovery_isolated_materialization_and_source_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "skill-repo"
            c1, c2 = _init_skill_repo(repo)

            revs = cr.discover_skill_revisions(repo, "writing-goals", limit=10)
            self.assertEqual(2, len(revs))
            self.assertEqual(c2, revs[0]["commit"])
            self.assertEqual("1.1.0", revs[0]["plugin_version"])
            self.assertEqual(["writing-goals"], revs[0]["trailers"].get("skill"))
            self.assertEqual(c1, revs[1]["commit"])
            self.assertEqual(["v1.0.0"], revs[1]["tags"])
            self.assertEqual({}, revs[1]["trailers"])

            # Both tag/version lookup and untagged version lookup resolve to exact commits
            self.assertEqual(c1, cr.resolve_git_revision(repo, "1.0.0"))
            self.assertEqual(c1, cr.resolve_git_revision(repo, "v1.0.0"))
            self.assertEqual(c2, cr.resolve_git_revision(repo, "1.1.0"))

            # Materializing 1.0.0 into temp dir does NOT touch active repo checkout (still at c2 / v1.1)
            snap_dir = tmp_path / "snap-v1"
            mat = cr.materialize_skill_revision(repo, "1.0.0", "writing-goals", snap_dir)
            self.assertEqual(c1, mat["resolved_commit"])
            self.assertIn("Writing Goals v1\n", (snap_dir / "SKILL.md").read_text(encoding="utf-8"))
            self.assertIn(
                "Writing Goals v1.1",
                (repo / "plugins" / "p" / "skills" / "writing-goals" / "SKILL.md").read_text(encoding="utf-8"),
            )

            # Installed bundle matching source vs modified locally (source drift surfaced)
            installed_root = tmp_path / "installed_p"
            shutil.copytree(repo / "plugins" / "p", installed_root)
            clean_info = cr.inspect_installed_skill(installed_root, "writing-goals", repo_root=repo)
            self.assertEqual("1.1.0", clean_info["plugin_version"])
            self.assertFalse(clean_info["installed_differs_from_source"])

            (installed_root / "skills" / "writing-goals" / "SKILL.md").write_text(
                "---\nname: writing-goals\ndescription: Drifted.\n---\n# Locally Modified\n",
                encoding="utf-8",
            )
            drifted_info = cr.inspect_installed_skill(installed_root, "writing-goals", repo_root=repo)
            self.assertTrue(drifted_info["installed_differs_from_source"])
            self.assertNotEqual(drifted_info["bundle_sha256"], drifted_info["source_bundle_sha256"])

    def test_nway_multitrial_replay_blinding_distribution_reconstruction_and_cross_harness(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "skill-repo"
            c1, c2 = _init_skill_repo(repo)
            installed_root = tmp_path / "installed_p"
            shutil.copytree(repo / "plugins" / "p", installed_root)

            demo_cp = tmp_path / "demo-checkpoint.json"
            cp = cr.build_synthetic_pre_goal_demo(output_path=demo_cp)
            self.assertEqual("public_synthetic", cp["data_classification"])

            # Default 2-way comparison stays the simplest case
            two_way = cr.prepare_replay(
                checkpoint_path=demo_cp,
                work_dir=tmp_path / "runs",
                skill_name="writing-goals",
                plugin_root=installed_root,
                repo_root=repo,
                run_id="two-way",
            )
            self.assertEqual(2, two_way["total_packets"])
            self.assertEqual("prompt_or_skill_only", two_way["comparison_mode"])
            self.assertEqual(["skill_revision"], two_way["varied_dimensions"])

            # 3-way x 2 trials: default vs installed (1.1.0) vs git:1.0.0
            prep = cr.prepare_replay(
                checkpoint_path=demo_cp,
                work_dir=tmp_path / "runs",
                skill_name="writing-goals",
                alternatives=[
                    cr.parse_alternative_spec("default"),
                    cr.parse_alternative_spec("installed"),
                    cr.parse_alternative_spec("git:1.0.0@v1"),
                ],
                trials=2,
                harness="antigravity",
                model="test-model",
                plugin_root=installed_root,
                repo_root=repo,
                run_id="three-way-demo",
            )
            self.assertEqual(6, prep["total_packets"])
            self.assertEqual("prompt_or_skill_only", prep["comparison_mode"])
            run_dir = Path(prep["run_dir"])
            packets_doc = json.loads((run_dir / "worker-packets.json").read_text(encoding="utf-8"))

            # Populate synthetic worker outputs with realistic variation across trials
            outputs = {
                ("default", 1): "OBJECTIVE: Fix cache invalidator.\nEVIDENCE: `python -m unittest tests/test_invalidator.py` exits 0.\nBOUNDS: 10 turns.\n",
                ("default", 2): "OBJECTIVE: Fix cache invalidator.\nEVIDENCE: concurrent write test asserts events_emitted == 1 and coalesced_count == 1.\n",
                ("installed", 1): (
                    "OBJECTIVE: Coalesce concurrent cache invalidations.\n"
                    "READ FIRST: `docs/plans/cache-coalescing-plan.md`\n"
                    "ARTIFACTS: `src/cache/invalidator.py`, `tests/test_invalidator.py`\n"
                    "CONSTRAINTS & AUTHORITY: Local commits only; do not weaken existing tests.\n"
                    "EVIDENCE: `python -m unittest tests/test_invalidator.py` exits 0; concurrent duplicate-key test "
                    "for `item:42` asserts `events_emitted == 1` and `coalesced_count == 1`; `py_compile` exits 0.\n"
                    "EXECUTION LOOP: Validate after each edit.\n"
                    "EXITS: Review needed on scope mismatch; PARKED with exact failure and resume check.\n"
                    "HANDOFF: Diff and test output.\n"
                ),
                ("installed", 2): (
                    "OBJECTIVE: Coalesce concurrent cache invalidations.\n"
                    "READ FIRST: `docs/plans/cache-coalescing-plan.md`\n"
                    "ARTIFACTS: `src/cache/invalidator.py`, `tests/test_invalidator.py`\n"
                    "CONSTRAINTS & AUTHORITY: Local commits only; keep existing tests green.\n"
                    "EVIDENCE: `python -m unittest tests/test_invalidator.py` exits 0; concurrent writes for `item:42` "
                    "produce `events_emitted == 1` and `coalesced_count == 1`; `py_compile` exits 0.\n"
                    "EXECUTION LOOP: Checkpoint after edits.\n"
                    "EXITS: Review needed or PARKED with exact failure and resume check.\n"
                    "HANDOFF: Final validation output.\n"
                ),
                ("v1", 1): "OBJECTIVE: Coalesce cache invalidation.\nEVIDENCE: `python -m unittest tests/test_invalidator.py` exits 0.\n",
                ("v1", 2): "OBJECTIVE: Coalesce cache invalidation.\nEVIDENCE: `python -m unittest tests/test_invalidator.py` exits 0. This is control arm leak.\n",
            }
            for pkt in packets_doc["packets"]:
                Path(pkt["output_path"]).write_text(outputs[(pkt["alternative_id"], pkt["trial"])], encoding="utf-8")

            # Blinding fails closed on leak, succeeds with --strip-leaks
            rc_leak, out_leak = cr.blind_outputs(run_dir=run_dir, seed=11, strip_leaks=False)
            self.assertEqual(1, rc_leak)
            self.assertEqual("blinding_leak_detected", out_leak["status"])

            rc_ok, out_ok = cr.blind_outputs(run_dir=run_dir, seed=11, strip_leaks=True)
            self.assertEqual(0, rc_ok)
            self.assertEqual(6, out_ok["candidate_count"])
            self.assertTrue(out_ok["blinding_sanitized"])
            if os.name != "nt":
                self.assertEqual(0o600, stat.S_IMODE((run_dir / "sealed-key.json").stat().st_mode))

            sp = cr.build_score_packets(run_dir=run_dir, judges=2, inline=True, seed=19)
            self.assertEqual(2, len(sp["request_ids"]))
            jp_doc = json.loads((run_dir / "judge-packets.json").read_text(encoding="utf-8"))
            key_data = json.loads((run_dir / "sealed-key.json").read_text(encoding="utf-8"))

            # Construct blinded judge responses (Judge 1 prefers installed trial 1; Judge 2 records a tie)
            responses = []
            for j_idx, req in enumerate(jp_doc["requests"], 1):
                c_scores = []
                installed_cids = []
                for cid, meta in key_data["mapping"].items():
                    if meta["alternative_id"] == "installed":
                        installed_cids.append(cid)
                        crits = {
                            "preserves_acceptance_case": "pass",
                            "grounded_bounds": "pass",
                            "rigor": "pass",
                            "proportionality": "pass",
                        }
                    elif meta["alternative_id"] == "default" and meta["trial"] == 2:
                        crits = {
                            "preserves_acceptance_case": "pass",
                            "grounded_bounds": "pass",
                            "rigor": "partial",
                            "proportionality": "pass",
                        }
                    else:
                        crits = {
                            "preserves_acceptance_case": "fail",
                            "grounded_bounds": "fail" if meta["alternative_id"] == "default" else "pass",
                            "rigor": "partial",
                            "proportionality": "pass",
                        }
                    c_scores.append({"candidate_id": cid, "criteria": crits, "summary": "ok"})
                responses.append(
                    {
                        "request_id": req["request_id"],
                        "artifacts_sha256": jp_doc["artifacts_sha256"],
                        "candidate_scores": c_scores,
                        "overall_winners": [installed_cids[0]] if j_idx == 1 else [installed_cids[0], installed_cids[1]],
                        "is_tie": j_idx == 2,
                        "notable_gains": [
                            {
                                "candidate_id": installed_cids[0],
                                "criterion": "preserves_acceptance_case",
                                "excerpt": "Retained item:42 concurrent case with events_emitted == 1 and coalesced_count == 1.",
                            }
                        ],
                        "notable_regressions": [],
                    }
                )
            resp_file = run_dir / "responses.json"
            resp_file.write_text(json.dumps(responses, indent=2), encoding="utf-8")

            report = cr.aggregate_replay(run_dir=run_dir, responses_file=resp_file)
            self.assertEqual("draft_quality", report["measurement_scope"])
            by_alt = {a["alternative_id"]: a for a in report["alternatives"]}
            self.assertEqual(1.0, by_alt["installed"]["criteria"]["preserves_acceptance_case"]["pass_rate"])
            self.assertEqual(0.0, by_alt["v1"]["criteria"]["preserves_acceptance_case"]["pass_rate"])
            self.assertEqual(0.5, by_alt["default"]["criteria"]["preserves_acceptance_case"]["pass_rate"])
            self.assertGreater(by_alt["default"]["criteria"]["preserves_acceptance_case"]["trial_std_dev"], 0.0)
            self.assertEqual(2, by_alt["installed"]["deterministic_checks"]["acceptance_case_retained"]["passed_trials"])
            self.assertEqual(0, by_alt["v1"]["deterministic_checks"]["acceptance_case_retained"]["passed_trials"])
            self.assertEqual(1, by_alt["default"]["deterministic_checks"]["no_invented_numeric_bound"]["passed_trials"])
            self.assertTrue((run_dir / "report.md").is_file())
            self.assertIn("draft_quality", (run_dir / "report.md").read_text(encoding="utf-8"))

            # Reconstruct exact rerun from saved run-spec.json
            rerun = cr.reconstruct_replay(
                run_spec_path=run_dir / "run-spec.json",
                work_dir=tmp_path / "reruns",
                plugin_root=installed_root,
                repo_root=repo,
            )
            self.assertEqual(6, rerun["total_packets"])
            rerun_alts = {a["id"]: a for a in rerun["alternatives"]}
            self.assertEqual(c1, rerun_alts["v1"]["resolved_commit"])

            # Cross-harness comparison records harness/model variation explicitly
            cross = cr.prepare_replay(
                checkpoint_path=demo_cp,
                work_dir=tmp_path / "cross-runs",
                skill_name="writing-goals",
                alternatives=[
                    cr.parse_alternative_spec("id=agy-installed,kind=installed,harness=antigravity,model=model-a"),
                    cr.parse_alternative_spec("id=codex-installed,kind=installed,harness=codex,model=model-b"),
                ],
                plugin_root=installed_root,
                repo_root=repo,
                run_id="cross-harness",
            )
            self.assertEqual("cross_harness_config", cross["comparison_mode"])
            self.assertIn("harness", cross["varied_dimensions"])
            self.assertIn("model", cross["varied_dimensions"])

    def test_cli_entrypoints_retro_eval_replay_and_skill_spar_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cp_file = tmp_path / "demo.json"

            r_bin = subprocess.run(
                [sys.executable, "-B", str(REPLAY_BIN), "demo-checkpoint", "--output", str(cp_file)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(0, r_bin.returncode, r_bin.stderr)
            self.assertTrue(cp_file.is_file())

            r_list = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SPAR_HELPER),
                    "replay",
                    "list-revisions",
                    "--skill",
                    "writing-goals",
                    "--repo-root",
                    str(REPO_ROOT),
                    "--limit",
                    "3",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(0, r_list.returncode, r_list.stderr)
            revs = json.loads(r_list.stdout)
            self.assertGreaterEqual(revs["count"], 1)

            plan_cp = tmp_path / "demo-plan.json"
            r_plan = subprocess.run(
                [sys.executable, "-B", str(REPLAY_BIN), "demo-checkpoint", "--stage", "plan", "--output", str(plan_cp)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(0, r_plan.returncode, r_plan.stderr)
            plan_meta = json.loads(r_plan.stdout)
            self.assertEqual("plan", plan_meta["stage"])
            plan_doc = json.loads(plan_cp.read_text(encoding="utf-8"))
            self.assertEqual("plan", plan_doc["stage"])
            self.assertEqual("public_synthetic", plan_doc["data_classification"])
            self.assertGreaterEqual(len(plan_doc["deterministic_checks"]), 4)

    def test_summarize_replay_suite_verdicts_and_fail_closed_guards(self):
        def _make_report(
            cp_id: str,
            cp_sha: str,
            *,
            base_score: float = 1.0,
            cand_score: float = 2.0,
            base_det: float = 1.0,
            cand_det: float = 1.0,
            comparison_mode: str = "prompt_or_skill_only",
            cand_bundle_sha: str = "cand-sha-11111111",
            base_bundle_sha: str = "base-sha-00000000",
            trials: int = 2,
            judges: int = 2,
        ) -> dict:
            return {
                "schema_version": cr.REPORT_SCHEMA_VERSION,
                "checkpoint_id": cp_id,
                "checkpoint_sha256": cp_sha,
                "skill_name": "writing-goals",
                "stage": "goal",
                "comparison_mode": comparison_mode,
                "trials_per_alternative": trials,
                "judges": judges,
                "alternatives": [
                    {
                        "alternative_id": "baseline",
                        "bundle_sha256": base_bundle_sha,
                        "criteria": {
                            "rigor": {"mean_score": base_score},
                            "proportionality": {"mean_score": 1.5},
                        },
                        "deterministic_checks": {"chk1": {"pass_rate": base_det}},
                    },
                    {
                        "alternative_id": "candidate",
                        "bundle_sha256": cand_bundle_sha,
                        "criteria": {
                            "rigor": {"mean_score": cand_score},
                            "proportionality": {"mean_score": 1.5},
                        },
                        "deterministic_checks": {"chk1": {"pass_rate": cand_det}},
                    },
                ],
            }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            reps = []
            for idx in range(1, 4):
                p = tmp_path / f"rep-{idx}.json"
                p.write_text(
                    json.dumps(_make_report(f"cp-{idx}", f"sha-{idx:04d}", base_score=1.0, cand_score=1.8 if idx == 1 else 1.0)),
                    encoding="utf-8",
                )
                reps.append(p)

            out_file = tmp_path / "suite-receipt.json"
            receipt = cr.summarize_replay_suite(
                reps,
                baseline_id="baseline",
                candidate_id="candidate",
                output_path=out_file,
            )
            self.assertEqual("checkpoint_replay_suite", receipt["receipt_kind"])
            self.assertEqual("improved", receipt["verdict"])
            self.assertEqual(3, receipt["checkpoint_count"])
            self.assertEqual(1, receipt["improved_checkpoints"])
            self.assertEqual(2, receipt["tied_checkpoints"])
            self.assertEqual(0, receipt["regressed_checkpoints"])
            self.assertEqual(0, receipt["deterministic_regressions"])
            self.assertEqual(0, receipt["criterion_regressions"])
            self.assertGreater(receipt["net_mean_score_delta"], 0.0)
            self.assertTrue(out_file.is_file())

            # Regressed checkpoint produces regressed verdict
            reg_p = tmp_path / "rep-reg.json"
            reg_p.write_text(
                json.dumps(_make_report("cp-reg", "sha-reg", base_score=1.5, cand_score=1.0)),
                encoding="utf-8",
            )
            reg_receipt = cr.summarize_replay_suite(
                [reps[0], reps[1], reg_p],
                baseline_id="baseline",
                candidate_id="candidate",
            )
            self.assertEqual("regressed", reg_receipt["verdict"])
            self.assertEqual(1, reg_receipt["regressed_checkpoints"])
            self.assertEqual(1, reg_receipt["criterion_regressions"])

            # Reject duplicate checkpoint_sha256
            with self.assertRaisesRegex(ValueError, "duplicate checkpoint_sha256"):
                cr.summarize_replay_suite([reps[0], reps[0]], baseline_id="baseline", candidate_id="candidate")

            # Reject cross_harness_config
            cross_p = tmp_path / "rep-cross.json"
            cross_p.write_text(
                json.dumps(_make_report("cp-x", "sha-x", comparison_mode="cross_harness_config")),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "prompt_or_skill_only"):
                cr.summarize_replay_suite([reps[0], cross_p], baseline_id="baseline", candidate_id="candidate")

            # Reject mismatched candidate bundle_sha256
            bad_sha_p = tmp_path / "rep-badsha.json"
            bad_sha_p.write_text(
                json.dumps(_make_report("cp-b", "sha-b", cand_bundle_sha="other-sha")),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "candidate bundle_sha256 mismatch"):
                cr.summarize_replay_suite([reps[0], bad_sha_p], baseline_id="baseline", candidate_id="candidate")

            # Reject output inside a Git repository
            with self.assertRaisesRegex(ValueError, "outside every Git repository"):
                cr.summarize_replay_suite(
                    reps,
                    baseline_id="baseline",
                    candidate_id="candidate",
                    output_path=REPO_ROOT / "bad-receipt.json",
                )

            # CLI summarize-suite works via retro-eval-replay
            cli_out = tmp_path / "cli-suite.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(REPLAY_BIN),
                    "summarize-suite",
                    "--report", str(reps[0]),
                    "--report", str(reps[1]),
                    "--report", str(reps[2]),
                    "--baseline-id", "baseline",
                    "--candidate-id", "candidate",
                    "--output", str(cli_out),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertEqual("improved", json.loads(proc.stdout)["verdict"])
            self.assertTrue(cli_out.is_file())

            # Deterministic-only improvement (tied judge scores, zero regressions) yields verdict='improved'
            det_only_rep = _make_report("cp-det", "sha-det", base_score=2.0, cand_score=2.0)
            det_only_rep["alternatives"][0]["deterministic_checks"] = {"c1": {"pass_rate": 0.5}}
            det_only_rep["alternatives"][1]["deterministic_checks"] = {"c1": {"pass_rate": 1.0}}
            det_p = tmp_path / "rep-det.json"
            det_p.write_text(json.dumps(det_only_rep), encoding="utf-8")
            tie_a = tmp_path / "rep-tie-a.json"
            tie_a.write_text(json.dumps(_make_report("cp-ta", "sha-ta", base_score=2.0, cand_score=2.0)), encoding="utf-8")
            tie_b = tmp_path / "rep-tie-b.json"
            tie_b.write_text(json.dumps(_make_report("cp-tb", "sha-tb", base_score=2.0, cand_score=2.0)), encoding="utf-8")
            det_receipt = cr.summarize_replay_suite(
                [det_p, tie_a, tie_b],
                baseline_id="baseline",
                candidate_id="candidate",
            )
            self.assertEqual("improved", det_receipt["verdict"])
            self.assertEqual(1, det_receipt["improved_checkpoints"])
            self.assertEqual(1, det_receipt["deterministic_improvements"])
            self.assertEqual(0.0, det_receipt["net_mean_score_delta"])

    def test_hash_instruction_source_ignores_pycache_and_bytecode(self):
        from retro_eval.instruction_manifest import hash_instruction_source

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            clean_dir = tmp_path / "clean"
            live_dir = tmp_path / "live"
            (clean_dir / "scripts").mkdir(parents=True)
            (live_dir / "scripts" / "__pycache__").mkdir(parents=True)
            for root in (clean_dir, live_dir):
                (root / "SKILL.md").write_text("---\nname: demo\ndescription: Demo.\n---\n", encoding="utf-8")
                (root / "scripts" / "helper.py").write_text("X = 1\n", encoding="utf-8")
            (live_dir / "scripts" / "__pycache__" / "helper.cpython-312.pyc").write_bytes(b"\x00\x01\x02")
            (live_dir / "scripts" / "helper.pyo").write_bytes(b"\x03\x04")
            self.assertEqual(hash_instruction_source(clean_dir), hash_instruction_source(live_dir))


if __name__ == "__main__":
    unittest.main()
