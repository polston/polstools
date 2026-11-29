"""Tests for the canonical cross-harness sparring-skills meta-skill."""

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
SKILL_ROOT = PLUGIN_ROOT / "skills" / "sparring-skills"
HELPER = SKILL_ROOT / "scripts" / "skill_spar.py"


def _run_helper(*args, cwd=None):
    return subprocess.run(
        [sys.executable, "-B", str(HELPER), *args],
        cwd=cwd or PLUGIN_ROOT,
        text=True,
        capture_output=True,
    )


class SparringSkillsTests(unittest.TestCase):
    def test_self_check_passes_in_source_and_relocated_copy(self):
        r1 = _run_helper("self-check")
        self.assertEqual(0, r1.returncode, r1.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            relocated = Path(tmp) / "relocated_p"
            shutil.copytree(PLUGIN_ROOT, relocated)
            rel_helper = relocated / "skills" / "sparring-skills" / "scripts" / "skill_spar.py"
            r2 = subprocess.run(
                [sys.executable, "-B", str(rel_helper), "self-check"],
                cwd=relocated,
                text=True,
                capture_output=True,
            )
            self.assertEqual(0, r2.returncode, r2.stderr)

    def test_init_refuses_in_repo_work_dir_and_emits_isolated_packets(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            brief = tmp_path / "brief.md"
            brief.write_text("Build a bounded parser utility.\n", encoding="utf-8")

            # In-repo refusal (exit 2)
            bad = _run_helper(
                "init",
                "--work-dir", str(PLUGIN_ROOT / "tmp_forbidden"),
                "--stage", "plan",
                "--skill-dir", str(PLUGIN_ROOT / "skills" / "writing-plans"),
                "--brief", str(brief),
                "--harness", "antigravity",
            )
            self.assertEqual(2, bad.returncode)

            # Symlink pointing into repo -> refused (exit 2)
            link = tmp_path / "repo_link"
            os.symlink(PLUGIN_ROOT, link)
            bad_link = _run_helper(
                "init",
                "--work-dir", str(link / "tmp_forbidden"),
                "--stage", "plan",
                "--skill-dir", str(PLUGIN_ROOT / "skills" / "writing-plans"),
                "--brief", str(brief),
                "--harness", "antigravity",
            )
            self.assertEqual(2, bad_link.returncode)

            # Valid external work dir
            work = tmp_path / "spar_run"
            ok = _run_helper(
                "init",
                "--work-dir", str(work),
                "--stage", "plan",
                "--skill-dir", str(PLUGIN_ROOT / "skills" / "writing-plans"),
                "--brief", str(brief),
                "--harness", "antigravity",
                "--round-id", "plan-r1",
            )
            self.assertEqual(0, ok.returncode, ok.stderr)
            packet = json.loads(ok.stdout)
            self.assertEqual("plan-r1", packet["round_id"])
            self.assertIn("Do NOT read or follow the candidate skill", packet["control_prompt"])
            self.assertIn("Read and follow the candidate skill", packet["treatment_prompt"])

    def test_anonymize_leak_detection_permissions_and_unblind_tamper_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            brief = tmp_path / "brief.md"
            brief.write_text("Design a compact parser.\n", encoding="utf-8")
            work = tmp_path / "spar"
            init_r = _run_helper(
                "init",
                "--work-dir", str(work),
                "--stage", "plan",
                "--skill-dir", str(PLUGIN_ROOT / "skills" / "writing-plans"),
                "--brief", str(brief),
                "--harness", "codex",
                "--round-id", "r1",
            )
            self.assertEqual(0, init_r.returncode, init_r.stderr)
            round_dir = work / "r1"
            ctrl = round_dir / "control.md"
            treat = round_dir / "treatment.md"

            # Blinding leak fails closed (exit 1)
            ctrl.write_text("This is the control arm output.\n", encoding="utf-8")
            treat.write_text("# Clean Plan\nStep 1: verify parser.\n", encoding="utf-8")
            leaked = _run_helper(
                "anonymize",
                "--round-dir", str(round_dir),
                "--control-file", str(ctrl),
                "--treatment-file", str(treat),
                "--seed", "7",
            )
            self.assertEqual(1, leaked.returncode)
            self.assertEqual("blinding_leak_detected", json.loads(leaked.stdout)["status"])

            # --strip-leaks succeeds and sets blinding_sanitized=True + 0o600 key perms
            stripped = _run_helper(
                "anonymize",
                "--round-dir", str(round_dir),
                "--control-file", str(ctrl),
                "--treatment-file", str(treat),
                "--seed", "7",
                "--strip-leaks",
            )
            self.assertEqual(0, stripped.returncode, stripped.stderr)
            anon_out = json.loads(stripped.stdout)
            self.assertTrue(anon_out["blinding_sanitized"])
            if os.name != "nt":
                key_mode = stat.S_IMODE((round_dir / "sealed-key.json").stat().st_mode)
                self.assertEqual(0o600, key_mode)

            # Judge packets (default 2 judges)
            jp = _run_helper("judge-packet", "--round-dir", str(round_dir))
            self.assertEqual(0, jp.returncode, jp.stderr)
            jp_data = json.loads((round_dir / "judge-packets.json").read_text(encoding="utf-8"))
            self.assertEqual(2, len(jp_data["requests"]))

            # Tampered artifacts_sha256 -> exit 2
            bad_resp = round_dir / "bad_responses.json"
            bad_resp.write_text(json.dumps([
                {
                    "request_id": req["request_id"],
                    "artifacts_sha256": "0" * 64,
                    "axis_a_winner": "X",
                    "axis_b_winner": "X",
                    "overall_winner": "X",
                    "candidate_x_defects": [],
                    "candidate_y_defects": [],
                    "concrete_skill_gaps": [],
                    "unchecked": [],
                }
                for req in jp_data["requests"]
            ]), encoding="utf-8")
            tampered = _run_helper("unblind-score", "--round-dir", str(round_dir), "--responses-file", str(bad_resp))
            self.assertEqual(2, tampered.returncode)

            # Split verdict surfaced explicitly
            split_resp = round_dir / "split_responses.json"
            split_resp.write_text(json.dumps([
                {
                    "request_id": jp_data["requests"][0]["request_id"],
                    "artifacts_sha256": jp_data["artifacts_sha256"],
                    "axis_a_winner": "X",
                    "axis_b_winner": "Y",
                    "overall_winner": "X",
                    "candidate_x_defects": [],
                    "candidate_y_defects": [],
                    "concrete_skill_gaps": ["tighten check"],
                    "unchecked": [],
                },
                {
                    "request_id": jp_data["requests"][1]["request_id"],
                    "artifacts_sha256": jp_data["artifacts_sha256"],
                    "axis_a_winner": "Y",
                    "axis_b_winner": "Y",
                    "overall_winner": "Y",
                    "candidate_x_defects": [],
                    "candidate_y_defects": [],
                    "concrete_skill_gaps": [],
                    "unchecked": [],
                },
            ]), encoding="utf-8")
            scored = _run_helper("unblind-score", "--round-dir", str(round_dir), "--responses-file", str(split_resp))
            self.assertEqual(0, scored.returncode, scored.stderr)
            verdict = json.loads(scored.stdout)
            self.assertTrue(verdict["contested"])
            self.assertEqual("tie", verdict["consensus_winner"])

    def test_edit_gate_enforces_byte_cap_delete_first_diff_regression_and_privacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            before = tmp_path / "before"
            after = tmp_path / "after"
            before.mkdir()
            after.mkdir()
            base_text = "---\nname: demo-skill\ndescription: Demo skill.\n---\n# Demo\nRule one.\n"
            (before / "SKILL.md").write_text(base_text, encoding="utf-8")
            (after / "SKILL.md").write_text(base_text + "Rule two for general validation.\n", encoding="utf-8")

            # Net growth without --tightened-clause or --regression-test -> exit 1
            r_unbacked = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(after),
                "--rationale", "General validation rule.",
            )
            self.assertEqual(1, r_unbacked.returncode)
            v1 = json.loads(r_unbacked.stdout)["violations"]
            self.assertTrue(any("--tightened-clause" in v for v in v1))
            self.assertTrue(any("--regression-test" in v for v in v1))

            # Growth WITH tightened clause + diff-verified regression test -> exit 0
            good_diff = tmp_path / "good.diff"
            good_diff.write_text(
                "diff --git a/plugins/p/tests/test_demo.py b/plugins/p/tests/test_demo.py\n"
                "+++ b/plugins/p/tests/test_demo.py\n"
                "+def test_rule_two(): pass\n"
                "+++ b/plugins/p/skills/demo/SKILL.md\n"
                "+Rule two for general validation.\n",
                encoding="utf-8",
            )
            r_ok = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(after),
                "--diff-file", str(good_diff),
                "--tightened-clause", "Compressed redundant intro clause.",
                "--regression-test", "plugins/p/tests/test_demo.py",
                "--rationale", "General validation rule.",
            )
            self.assertEqual(0, r_ok.returncode, r_ok.stdout + r_ok.stderr)

            # Reject private home path & dated war story in diff -> exit 1
            bad_diff = tmp_path / "bad.diff"
            sample_home = "/" + "Users" + "/example/work"
            bad_diff.write_text(
                "+++ b/plugins/p/tests/test_demo.py\n"
                "+++ b/plugins/p/skills/demo/SKILL.md\n"
                f"+Incident on 2026-11-26 in {sample_home}.\n",
                encoding="utf-8",
            )
            r_priv = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(after),
                "--diff-file", str(bad_diff),
                "--tightened-clause", "Tightened.",
                "--regression-test", "plugins/p/tests/test_demo.py",
                "--rationale", "General rule.",
            )
            self.assertEqual(1, r_priv.returncode)

            # Reject byte-cap overflow -> exit 1
            (after / "SKILL.md").write_text(base_text + ("x" * 9000) + "\n", encoding="utf-8")
            r_cap = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(after),
                "--diff-file", str(good_diff),
                "--tightened-clause", "Tightened.",
                "--regression-test", "plugins/p/tests/test_demo.py",
                "--rationale", "General rule.",
                "--max-bytes", "8192",
            )
            self.assertEqual(1, r_cap.returncode)
            self.assertTrue(any("exceeds max_skill_bytes" in v for v in json.loads(r_cap.stdout)["violations"]))

    def test_chain_advance_records_sha256_and_emits_pilot_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            work = tmp_path / "chain"
            art = tmp_path / "winning-plan.md"
            art.write_text("# Winning Plan\n1. Ship clean code.\n", encoding="utf-8")

            r1 = _run_helper(
                "chain-advance",
                "--work-dir", str(work),
                "--stage", "plan",
                "--next-stage", "goal",
                "--selected-arm", "treatment",
                "--promoted-artifact", str(art),
            )
            self.assertEqual(0, r1.returncode, r1.stderr)
            r2 = _run_helper(
                "chain-advance",
                "--work-dir", str(work),
                "--stage", "execute",
                "--next-stage", "pilot-handoff",
                "--selected-arm", "synthesized",
                "--promoted-artifact", str(art),
                "--proposal-id", "sparring-demo-v1",
            )
            self.assertEqual(0, r2.returncode, r2.stderr)
            out = json.loads(r2.stdout)
            draft = json.loads(Path(out["pilot_draft"]).read_text(encoding="utf-8"))
            self.assertEqual("sparring-demo-v1", draft["proposal_identity"])
            self.assertEqual("insufficient_evidence", draft["initial_disposition"])

    def _init_temp_git_repo(self, repo_dir: Path, *, commit: bool = True, branch: str = "main") -> dict:
        repo_dir.mkdir(parents=True, exist_ok=True)
        env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": str(repo_dir.parent),
        }
        email = "tester" + chr(64) + "example.invalid"
        subprocess.run(["git", "-C", str(repo_dir), "init", "-q", "-b", branch], env=env, check=True)
        if commit:
            (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], env=env, check=True)
            subprocess.run(
                ["git", "-C", str(repo_dir), "-c", "user.name=tester", "-c", f"user.email={email}",
                 "commit", "-q", "-m", "initial"],
                env=env,
                check=True,
            )
        return env

    def test_resolve_defaults_routes_precedence_and_git_edge_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            env = self._init_temp_git_repo(repo)
            email = "tester" + chr(64) + "example.invalid"

            # 1. Clean main + untracked docs/plans note -> zero context -> exit 1 (needs_clarification)
            (repo / "docs" / "plans").mkdir(parents=True)
            (repo / "docs" / "plans" / "old-plan.md").write_text("# Old untracked plan\n", encoding="utf-8")
            r_none = _run_helper("resolve-defaults", "--workspace-dir", str(repo))
            self.assertEqual(1, r_none.returncode, r_none.stderr)
            d_none = json.loads(r_none.stdout)
            self.assertEqual("needs_clarification", d_none["status"])
            self.assertEqual(1, d_none["max_clarifying_questions"])

            # 2. Clean main + --task-summary -> default chain (writing-plans -> writing-goals)
            r_chain = _run_helper(
                "resolve-defaults", "--workspace-dir", str(repo), "--task-summary", "Refactor parser"
            )
            self.assertEqual(0, r_chain.returncode, r_chain.stderr)
            d_chain = json.loads(r_chain.stdout)
            self.assertEqual("no_plan_yet_default_chain", d_chain["route"])
            self.assertEqual("chain", d_chain["mode"])
            self.assertEqual(["writing-plans", "writing-goals"], [s["skill"] for s in d_chain["steps"]])
            self.assertTrue(d_chain["approval_boundary"]["single_consolidated_prompt"])
            self.assertEqual("pause_for_selection", d_chain["contested_chain_policy"])

            # 3. Inline conversation plan (--has-plan) -> writing-goals
            r_has_plan = _run_helper("resolve-defaults", "--workspace-dir", str(repo), "--has-plan")
            self.assertEqual(0, r_has_plan.returncode, r_has_plan.stderr)
            d_has_plan = json.loads(r_has_plan.stdout)
            self.assertEqual("existing_plan_in_context", d_has_plan["route"])
            self.assertEqual(["writing-goals"], [s["skill"] for s in d_has_plan["steps"]])

            # 4. --plan-file on disk -> writing-goals; missing --plan-file -> exit 2
            pf = tmp_path / "active-plan.md"
            pf.write_text("# Active Plan\n", encoding="utf-8")
            r_pf = _run_helper("resolve-defaults", "--plan-file", str(pf))
            self.assertEqual(0, r_pf.returncode, r_pf.stderr)
            self.assertEqual("existing_plan_in_context", json.loads(r_pf.stdout)["route"])
            r_pf_bad = _run_helper("resolve-defaults", "--plan-file", str(tmp_path / "missing.md"))
            self.assertEqual(2, r_pf_bad.returncode)

            # 5. Tracked modified plan file -> existing_plan_in_context
            tracked_plan = repo / "docs" / "active-plan.md"
            tracked_plan.write_text("# Plan v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "docs/active-plan.md"], env=env, check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=tester", "-c", f"user.email={email}",
                 "commit", "-q", "-m", "add plan"],
                env=env,
                check=True,
            )
            tracked_plan.write_text("# Plan v2\n", encoding="utf-8")
            r_tp = _run_helper("resolve-defaults", "--workspace-dir", str(repo))
            self.assertEqual(0, r_tp.returncode, r_tp.stderr)
            self.assertEqual("existing_plan_in_context", json.loads(r_tp.stdout)["route"])

            # 6. Deleted tracked plan file is excluded by --diff-filter=ACMR (no false match)
            tracked_plan.unlink()
            r_del = _run_helper("resolve-defaults", "--workspace-dir", str(repo))
            self.assertEqual(1, r_del.returncode, r_del.stderr)
            subprocess.run(["git", "-C", str(repo), "checkout", "--", "docs/active-plan.md"], env=env, check=True)

            # 7. Target skill & recursive_guard & missing skill (exit 2)
            r_self = _run_helper("resolve-defaults", "--target-skill", "sparring-skills")
            self.assertEqual(0, r_self.returncode, r_self.stderr)
            d_self = json.loads(r_self.stdout)
            self.assertEqual("target_skill_in_context", d_self["route"])
            self.assertTrue(d_self["recursive_guard"])
            self.assertEqual("skill", d_self["steps"][0]["stage"])

            r_rev = _run_helper("resolve-defaults", "--target-skill", "adequacy-review")
            self.assertEqual(0, r_rev.returncode, r_rev.stderr)
            self.assertEqual("review", json.loads(r_rev.stdout)["steps"][0]["stage"])

            r_missing = _run_helper("resolve-defaults", "--target-skill", "no-such-skill")
            self.assertEqual(2, r_missing.returncode)

            # 8. Single vs multiple tracked modified skills in workspace
            s1 = repo / "plugins" / "p" / "skills" / "robust-over-simple" / "SKILL.md"
            s2 = repo / "plugins" / "p" / "skills" / "adequacy-review" / "SKILL.md"
            s1.parent.mkdir(parents=True)
            s2.parent.mkdir(parents=True)
            s1.write_text("v1\n", encoding="utf-8")
            s2.write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=tester", "-c", f"user.email={email}",
                 "commit", "-q", "-m", "add skills"],
                env=env,
                check=True,
            )
            s1.write_text("v2\n", encoding="utf-8")
            r_one_sk = _run_helper("resolve-defaults", "--workspace-dir", str(repo))
            self.assertEqual(0, r_one_sk.returncode, r_one_sk.stderr)
            d_one_sk = json.loads(r_one_sk.stdout)
            self.assertEqual("target_skill_in_context", d_one_sk["route"])
            self.assertEqual("robust-over-simple", d_one_sk["steps"][0]["skill"])

            s2.write_text("v2\n", encoding="utf-8")
            r_two_sk = _run_helper("resolve-defaults", "--workspace-dir", str(repo))
            self.assertEqual(1, r_two_sk.returncode, r_two_sk.stderr)
            self.assertEqual("ambiguous_target_skills", json.loads(r_two_sk.stdout)["route"])

            # 9. Unborn HEAD repo with staged file degrades gracefully without exit 128 crash
            unborn = tmp_path / "unborn"
            u_env = self._init_temp_git_repo(unborn, commit=False, branch="feat-new")
            (unborn / "app.py").write_text("print(1)\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(unborn), "add", "app.py"], env=u_env, check=True)
            r_unborn = _run_helper("resolve-defaults", "--workspace-dir", str(unborn))
            self.assertEqual(0, r_unborn.returncode, r_unborn.stderr)
            self.assertEqual("no_plan_yet_default_chain", json.loads(r_unborn.stdout)["route"])

    def test_edit_gate_per_markdown_cap_scripts_exclusion_and_aux_privacy_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            before = tmp_path / "before"
            after = tmp_path / "after"
            (before / "scripts").mkdir(parents=True)
            (after / "scripts" / "__pycache__").mkdir(parents=True)
            (after / "references").mkdir(parents=True)
            base_text = "---\nname: demo-skill\ndescription: Demo.\n---\n# Demo\nOld verbose line.\n"
            (before / "SKILL.md").write_text(base_text, encoding="utf-8")
            (after / "SKILL.md").write_text("---\nname: demo-skill\ndescription: Demo.\n---\n# Demo\nShort.\n", encoding="utf-8")
            (after / "scripts" / "tool.py").write_text("# " + ("a" * 20000) + "\n", encoding="utf-8")
            (after / "scripts" / "__pycache__" / "tool.pyc").write_bytes(b"\x00" * 20000)

            r_ok = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(after),
                "--rationale", "General tightening.",
            )
            self.assertEqual(0, r_ok.returncode, r_ok.stdout + r_ok.stderr)
            receipt = json.loads(r_ok.stdout)
            self.assertLessEqual(receipt["max_markdown_file_bytes"], 8192)

            # Auxiliary markdown privacy leak caught even when --diff-file is omitted
            sample_home = "/" + "Users" + "/example/work"
            (after / "references" / "adapter.md").write_text(f"# Adapter\nPath: {sample_home}\n", encoding="utf-8")
            r_priv = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(after),
                "--rationale", "General rule.",
            )
            self.assertEqual(1, r_priv.returncode)
            self.assertTrue(any("private pattern" in v for v in json.loads(r_priv.stdout)["violations"]))

            # Oversized auxiliary markdown (>8192 B) rejected
            (after / "references" / "adapter.md").write_text("x" * 9000 + "\n", encoding="utf-8")
            r_big = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(after),
                "--rationale", "General rule.",
            )
            self.assertEqual(1, r_big.returncode)
            self.assertTrue(any("auxiliary markdown" in v for v in json.loads(r_big.stdout)["violations"]))

    def test_blinded_subdir_isolation_compact_judge_packets_and_skill_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            brief = tmp_path / "brief.md"
            brief.write_text("Evaluate skill clarity.\n", encoding="utf-8")
            work = tmp_path / "spar"
            r_init = _run_helper(
                "init",
                "--work-dir", str(work),
                "--stage", "skill",
                "--skill-dir", str(PLUGIN_ROOT / "skills" / "robust-over-simple"),
                "--brief", str(brief),
                "--harness", "antigravity",
                "--round-id", "skill-r1",
            )
            self.assertEqual(0, r_init.returncode, r_init.stderr)
            round_dir = work / "skill-r1"
            ctrl = round_dir / "control.md"
            treat = round_dir / "treatment.md"
            ctrl.write_text("# Control\n" + ("word " * 4000) + "\n", encoding="utf-8")
            treat.write_text("# Treatment\n" + ("word " * 4000) + "\n", encoding="utf-8")

            r_anon = _run_helper(
                "anonymize",
                "--round-dir", str(round_dir),
                "--control-file", str(ctrl),
                "--treatment-file", str(treat),
                "--seed", "3",
            )
            self.assertEqual(0, r_anon.returncode, r_anon.stderr)
            self.assertTrue((round_dir / "blinded" / "candidate-X.md").is_file())
            self.assertTrue((round_dir / "blinded" / "candidate-Y.md").is_file())
            self.assertFalse((round_dir / "blinded" / "sealed-key.json").exists())

            r_jp = _run_helper("judge-packet", "--round-dir", str(round_dir))
            self.assertEqual(0, r_jp.returncode, r_jp.stderr)
            jp_text = (round_dir / "judge-packets.json").read_text(encoding="utf-8")
            # Compact path-referenced packets stay small even for 20 KB+ candidate artifacts
            self.assertLess(len(jp_text), 12000)
            self.assertIn("blinded", jp_text)

    def test_context_files_chaining_isolation_dedup_security_and_inline(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            brief = tmp_path / "brief.md"
            brief.write_text("Draft goal contract for promoted plan.\n", encoding="utf-8")
            promoted = tmp_path / "promoted-plan.md"
            promoted.write_text("# Promoted Plan\nContains arm terminology like control arm.\n", encoding="utf-8")
            reserved_src = tmp_path / "treatment.md"
            reserved_src.write_text("# Shared Spec\nShould get a neutral filename.\n", encoding="utf-8")
            collide_dir = tmp_path / "other"
            collide_dir.mkdir()
            collide_plan = collide_dir / "promoted-plan.md"
            collide_plan.write_text("# Distinct Second Plan\nDifferent content.\n", encoding="utf-8")
            work = tmp_path / "spar"

            # 1. init with repeatable --context-file (including duplicate path + reserved name + colliding name)
            r_init = _run_helper(
                "init",
                "--work-dir", str(work),
                "--stage", "goal",
                "--skill-dir", str(PLUGIN_ROOT / "skills" / "writing-goals"),
                "--brief", str(brief),
                "--harness", "codex",
                "--round-id", "g1",
                "--context-file", str(promoted),
                "--context-file", str(promoted),
                "--context-file", str(reserved_src),
                "--context-file", str(collide_plan),
            )
            self.assertEqual(0, r_init.returncode, r_init.stderr)
            init_data = json.loads(r_init.stdout)
            names = [r["name"] for r in init_data["context_files"]]
            self.assertEqual(["promoted-plan.md", "context-1.md", "02-promoted-plan.md"], names)
            self.assertIn("CONTEXT_FILES:", init_data["control_prompt"])
            self.assertNotIn("treatment.md", "\n".join(names))

            round_dir = work / "g1"
            ctrl = round_dir / "control.md"
            treat = round_dir / "treatment.md"
            ctrl.write_text("# Goal A\nStep 1.\n", encoding="utf-8")
            treat.write_text("# Goal B\nStep 1 and verify.\n", encoding="utf-8")

            # 2. anonymize auto-inherits context_files, deduplicates repeated --context-file,
            #    does NOT leak-scan shared context files, clears stale blinded/context/ files,
            #    and binds context SHA-256s into artifacts_sha256.
            stale_dir = round_dir / "blinded" / "context"
            stale_dir.mkdir(parents=True)
            stale_file = stale_dir / "stale-old.md"
            stale_file.write_text("stale\n", encoding="utf-8")

            r_anon = _run_helper(
                "anonymize",
                "--round-dir", str(round_dir),
                "--control-file", str(ctrl),
                "--treatment-file", str(treat),
                "--seed", "9",
                "--context-file", str(promoted),
            )
            self.assertEqual(0, r_anon.returncode, r_anon.stderr)
            anon_data = json.loads(r_anon.stdout)
            self.assertFalse(stale_file.exists())
            self.assertEqual(3, len(anon_data["context_files"]))
            self.assertTrue((round_dir / "blinded" / "context" / "promoted-plan.md").is_file())
            self.assertTrue((round_dir / "blinded" / "context" / "context-1.md").is_file())
            self.assertTrue((round_dir / "blinded" / "context" / "02-promoted-plan.md").is_file())
            self.assertFalse((round_dir / "blinded" / "sealed-key.json").exists())

            # 3. judge-packet compact mode lists all blinded files + accepts late --context-file without mutating sealed-key.json
            late_ctx = tmp_path / "late-notes.md"
            late_ctx.write_text("# Late Notes\nExtra read-only ref.\n", encoding="utf-8")
            key_before = (round_dir / "sealed-key.json").read_text(encoding="utf-8")
            r_jp = _run_helper("judge-packet", "--round-dir", str(round_dir), "--context-file", str(late_ctx))
            self.assertEqual(0, r_jp.returncode, r_jp.stderr)
            self.assertEqual(key_before, (round_dir / "sealed-key.json").read_text(encoding="utf-8"))
            jp_text = (round_dir / "judge-packets.json").read_text(encoding="utf-8")
            self.assertLess(len(jp_text), 12000)
            self.assertIn("Read ONLY these listed files", jp_text)
            self.assertIn("promoted-plan.md", jp_text)
            self.assertIn("late-notes.md", jp_text)
            self.assertNotIn("treatment.md", jp_text)

            # 4. --inline embeds === CONTEXT: ... === cleanly
            r_inline = _run_helper("judge-packet", "--round-dir", str(round_dir), "--inline")
            self.assertEqual(0, r_inline.returncode, r_inline.stderr)
            jp_inline = (round_dir / "judge-packets.json").read_text(encoding="utf-8")
            self.assertIn("=== CONTEXT: promoted-plan.md ===", jp_inline)

            # 5. Tampering with a blinded/context file fails closed with exit 2
            (round_dir / "blinded" / "context" / "promoted-plan.md").write_text("tampered\n", encoding="utf-8")
            r_tamper = _run_helper("judge-packet", "--round-dir", str(round_dir))
            self.assertEqual(2, r_tamper.returncode)

            # 6. Security rejections: sealed-key.json (raw basename, symlink target, round sealed-key), non-UTF-8, missing, directory
            ext_key = tmp_path / "sealed-key.json"
            ext_key.write_text("{}\n", encoding="utf-8")
            symlink_to_key = tmp_path / "innocent-link.md"
            os.symlink(ext_key, symlink_to_key)
            bad_utf8 = tmp_path / "binary.md"
            bad_utf8.write_bytes(b"\xff\xfe\x00\x80")
            for bad_arg in (ext_key, symlink_to_key, round_dir / "sealed-key.json", bad_utf8, tmp_path / "absent.md", tmp_path):
                r_bad = _run_helper(
                    "init",
                    "--work-dir", str(work),
                    "--stage", "goal",
                    "--skill-dir", str(PLUGIN_ROOT / "skills" / "writing-goals"),
                    "--brief", str(brief),
                    "--harness", "codex",
                    "--round-id", "g-bad",
                    "--context-file", str(bad_arg),
                )
                self.assertEqual(2, r_bad.returncode, f"expected exit 2 for {bad_arg}")

    def test_unblind_score_verdict_truth_table_and_axis_divergence(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            brief = tmp_path / "brief.md"
            brief.write_text("Compare artifacts.\n", encoding="utf-8")
            work = tmp_path / "spar"
            r_init = _run_helper(
                "init", "--work-dir", str(work), "--stage", "plan",
                "--skill-dir", str(PLUGIN_ROOT / "skills" / "writing-plans"),
                "--brief", str(brief), "--harness", "codex", "--round-id", "r1",
            )
            self.assertEqual(0, r_init.returncode, r_init.stderr)
            round_dir = work / "r1"
            ctrl = round_dir / "control.md"
            treat = round_dir / "treatment.md"
            ctrl.write_text("# C\nControl.\n", encoding="utf-8")
            treat.write_text("# T\nTreatment.\n", encoding="utf-8")
            self.assertEqual(
                0,
                _run_helper(
                    "anonymize", "--round-dir", str(round_dir),
                    "--control-file", str(ctrl), "--treatment-file", str(treat), "--seed", "7",
                ).returncode,
            )
            key = json.loads((round_dir / "sealed-key.json").read_text(encoding="utf-8"))
            inv = {v: k for k, v in key["mapping"].items()}
            c_lbl, t_lbl = inv["control"], inv["treatment"]

            def _score(judge_votes):
                self.assertEqual(
                    0,
                    _run_helper("judge-packet", "--round-dir", str(round_dir), "--judges", str(len(judge_votes))).returncode,
                )
                jp = json.loads((round_dir / "judge-packets.json").read_text(encoding="utf-8"))
                payload = [
                    {
                        "request_id": req["request_id"],
                        "artifacts_sha256": jp["artifacts_sha256"],
                        "axis_a_winner": aa,
                        "axis_b_winner": ab,
                        "overall_winner": ov,
                        "candidate_x_defects": [],
                        "candidate_y_defects": [],
                        "concrete_skill_gaps": [],
                        "unchecked": [],
                    }
                    for req, (aa, ab, ov) in zip(jp["requests"], judge_votes)
                ]
                rf = round_dir / "resp.json"
                rf.write_text(json.dumps(payload), encoding="utf-8")
                res = _run_helper("unblind-score", "--round-dir", str(round_dir), "--responses-file", str(rf))
                self.assertEqual(0, res.returncode, res.stderr)
                return json.loads(res.stdout)

            # 1. Unanimous treatment win, agreeing axes
            v1 = _score([(t_lbl, t_lbl, t_lbl), (t_lbl, t_lbl, t_lbl)])
            self.assertEqual(("treatment", False, None, False), (v1["consensus_winner"], v1["contested"], v1["contested_reason"], v1["axis_divergence"]))

            # 2. Unanimous treatment win with opposing axis consensus
            v2 = _score([(t_lbl, c_lbl, t_lbl), (t_lbl, c_lbl, t_lbl)])
            self.assertEqual(("treatment", False, None, True), (v2["consensus_winner"], v2["contested"], v2["contested_reason"], v2["axis_divergence"]))

            # 3. Unanimous tie with opposing axes -> contested=True, unanimous_tie
            v3 = _score([(t_lbl, c_lbl, "tie"), (t_lbl, c_lbl, "tie")])
            self.assertEqual(("tie", True, "unanimous_tie", True), (v3["consensus_winner"], v3["contested"], v3["contested_reason"], v3["axis_divergence"]))

            # 4. Mixed win + tie -> contested=True, mixed_tie_and_arm_votes
            v4 = _score([(t_lbl, t_lbl, t_lbl), (t_lbl, c_lbl, "tie")])
            self.assertEqual(("treatment", True, "mixed_tie_and_arm_votes", False), (v4["consensus_winner"], v4["contested"], v4["contested_reason"], v4["axis_divergence"]))

            # 5. 3-way split (control, treatment, tie) -> split_overall_votes takes precedence
            v5 = _score([(c_lbl, c_lbl, c_lbl), (t_lbl, t_lbl, t_lbl), (t_lbl, c_lbl, "tie")])
            self.assertEqual(("tie", True, "split_overall_votes", True), (v5["consensus_winner"], v5["contested"], v5["contested_reason"], v5["axis_divergence"]))

    def test_codex_adapter_transport_hygiene_and_cli_help_discoverability(self):
        codex_md = (SKILL_ROOT / "references" / "codex.md").read_text(encoding="utf-8")
        self.assertIn("wait_agent", codex_md)
        self.assertIn("60000", codex_md)
        self.assertIn("send_message", codex_md)
        self.assertIn("close_agent", codex_md)
        self.assertIn("zero lingering", codex_md.lower())

        for sub_args, expected_tokens in (
            (["--help"], ("resolve-defaults", "judge-packet", "unblind-score", "--context-file")),
            (["judge-packet", "--help"], ("--context-file", "judge-packets.json", "--inline")),
            (["unblind-score", "--help"], ("--responses-file", "consensus_winner", "contested_reason")),
        ):
            r = _run_helper(*sub_args)
            self.assertEqual(0, r.returncode, r.stderr)
            for tok in expected_tokens:
                self.assertIn(tok, r.stdout)

    def test_anonymize_without_fchmod_and_unblind_with_utf8_bom(self):
        import argparse
        import importlib.util
        import io
        import types
        from unittest import mock

        spec = importlib.util.spec_from_file_location("skill_spar_win_compat", HELPER)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            round_dir = tmp_path / "r_win"
            round_dir.mkdir()
            (round_dir / "brief.md").write_text("Compact task brief.\n", encoding="utf-8")
            ctrl = round_dir / "control.md"
            treat = round_dir / "treatment.md"
            ctrl.write_text("# Plan A\nStep 1.\n", encoding="utf-8")
            treat.write_text("# Plan B\nStep 1 with check.\n", encoding="utf-8")

            # Simulate platforms lacking os.fchmod (e.g. Windows) even when running on POSIX
            attrs = {k: getattr(os, k) for k in dir(os) if k != "fchmod"}
            chmod_spy = mock.Mock(wraps=os.chmod)
            attrs["chmod"] = chmod_spy
            fake_os = types.SimpleNamespace(**attrs)
            with mock.patch.object(mod, "os", fake_os), mock.patch("sys.stdout", new=io.StringIO()):
                rc = mod.cmd_anonymize(
                    argparse.Namespace(
                        round_dir=round_dir,
                        control_file=ctrl,
                        treatment_file=treat,
                        seed=11,
                        strip_leaks=False,
                    )
                )
            self.assertEqual(0, rc)
            self.assertTrue((round_dir / "sealed-key.json").is_file())
            chmod_spy.assert_called_once_with(round_dir.resolve() / "sealed-key.json", 0o600)

            jp = _run_helper("judge-packet", "--round-dir", str(round_dir))
            self.assertEqual(0, jp.returncode, jp.stderr)
            jp_data = json.loads((round_dir / "judge-packets.json").read_text(encoding="utf-8"))

            bom_resp = round_dir / "responses-bom.json"
            payload = [
                {
                    "request_id": req["request_id"],
                    "artifacts_sha256": jp_data["artifacts_sha256"],
                    "axis_a_winner": "X",
                    "axis_b_winner": "X",
                    "overall_winner": "X",
                    "candidate_x_defects": [],
                    "candidate_y_defects": [],
                    "concrete_skill_gaps": [],
                    "unchecked": [],
                }
                for req in jp_data["requests"]
            ]
            bom_resp.write_text(json.dumps(payload), encoding="utf-8-sig")

            scored = _run_helper("unblind-score", "--round-dir", str(round_dir), "--responses-file", str(bom_resp))
            self.assertEqual(0, scored.returncode, scored.stderr)
            verdict = json.loads(scored.stdout)
            self.assertFalse(verdict["contested"])

    def test_context_aware_starting_stage_routing_and_precedence(self):
        import argparse
        import importlib.util
        import io
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            env = self._init_temp_git_repo(repo)
            email = "tester" + chr(64) + "example.invalid"

            def _commit_files(rel_contents: dict[str, str], msg: str):
                for rel, body in rel_contents.items():
                    target = repo / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(body, encoding="utf-8")
                subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
                subprocess.run(
                    ["git", "-C", str(repo), "-c", "user.name=tester", "-c", f"user.email={email}",
                     "commit", "-q", "-m", msg],
                    env=env,
                    check=True,
                )

            def _resolve(*extra_args, expected_rc=0):
                res = _run_helper("resolve-defaults", "--workspace-dir", str(repo), *extra_args)
                self.assertEqual(expected_rc, res.returncode, res.stdout + res.stderr)
                return json.loads(res.stdout) if expected_rc in (0, 1) else res.stderr

            def _assert_rationale(data: dict):
                rationale = data.get("route_rationale", "")
                self.assertIsInstance(rationale, str)
                self.assertTrue(rationale.strip())
                self.assertNotIn("\n", rationale)

            _commit_files(
                {
                    "src/parser.py": "def parse(): return 1\n",
                    "tests/test_parser.py": "def test_parse(): assert True\n",
                    "lib/tokens.py": "TOKENS = []\n",
                    "docs/active-plan.md": "# Plan v1\n",
                    "plugins/p/skills/robust-over-simple/SKILL.md": "v1\n",
                },
                "seed repo",
            )

            # (a) Narrow verified task -> goal-only (flag, text without false-positive unsettled, 1-src + 1-test diff)
            d_flag = _resolve("--task-summary", "Tune parser buffer", "--acceptance-concrete")
            self.assertEqual("narrow_verified_goal_only", d_flag["route"])
            self.assertEqual("single", d_flag["mode"])
            self.assertEqual(["writing-goals"], [s["skill"] for s in d_flag["steps"]])
            _assert_rationale(d_flag)

            d_text = _resolve("--task-summary", "Fix failing test for budget target")
            self.assertEqual("narrow_verified_goal_only", d_text["route"])
            self.assertEqual(["writing-goals"], [s["skill"] for s in d_text["steps"]])
            self.assertNotIn("text:unsettled_finish_line", d_text["routing_signals"]["matched_signals"])
            _assert_rationale(d_text)

            (repo / "src/parser.py").write_text("def parse(): return 2\n", encoding="utf-8")
            (repo / "tests/test_parser.py").write_text("def test_parse(): assert 2 == 2\n", encoding="utf-8")
            d_src_test = _resolve("--task-summary", "Fix failing test in parser")
            self.assertEqual("narrow_verified_goal_only", d_src_test["route"])
            self.assertEqual(2, d_src_test["routing_signals"]["changed_dir_count"])
            self.assertEqual(1, d_src_test["routing_signals"]["changed_non_test_dir_count"])
            _assert_rationale(d_src_test)

            # (b) Multi-module / open design -> plan -> goal
            (repo / "lib/tokens.py").write_text("TOKENS = ['a']\n", encoding="utf-8")
            d_multidir = _resolve("--task-summary", "Fix failing test in parser")
            self.assertEqual("no_plan_yet_default_chain", d_multidir["route"])
            self.assertEqual("chain", d_multidir["mode"])
            self.assertEqual(["writing-plans", "writing-goals"], [s["skill"] for s in d_multidir["steps"]])
            self.assertEqual(2, d_multidir["routing_signals"]["changed_non_test_dir_count"])

            # Explicit --acceptance-concrete overrides multi-dir spread, unless --design-uncertain is also set
            d_concrete_multi = _resolve("--task-summary", "Mechanical rename", "--acceptance-concrete")
            self.assertEqual("narrow_verified_goal_only", d_concrete_multi["route"])
            d_both = _resolve("--task-summary", "Mechanical rename", "--acceptance-concrete", "--design-uncertain")
            self.assertEqual("no_plan_yet_default_chain", d_both["route"])

            subprocess.run(["git", "-C", str(repo), "checkout", "--", "."], env=env, check=True)
            d_design_flag = _resolve("--task-summary", "Fix failing test", "--design-uncertain")
            self.assertEqual("no_plan_yet_default_chain", d_design_flag["route"])
            d_design_text = _resolve(
                "--task-summary", "Mechanical migration across multi-subsystem auth and billing"
            )
            self.assertEqual("no_plan_yet_default_chain", d_design_text["route"])

            # (c) Unsettled finish line -> goal -> plan (flag, text, beating --design-uncertain, yielding to --acceptance-concrete)
            d_unsettled_flag = _resolve("--task-summary", "Tune cache eviction", "--finish-line-unsettled")
            self.assertEqual("unsettled_finish_line_goal_then_plan", d_unsettled_flag["route"])
            self.assertEqual("chain", d_unsettled_flag["mode"])
            self.assertEqual(["writing-goals", "writing-plans"], [s["skill"] for s in d_unsettled_flag["steps"]])
            self.assertEqual("pause_for_selection", d_unsettled_flag["contested_chain_policy"])
            _assert_rationale(d_unsettled_flag)

            d_unsettled_text = _resolve(
                "--task-summary", "Lock stopping criteria and trade-offs for cache eviction"
            )
            self.assertEqual("unsettled_finish_line_goal_then_plan", d_unsettled_text["route"])
            _assert_rationale(d_unsettled_text)

            d_unsettled_vs_design = _resolve(
                "--task-summary", "Cache redesign", "--finish-line-unsettled", "--design-uncertain"
            )
            self.assertEqual("unsettled_finish_line_goal_then_plan", d_unsettled_vs_design["route"])

            d_concrete_beats_text = _resolve(
                "--task-summary", "Lock stopping criteria and trade-offs", "--acceptance-concrete"
            )
            self.assertEqual("narrow_verified_goal_only", d_concrete_beats_text["route"])

            # End-to-end goal -> plan chain-advance + downstream init --stage plan --context-file
            chain_work = tmp_path / "goal-to-plan-work"
            promoted_goal = tmp_path / "locked-goal.md"
            promoted_goal.write_text("# Locked Goal\nAcceptance: tests exit 0.\n", encoding="utf-8")
            adv = _run_helper(
                "chain-advance",
                "--work-dir", str(chain_work),
                "--stage", "goal",
                "--next-stage", "plan",
                "--selected-arm", "treatment",
                "--promoted-artifact", str(promoted_goal),
            )
            self.assertEqual(0, adv.returncode, adv.stderr)
            plan_brief = tmp_path / "plan-brief.md"
            plan_brief.write_text("Plan implementation against the locked goal contract.\n", encoding="utf-8")
            init_plan = _run_helper(
                "init",
                "--work-dir", str(chain_work),
                "--stage", "plan",
                "--skill-dir", str(PLUGIN_ROOT / "skills" / "writing-plans"),
                "--brief", str(plan_brief),
                "--harness", "antigravity",
                "--round-id", "plan-from-goal",
                "--context-file", str(promoted_goal),
            )
            self.assertEqual(0, init_plan.returncode, init_plan.stderr)
            self.assertIn("locked-goal.md", init_plan.stdout)

            # (d) Explicit --start-with overrides & ambient-state precedence (P1 modified_skills, P2 modified_plans, P4 empty)
            d_exp_plan = _resolve("--task-summary", "Fix failing test", "--start-with", "plan")
            self.assertEqual("explicit_plan_then_goal", d_exp_plan["route"])
            self.assertEqual(["writing-plans", "writing-goals"], [s["skill"] for s in d_exp_plan["steps"]])

            d_exp_goal = _resolve("--task-summary", "Refactor parser", "--start-with", "goal")
            self.assertEqual("explicit_goal_only", d_exp_goal["route"])
            self.assertEqual(["writing-goals"], [s["skill"] for s in d_exp_goal["steps"]])

            d_exp_gp = _resolve("--task-summary", "Refactor parser", "--start-with", "goal-plan")
            self.assertEqual("explicit_goal_then_plan", d_exp_gp["route"])
            self.assertEqual(["writing-goals", "writing-plans"], [s["skill"] for s in d_exp_gp["steps"]])

            # Ambient single modified skill must NOT supersede explicit --start-with
            (repo / "plugins/p/skills/robust-over-simple/SKILL.md").write_text("v2\n", encoding="utf-8")
            for sw, expected_route in (
                ("goal", "explicit_goal_only"),
                ("plan", "explicit_plan_then_goal"),
                ("goal-plan", "explicit_goal_then_plan"),
            ):
                with self.subTest(ambient_skill_override=sw):
                    d_ov = _resolve("--start-with", sw)
                    self.assertEqual(expected_route, d_ov["route"])
            subprocess.run(["git", "-C", str(repo), "checkout", "--", "."], env=env, check=True)

            # Explicit --start-with plan / goal-plan overrides inferred tracked plan in P2
            (repo / "docs/active-plan.md").write_text("# Plan v2\n", encoding="utf-8")
            self.assertEqual("explicit_plan_then_goal", _resolve("--start-with", "plan")["route"])
            self.assertEqual("explicit_goal_then_plan", _resolve("--start-with", "goal-plan")["route"])
            subprocess.run(["git", "-C", str(repo), "checkout", "--", "."], env=env, check=True)

            # Zero identifiable context still exits 1 even with --start-with goal
            d_empty = _resolve("--start-with", "goal", expected_rc=1)
            self.assertEqual("none", d_empty["route"])

            # (e) Exit-2 conflict rejections
            _resolve("--target-skill", "writing-plans", "--start-with", "goal", expected_rc=2)
            _resolve("--task-summary", "Task", "--acceptance-concrete", "--finish-line-unsettled", expected_rc=2)

            # (f) Legacy 7-field Namespace compatibility, --help discoverability, and SKILL.md table/cap
            spec = importlib.util.spec_from_file_location("skill_spar_legacy_ns", HELPER)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            buf = io.StringIO()
            with mock.patch("sys.stdout", new=buf):
                rc_legacy = mod.cmd_resolve_defaults(
                    argparse.Namespace(
                        plugin_root=PLUGIN_ROOT,
                        workspace_dir=repo,
                        task_summary="Refactor parser",
                        has_plan=False,
                        plan_file=None,
                        target_skill=None,
                        slug="legacy",
                    )
                )
            self.assertEqual(0, rc_legacy)
            legacy_out = json.loads(buf.getvalue())
            self.assertEqual("no_plan_yet_default_chain", legacy_out["route"])
            _assert_rationale(legacy_out)

            help_res = _run_helper("resolve-defaults", "--help")
            self.assertEqual(0, help_res.returncode, help_res.stderr)
            for token in (
                "--start-with",
                "--acceptance-concrete",
                "--design-uncertain",
                "--finish-line-unsettled",
                "route_rationale",
            ):
                self.assertIn(token, help_res.stdout)

            skill_md = SKILL_ROOT / "SKILL.md"
            skill_text = skill_md.read_text(encoding="utf-8")
            self.assertLessEqual(skill_md.stat().st_size, 8192)
            for table_tok in ("plan -> goal", "goal`-only", "goal -> plan", "route_rationale"):
                self.assertIn(table_tok, skill_text)

    def test_publish_feedback_mocked_pr_reuse_approval_experiment_and_privacy(self):
        import argparse
        import importlib.util
        from unittest import mock

        spec = importlib.util.spec_from_file_location(
            "feedback_handoff_test", SKILL_ROOT / "scripts" / "feedback_handoff.py"
        )
        fh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fh)
        contract = json.loads((SKILL_ROOT / "contract-v1.json").read_text(encoding="utf-8"))

        class _MockTransport(fh.PublicationTransport):
            def __init__(self, *, prs=None, issues=None):
                self.prs = list(prs or [])
                self.issues = list(issues or [])
                self.calls = []

            def list_open_prs(self, repo):
                self.calls.append(("list_open_prs", repo))
                return list(self.prs)

            def list_open_issues(self, repo):
                self.calls.append(("list_open_issues", repo))
                return list(self.issues)

            def create_pr(self, repo, *, title, body, head, base):
                self.calls.append(("create_pr", repo, title, head, base))
                num = 100 + len(self.prs) + 1
                pr = {
                    "number": num,
                    "title": title,
                    "url": f"https://github.com/{repo}/pull/{num}",
                    "headRefName": head,
                    "body": body,
                }
                self.prs.append(pr)
                return pr

            def create_issue(self, repo, *, title, body):
                self.calls.append(("create_issue", repo, title))
                num = 200 + len(self.issues) + 1
                issue = {
                    "number": num,
                    "title": title,
                    "url": f"https://github.com/{repo}/issues/{num}",
                    "body": body,
                }
                self.issues.append(issue)
                return issue

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pass_receipt = tmp_path / "gate-pass.json"
            pass_receipt.write_text(
                json.dumps({"passed": True, "delta_bytes": -16, "after_bytes": 4100, "violations": []}),
                encoding="utf-8",
            )
            fail_receipt = tmp_path / "gate-fail.json"
            fail_receipt.write_text(
                json.dumps({"passed": False, "delta_bytes": 50, "after_bytes": 4200, "violations": ["missing test"]}),
                encoding="utf-8",
            )
            clean_verdict = tmp_path / "verdict-clean.json"
            clean_verdict.write_text(
                json.dumps({"consensus_winner": "treatment", "concrete_skill_gaps": []}),
                encoding="utf-8",
            )

            # 1. No actionable finding -> zero paperwork and zero transport calls (explicit and verdict-inferred)
            t_none = _MockTransport()
            rc_none, out_none = fh.handle_publish_feedback(
                argparse.Namespace(disposition="none"),
                contract=contract,
                transport=t_none,
            )
            self.assertEqual(0, rc_none)
            self.assertEqual("no_action", out_none["action"])
            self.assertIsNone(out_none["link"])
            self.assertEqual("none", out_none["next_actor"])
            self.assertEqual([], t_none.calls)

            rc_auto_none, out_auto_none = fh.handle_publish_feedback(
                argparse.Namespace(disposition="auto", verdict_file=clean_verdict),
                contract=contract,
                transport=t_none,
            )
            self.assertEqual(0, rc_auto_none)
            self.assertEqual("no_action", out_auto_none["action"])
            self.assertEqual([], t_none.calls)

            # 2. Owning repo discovery: update-source.json fallback and git origin (including self-skill sparring-skills)
            external_repo = tmp_path / "custom-skills-repo"
            external_skill = external_repo / "skills" / "demo-skill"
            external_skill.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(external_repo)], check=True)
            ssh_origin = "git" + "@" + "github.com:org-demo/custom-skills.git"
            subprocess.run(
                ["git", "-C", str(external_repo), "remote", "add", "origin", ssh_origin],
                check=True,
            )
            resolved_git = fh.resolve_owning_repo(skill_dir=external_skill, plugin_root=PLUGIN_ROOT)
            self.assertEqual("org-demo/custom-skills", resolved_git["repo"])
            self.assertEqual("git_origin", resolved_git["source"])

            detached_plugin = tmp_path / "relocated_p"
            (detached_plugin / "profiles").mkdir(parents=True)
            (detached_plugin / "skills" / "sparring-skills").mkdir(parents=True)
            (detached_plugin / "profiles" / "update-source.json").write_text(
                json.dumps({"remote": "https://github.com/org-demo/plugin-p", "ref": "main"}),
                encoding="utf-8",
            )
            resolved_profile = fh.resolve_owning_repo(
                skill_dir=detached_plugin / "skills" / "sparring-skills",
                plugin_root=detached_plugin,
            )
            self.assertEqual("org-demo/plugin-p", resolved_profile["repo"])
            self.assertEqual("update_source_profile", resolved_profile["source"])

            # 3. Ready edit without publication authority -> one clear approval request separate from goal approval
            existing_issue = {
                "number": 27,
                "title": "Ground goal execution limits in real constraints",
                "url": "https://github.com/org-demo/plugin-p/issues/27",
                "body": "writing-goals should ground execution limits instead of inventing bounds.",
            }
            t_pr = _MockTransport(issues=[existing_issue])
            base_pr_kwargs = dict(
                disposition="ready_edit",
                skill_name="writing-goals",
                skill_dir=detached_plugin / "skills" / "writing-goals",
                plugin_root=detached_plugin,
                repo=None,
                base_branch=None,
                branch=None,
                title="fix(writing-goals): ground goal execution limits in real constraints",
                finding_summary="Treatment invented arbitrary turn limits when no operational constraint applied.",
                feedback_key=None,
                artifact_diff="Control omitted ungrounded bounds; treatment invented a 12-turn cap.",
                artifact_diff_file=None,
                regression_check="test_writing_goals.py passed (17 tests)",
                missing_evidence=None,
                missing_evidence_file=None,
                edit_gate_receipt=pass_receipt,
                patch_file=None,
                verdict_file=None,
            )
            rc_unauth, out_unauth = fh.handle_publish_feedback(
                argparse.Namespace(publish_authorized=False, **base_pr_kwargs),
                contract=contract,
                transport=t_pr,
            )
            self.assertEqual(1, rc_unauth)
            self.assertEqual("approval_required", out_unauth["status"])
            self.assertEqual("request_pr_approval", out_unauth["action"])
            self.assertEqual("skill_publication", out_unauth["approval_scope"])
            self.assertTrue(out_unauth["application_goal_approval_separate"])
            self.assertEqual("operator", out_unauth["next_actor"])
            self.assertEqual(0, len(t_pr.prs))
            self.assertIn("separate from application-goal approval", out_unauth["approval_request"].lower())
            self.assertIn("org-demo/plugin-p", out_unauth["approval_request"])
            self.assertIn("Control omitted ungrounded bounds", out_unauth["approval_request"])
            self.assertIn("test_writing_goals.py passed", out_unauth["approval_request"])

            # 4. Authorized ready edit opens a PR with artifact diff, regression check, and related issue ref
            rc_open, out_open = fh.handle_publish_feedback(
                argparse.Namespace(publish_authorized=True, **base_pr_kwargs),
                contract=contract,
                transport=t_pr,
            )
            self.assertEqual(0, rc_open)
            self.assertEqual("opened_pr", out_open["action"])
            self.assertFalse(out_open["reused_existing"])
            self.assertEqual("https://github.com/org-demo/plugin-p/pull/101", out_open["link"])
            self.assertEqual("reviewer", out_open["next_actor"])
            self.assertIn(out_open["link"], out_open["terminal_summary"])
            self.assertIn("Next actor: reviewer", out_open["terminal_summary"])
            self.assertIn("## Motivating artifact difference", out_open["pr_body"])
            self.assertIn("## Regression check", out_open["pr_body"])
            self.assertIn("Refs #27", out_open["pr_body"])
            self.assertEqual(1, len(t_pr.prs))

            # 5. Repeat run reuses the existing PR (even without --publish-authorized)
            rc_repeat, out_repeat = fh.handle_publish_feedback(
                argparse.Namespace(publish_authorized=False, **base_pr_kwargs),
                contract=contract,
                transport=t_pr,
            )
            self.assertEqual(0, rc_repeat)
            self.assertEqual("linked_existing_pr", out_repeat["action"])
            self.assertTrue(out_repeat["reused_existing"])
            self.assertEqual("https://github.com/org-demo/plugin-p/pull/101", out_repeat["link"])
            self.assertEqual("feedback_key", out_repeat["matched_existing"]["match_reason"])
            self.assertEqual(1, len(t_pr.prs))

            # Semantic overlap match reuses a manually opened PR that has no hidden marker
            t_manual = _MockTransport(
                prs=[
                    {
                        "number": 44,
                        "title": "fix(sparring-skills): tighten approval boundary handoff",
                        "url": "https://github.com/org-demo/plugin-p/pull/44",
                        "headRefName": "manual-branch",
                        "body": "Updates sparring-skills approval boundary handoff for staged edits.",
                    }
                ]
            )
            rc_self_reuse, out_self_reuse = fh.handle_publish_feedback(
                argparse.Namespace(
                    disposition="ready_edit",
                    skill_name="sparring-skills",
                    skill_dir=detached_plugin / "skills" / "sparring-skills",
                    plugin_root=detached_plugin,
                    repo=None,
                    base_branch=None,
                    branch=None,
                    title="Tighten sparring-skills approval boundary handoff",
                    finding_summary="Self-feedback on sparring-skills handoff.",
                    feedback_key=None,
                    artifact_diff="Treatment merged goal and PR approval into one prompt.",
                    artifact_diff_file=None,
                    regression_check="test_sparring_skills.py passed",
                    missing_evidence=None,
                    missing_evidence_file=None,
                    edit_gate_receipt=pass_receipt,
                    patch_file=None,
                    verdict_file=None,
                    publish_authorized=True,
                ),
                contract=contract,
                transport=t_manual,
            )
            self.assertEqual(0, rc_self_reuse)
            self.assertEqual("linked_existing_pr", out_self_reuse["action"])
            self.assertEqual("https://github.com/org-demo/plugin-p/pull/44", out_self_reuse["link"])
            self.assertEqual(1, len(t_manual.prs))

            # 6. Needs another experiment -> requires missing evidence, asks when unauthorized, opens & reuses issue when authorized
            t_exp = _MockTransport()
            exp_kwargs = dict(
                disposition="needs_experiment",
                skill_name="writing-plans",
                skill_dir=detached_plugin / "skills" / "writing-plans",
                plugin_root=detached_plugin,
                repo=None,
                base_branch=None,
                branch=None,
                title="Evaluate frozen-input checks in writing-plans",
                finding_summary="Single round showed a gap on immutable historical inputs.",
                feedback_key=None,
                artifact_diff="Control checked retained serialized inputs; treatment did not.",
                artifact_diff_file=None,
                regression_check=None,
                missing_evidence="Need 3 repeated blinded trials across migration fixtures.",
                missing_evidence_file=None,
                edit_gate_receipt=None,
                patch_file=None,
                verdict_file=None,
            )
            rc_exp_ask, out_exp_ask = fh.handle_publish_feedback(
                argparse.Namespace(publish_authorized=False, **exp_kwargs),
                contract=contract,
                transport=t_exp,
            )
            self.assertEqual(1, rc_exp_ask)
            self.assertEqual("request_issue_approval", out_exp_ask["action"])
            self.assertTrue(out_exp_ask["application_goal_approval_separate"])
            self.assertEqual(0, len(t_exp.issues))

            rc_exp_open, out_exp_open = fh.handle_publish_feedback(
                argparse.Namespace(publish_authorized=True, **exp_kwargs),
                contract=contract,
                transport=t_exp,
            )
            self.assertEqual(0, rc_exp_open)
            self.assertEqual("opened_issue", out_exp_open["action"])
            self.assertEqual("https://github.com/org-demo/plugin-p/issues/201", out_exp_open["link"])
            self.assertIn("Need 3 repeated blinded trials", out_exp_open["issue_body"])
            self.assertIn(out_exp_open["link"], out_exp_open["terminal_summary"])

            rc_exp_dup, out_exp_dup = fh.handle_publish_feedback(
                argparse.Namespace(publish_authorized=True, **exp_kwargs),
                contract=contract,
                transport=t_exp,
            )
            self.assertEqual(0, rc_exp_dup)
            self.assertEqual("linked_existing_issue", out_exp_dup["action"])
            self.assertTrue(out_exp_dup["reused_existing"])
            self.assertEqual(1, len(t_exp.issues))

            # 7. Fail-closed edit-gate and publication privacy checks (never echo raw secret values)
            t_blocked = _MockTransport()
            rc_gate_fail, out_gate_fail = fh.handle_publish_feedback(
                argparse.Namespace(
                    publish_authorized=True,
                    **{**base_pr_kwargs, "edit_gate_receipt": fail_receipt},
                ),
                contract=contract,
                transport=t_blocked,
            )
            self.assertEqual(1, rc_gate_fail)
            self.assertEqual("edit_gate_failed", out_gate_fail["status"])
            self.assertEqual([], t_blocked.calls)

            sample_home = "/" + "Users" + "/demo/private-notes"
            sample_email = "author" + "@private.example"
            rc_priv, out_priv = fh.handle_publish_feedback(
                argparse.Namespace(
                    publish_authorized=True,
                    **{
                        **base_pr_kwargs,
                        "artifact_diff": f"Seen in {sample_home} reported by {sample_email}.",
                    },
                ),
                contract=contract,
                transport=t_blocked,
            )
            self.assertEqual(1, rc_priv)
            self.assertEqual("evidence_not_publishable", out_priv["status"])
            self.assertEqual([], t_blocked.calls)
            categories = {item["category"] for item in out_priv["privacy_findings"]}
            self.assertIn("unix_home_path", categories)
            self.assertIn("email", categories)
            serialized_priv = json.dumps(out_priv)
            self.assertNotIn(sample_home, serialized_priv)
            self.assertNotIn(sample_email, serialized_priv)

            # 8. GhCliTransport command shapes via mocked subprocess runner
            calls = []

            def _fake_runner(argv, **kwargs):
                calls.append(argv)
                if argv[1:3] == ["pr", "list"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")
                if argv[1:3] == ["pr", "create"]:
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="https://github.com/org-demo/plugin-p/pull/55\n", stderr=""
                    )
                if argv[1:3] == ["issue", "create"]:
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="https://github.com/org-demo/plugin-p/issues/56\n", stderr=""
                    )
                return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

            gh_transport = fh.GhCliTransport(runner=_fake_runner)
            self.assertEqual([], gh_transport.list_open_prs("org-demo/plugin-p"))
            created_pr = gh_transport.create_pr(
                "org-demo/plugin-p", title="fix(x): y", body="body", head="skill-feedback/x/y", base="main"
            )
            self.assertEqual(55, created_pr["number"])
            created_issue = gh_transport.create_issue("org-demo/plugin-p", title="track x", body="body")
            self.assertEqual(56, created_issue["number"])
            self.assertEqual(["gh", "pr", "list", "--repo", "org-demo/plugin-p"], calls[0][:5])

            # 9. CLI help, no_action CLI invocation, contract separation, and SKILL.md cap
            pub_help = _run_helper("publish-feedback", "--help")
            self.assertEqual(0, pub_help.returncode, pub_help.stderr)
            for flag in (
                "--disposition",
                "--publish-authorized",
                "--artifact-diff",
                "--regression-check",
                "--missing-evidence",
                "--edit-gate-receipt",
            ):
                self.assertIn(flag, pub_help.stdout)

            cli_none = _run_helper("publish-feedback", "--disposition", "none")
            self.assertEqual(0, cli_none.returncode, cli_none.stderr)
            self.assertEqual("no_action", json.loads(cli_none.stdout)["action"])

            self.assertTrue(contract["zero_arg_defaults"]["approval_boundary"]["separate_skill_publication_approval"])
            self.assertTrue(contract["feedback_handoff"]["separate_from_application_goal_approval"])
            skill_md = SKILL_ROOT / "SKILL.md"
            skill_text = skill_md.read_text(encoding="utf-8")
            self.assertLessEqual(skill_md.stat().st_size, 8192)
            for phrase in (
                "publish-feedback",
                "separate from skill publication approval",
                "motivating",
                "without creating paperwork",
            ):
                self.assertIn(phrase, skill_text.lower())


if __name__ == "__main__":
    unittest.main()
