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
                "--worker-model", "claude-sonnet-4-6",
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
                "--worker-model", "claude-sonnet-4-6",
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
                "--worker-model", "claude-sonnet-4-6",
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
                "--worker-model", "claude-sonnet-4-6",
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
            jp = _run_helper("judge-packet", "--round-dir", str(round_dir), "--judge-model", "claude-sonnet-4-6")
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

    def test_edit_gate_enforces_byte_cap_delete_first_scope_and_privacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            before = tmp_path / "before"
            after = tmp_path / "after"
            before.mkdir()
            after.mkdir()
            base_text = "---\nname: demo-skill\ndescription: Demo skill.\n---\n# Demo\nRule one.\n"
            (before / "SKILL.md").write_text(base_text, encoding="utf-8")
            (after / "SKILL.md").write_text(base_text + "Rule two for general validation.\n", encoding="utf-8")

            # Missing --scope -> fail closed (exit 1)
            r_no_scope = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(after),
                "--tightened-clause", "Compressed redundant intro clause.",
                "--rationale", "General validation rule.",
            )
            self.assertEqual(1, r_no_scope.returncode)
            self.assertTrue(any("--scope" in v for v in json.loads(r_no_scope.stdout)["violations"]))

            # --scope repo_local -> rejected for upstream skill edits (exit 1)
            r_local_scope = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(after),
                "--scope", "repo_local",
                "--tightened-clause", "Compressed redundant intro clause.",
                "--rationale", "Repo-specific rule.",
            )
            self.assertEqual(1, r_local_scope.returncode)
            self.assertTrue(any("repo_local" in v for v in json.loads(r_local_scope.stdout)["violations"]))

            # Net growth without --tightened-clause -> exit 1 (does NOT demand --regression-test)
            r_unbacked = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(after),
                "--scope", "upstream_general",
                "--rationale", "General validation rule.",
            )
            self.assertEqual(1, r_unbacked.returncode)
            v1 = json.loads(r_unbacked.stdout)["violations"]
            self.assertTrue(any("--tightened-clause" in v for v in v1))
            self.assertFalse(any("--regression-test" in v for v in v1))

            # Growth WITH --scope upstream_general and --tightened-clause (NO --regression-test) -> exit 0
            r_ok = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(after),
                "--scope", "upstream_general",
                "--tightened-clause", "Compressed redundant intro clause.",
                "--rationale", "General validation rule.",
            )
            self.assertEqual(0, r_ok.returncode, r_ok.stdout + r_ok.stderr)
            ok_receipt = json.loads(r_ok.stdout)
            self.assertEqual("prose", ok_receipt["change_kind"])
            self.assertTrue(ok_receipt["markdown_changed"])
            self.assertFalse(ok_receipt["non_markdown_changed"])
            self.assertEqual(64, len(ok_receipt["before_sha256"]))
            self.assertEqual(64, len(ok_receipt["after_sha256"]))
            self.assertNotEqual(ok_receipt["before_sha256"], ok_receipt["after_sha256"])

            # Script/contract-only edit emits change_kind='script_or_contract' and markdown_changed=False
            script_after = tmp_path / "script_after"
            (script_after / "scripts").mkdir(parents=True)
            (script_after / "SKILL.md").write_text(base_text, encoding="utf-8")
            (script_after / "scripts" / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
            r_script = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(script_after),
                "--scope", "upstream_general",
                "--rationale", "Helper fix.",
            )
            self.assertEqual(0, r_script.returncode, r_script.stdout + r_script.stderr)
            script_receipt = json.loads(r_script.stdout)
            self.assertEqual("script_or_contract", script_receipt["change_kind"])
            self.assertFalse(script_receipt["markdown_changed"])
            self.assertTrue(script_receipt["non_markdown_changed"])

            # Unchanged dir emits change_kind='none'
            r_same = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(before),
                "--scope", "upstream_general",
                "--rationale", "No-op check.",
            )
            self.assertEqual(0, r_same.returncode, r_same.stdout + r_same.stderr)
            self.assertEqual("none", json.loads(r_same.stdout)["change_kind"])

            # Reject private home path & dated war story in diff -> exit 1
            bad_diff = tmp_path / "bad.diff"
            sample_home = "/" + "Users" + "/example/work"
            bad_diff.write_text(
                "+++ b/plugins/p/skills/demo/SKILL.md\n"
                f"+Incident on 2026-11-26 in {sample_home}.\n",
                encoding="utf-8",
            )
            r_priv = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(after),
                "--scope", "upstream_general",
                "--diff-file", str(bad_diff),
                "--tightened-clause", "Tightened.",
                "--rationale", "General rule.",
            )
            self.assertEqual(1, r_priv.returncode)

            # Reject byte-cap overflow -> exit 1
            (after / "SKILL.md").write_text(base_text + ("x" * 9000) + "\n", encoding="utf-8")
            r_cap = _run_helper(
                "edit-gate",
                "--before-skill-dir", str(before),
                "--after-skill-dir", str(after),
                "--scope", "upstream_general",
                "--tightened-clause", "Tightened.",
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
                "--scope", "upstream_general",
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
                "--scope", "upstream_general",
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
                "--scope", "upstream_general",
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
                "--worker-model", "claude-sonnet-4-6",
                "--round-id", "skill-r1",
            )
            self.assertEqual(0, r_init.returncode, r_init.stderr)
            round_dir = work / "skill-r1"
            ctrl = round_dir / "control.md"
            treat = round_dir / "treatment.md"
            ctrl.write_text("# Control\n" + ("word " * 10000) + "\n", encoding="utf-8")
            treat.write_text("# Treatment\n" + ("word " * 10000) + "\n", encoding="utf-8")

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

            r_jp = _run_helper("judge-packet", "--round-dir", str(round_dir), "--judge-model", "claude-sonnet-4-6")
            self.assertEqual(0, r_jp.returncode, r_jp.stderr)
            jp_text = (round_dir / "judge-packets.json").read_text(encoding="utf-8")
            self.assertLess(json.loads(r_jp.stdout)["max_prompt_bytes"], 12000)
            self.assertLess(len(jp_text), 16000)
            for req in json.loads(jp_text)["requests"]:
                self.assertIn(str((round_dir / "blinded" / "judge-files" / "candidate-X.md").resolve()), req["prompt"])
            self.assertFalse((round_dir / "blinded" / "judge-files" / "sealed-key.json").exists())

    def test_inline_judge_transport_size_and_harness_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            round_dir = Path(tmp)
            blinded = round_dir / "blinded"
            blinded.mkdir()
            for name in ("brief.md", "candidate-X.md", "candidate-Y.md"):
                (blinded / name).write_text("sample", encoding="utf-8")
            (round_dir / "sealed-key.json").write_text(json.dumps({"artifacts_sha256": "a" * 64}), encoding="utf-8")
            metadata = round_dir / "round.json"
            metadata.write_text(json.dumps({"harness": "Antigravity"}), encoding="utf-8")
            packet = round_dir / "judge-packets.json"
            command = ("judge-packet", "--round-dir", str(round_dir), "--judge-model", "claude-sonnet-4-6", "--inline")

            def check_success(*options):
                run = _run_helper(*command, *options)
                self.assertEqual(run.returncode, 0, run.stderr)
                data = json.loads(run.stdout)
                prompts = json.loads(packet.read_text(encoding="utf-8"))["requests"]
                self.assertEqual(data["max_prompt_bytes"], max(len(r["prompt"].encode("utf-8")) for r in prompts))
                warning, = data["warnings"]
                self.assertIn(warning, run.stderr)
                self.assertIn("omit --inline", warning.lower())
                self.assertIn("Antigravity", warning)
                return data["max_prompt_bytes"], warning

            base_size, _ = check_success()
            limit = 40960
            padding = limit - base_size
            candidate = blinded / "candidate-X.md"
            # Multibyte padding distinguishes UTF-8 bytes from character count.
            exact = "sample" + "é" * (padding // 2) + "x" * (padding % 2)
            candidate.write_text(exact, encoding="utf-8")
            self.assertEqual(check_success()[0], limit)
            previous = packet.read_bytes()
            candidate.write_text(exact + "x", encoding="utf-8")

            def check_refusal(*options):
                run = _run_helper(*command, *options)
                self.assertEqual(run.returncode, 2, run.stderr)
                for detail in (str(limit + 1), str(limit), "without --inline", "invoke_subagent", "truncates"):
                    self.assertIn(detail, run.stderr)

            check_refusal()
            self.assertEqual(packet.read_bytes(), previous)
            size, warning = check_success("--harness", "codex")
            self.assertIn(str(size), warning)
            metadata.unlink()
            packet.unlink()
            check_refusal("--harness", "ANTIGRAVITY")
            self.assertFalse(packet.exists())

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
                "--worker-model", "claude-sonnet-4-6",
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
            r_jp = _run_helper("judge-packet", "--round-dir", str(round_dir), "--judge-model", "claude-sonnet-4-6", "--context-file", str(late_ctx))
            self.assertEqual(0, r_jp.returncode, r_jp.stderr)
            self.assertEqual(key_before, (round_dir / "sealed-key.json").read_text(encoding="utf-8"))
            jp_text = (round_dir / "judge-packets.json").read_text(encoding="utf-8")
            self.assertLess(json.loads(r_jp.stdout)["max_prompt_bytes"], 12000)
            self.assertLess(len(jp_text), 16000)
            self.assertIn("Read ONLY these listed files", jp_text)
            self.assertIn("promoted-plan.md", jp_text)
            self.assertIn("late-notes.md", jp_text)
            self.assertNotIn("treatment.md", jp_text)

            # 4. --inline embeds === CONTEXT: ... === cleanly
            r_inline = _run_helper("judge-packet", "--round-dir", str(round_dir), "--judge-model", "claude-sonnet-4-6", "--inline")
            self.assertEqual(0, r_inline.returncode, r_inline.stderr)
            jp_inline = (round_dir / "judge-packets.json").read_text(encoding="utf-8")
            self.assertIn("=== CONTEXT: promoted-plan.md ===", jp_inline)

            # 5. Tampering with a blinded/context file fails closed with exit 2
            (round_dir / "blinded" / "context" / "promoted-plan.md").write_text("tampered\n", encoding="utf-8")
            r_tamper = _run_helper("judge-packet", "--round-dir", str(round_dir), "--judge-model", "claude-sonnet-4-6")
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
                    "--worker-model", "claude-sonnet-4-6",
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
                "--brief", str(brief), "--harness", "codex", "--worker-model", "claude-sonnet-4-6", "--round-id", "r1",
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
                    _run_helper("judge-packet", "--round-dir", str(round_dir), "--judge-model", "claude-sonnet-4-6", "--judges", str(len(judge_votes))).returncode,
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
        guidance = " ".join(codex_md.split())
        self.assertIn("If the runtime exposes `close_agent`, call it on each worker and judge "
                      "immediately after collecting its output", guidance)
        self.assertIn("If `close_agent` is unavailable, proceed with dispatch and use "
                      "`wait_agent` until every worker and judge reports completion", guidance)
        self.assertIn("verify zero lingering active subagents", guidance)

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
            (round_dir / "round.json").write_text(json.dumps({"worker_model": "claude-sonnet-4-6"}), encoding="utf-8")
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

            jp = _run_helper("judge-packet", "--round-dir", str(round_dir), "--judge-model", "claude-sonnet-4-6")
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
                "--worker-model", "claude-sonnet-4-6",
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
            before_sha = "1" * 64
            after_sha = "2" * 64
            pass_receipt = tmp_path / "gate-pass.json"
            pass_receipt.write_text(
                json.dumps(
                    {
                        "passed": True,
                        "scope": "upstream_general",
                        "change_kind": "prose",
                        "markdown_changed": True,
                        "non_markdown_changed": False,
                        "before_sha256": before_sha,
                        "after_sha256": after_sha,
                        "delta_bytes": -16,
                        "after_bytes": 4100,
                        "violations": [],
                    }
                ),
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

            def _write_eval_receipt(name: str, *, skill_name: str = "writing-goals", **overrides) -> Path:
                body = {
                    "schema_version": 1,
                    "receipt_kind": "checkpoint_replay_suite",
                    "skill_name": skill_name,
                    "comparison_mode": "prompt_or_skill_only",
                    "baseline_id": "base",
                    "candidate_id": "cand",
                    "baseline_bundle_sha256": before_sha,
                    "candidate_bundle_sha256": after_sha,
                    "checkpoint_count": 3,
                    "min_trials_per_checkpoint": 2,
                    "min_judges_per_checkpoint": 2,
                    "improved_checkpoints": 2,
                    "regressed_checkpoints": 0,
                    "tied_checkpoints": 1,
                    "deterministic_regressions": 0,
                    "criterion_regressions": 0,
                    "net_mean_score_delta": 0.25,
                    "verdict": "improved",
                }
                body.update(overrides)
                body["receipt_sha256"] = fh._sha256_json(body)
                dest = tmp_path / name
                dest.write_text(json.dumps(body), encoding="utf-8")
                return dest

            valid_eval_receipt = _write_eval_receipt("eval-goals.json", skill_name="writing-goals")
            self_eval_receipt = _write_eval_receipt("eval-spar.json", skill_name="sparring-skills")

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

            # 3. Ready edit without publication authority -> one clear approval request with plain-English card
            existing_issue = {
                "number": 27,
                "title": "Ground goal execution limits in real constraints",
                "url": "https://github.com/org-demo/plugin-p/issues/27",
                "body": "writing-goals should ground execution limits instead of inventing bounds.",
            }
            t_pr = _MockTransport(issues=[existing_issue])
            base_pr_kwargs = dict(
                disposition="ready_edit",
                scope="upstream_general",
                skill_name="writing-goals",
                skill_dir=detached_plugin / "skills" / "writing-goals",
                plugin_root=detached_plugin,
                repo=None,
                base_branch=None,
                branch=None,
                title="fix(writing-goals): ground goal execution limits in real constraints",
                finding_summary="Treatment invented arbitrary turn limits when no operational constraint applied.",
                recommendation="Require execution limits to come from real task or harness constraints.",
                scope_rationale="Applies across every repository that uses writing-goals.",
                feedback_key=None,
                artifact_diff="Control omitted ungrounded bounds; treatment invented a 12-turn cap.",
                artifact_diff_file=None,
                regression_check="test_writing_goals.py passed (8 tests)",
                missing_evidence=None,
                missing_evidence_file=None,
                edit_gate_receipt=pass_receipt,
                eval_receipt=valid_eval_receipt,
                behavior_compare_receipt=None,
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
            for card_line in ("What we recommend:", "Why it belongs here:", "Where it would go:", "What backs it up:"):
                self.assertIn(card_line, out_unauth["recommendation_card"])
                self.assertIn(card_line, out_unauth["approval_request"])

            # 4. Authorized ready edit opens a PR with artifact diff, eval suite summary, verification check, and related issue ref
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
            self.assertIn("## Behavioral eval suite", out_open["pr_body"])
            self.assertIn("## Verification check", out_open["pr_body"])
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

            # Salient title overlap match reuses a manually opened PR that has no hidden marker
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
                    scope="upstream_general",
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
                    eval_receipt=self_eval_receipt,
                    behavior_compare_receipt=None,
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

            # 6. Needs another experiment -> requires missing evidence, asks with card when unauthorized, opens & reuses issue
            t_exp = _MockTransport()
            exp_kwargs = dict(
                disposition="needs_experiment",
                scope="upstream_general",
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
                eval_receipt=None,
                behavior_compare_receipt=None,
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
            self.assertIn("What we recommend:", out_exp_ask["approval_request"])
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

            # 9. CLI help, no_action CLI invocation, contract separation, and structural SKILL.md invariants
            pub_help = _run_helper("publish-feedback", "--help")
            self.assertEqual(0, pub_help.returncode, pub_help.stderr)
            for flag in (
                "--disposition",
                "--scope",
                "--publish-authorized",
                "--artifact-diff",
                "--regression-check",
                "--missing-evidence",
                "--edit-gate-receipt",
                "--eval-receipt",
                "--workspace-dir",
                "--local-guidance-path",
                "--write-local-guidance",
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
            for token in (
                "publish-feedback",
                "edit-gate",
                "--scope",
                "--eval-receipt",
                "repo_local",
                "upstream_general",
            ):
                self.assertIn(token, skill_text)

    def test_scope_routing_ephemeral_missing_and_repo_local_guidance(self):
        import argparse
        import importlib.util

        spec_fh = importlib.util.spec_from_file_location(
            "feedback_handoff_scope_test", SKILL_ROOT / "scripts" / "feedback_handoff.py"
        )
        fh = importlib.util.module_from_spec(spec_fh)
        spec_fh.loader.exec_module(fh)
        lg = fh.local_guidance
        contract = json.loads((SKILL_ROOT / "contract-v1.json").read_text(encoding="utf-8"))

        class _NeverCalledTransport(fh.PublicationTransport):
            def __init__(self):
                self.calls = []

            def list_open_prs(self, repo):
                self.calls.append(("list_open_prs", repo))
                raise AssertionError("upstream transport must not be called")

            def list_open_issues(self, repo):
                self.calls.append(("list_open_issues", repo))
                raise AssertionError("upstream transport must not be called")

            def create_pr(self, repo, **kwargs):
                self.calls.append(("create_pr", repo))
                raise AssertionError("upstream transport must not be called")

            def create_issue(self, repo, **kwargs):
                self.calls.append(("create_issue", repo))
                raise AssertionError("upstream transport must not be called")

        transport = _NeverCalledTransport()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target_repo = tmp_path / "target-app"
            target_repo.mkdir()
            (target_repo / "AGENTS.md").write_text("# Target App Rules\n", encoding="utf-8")
            (target_repo / "CLAUDE.md").write_text("# Target App Rules\n", encoding="utf-8")

            # 1. Ephemeral scope -> no_action, zero transport calls
            rc_eph, out_eph = fh.handle_publish_feedback(
                argparse.Namespace(disposition="auto", scope="ephemeral", title="One-off debug note"),
                contract=contract,
                transport=transport,
            )
            self.assertEqual(0, rc_eph)
            self.assertEqual("no_action", out_eph["action"])
            self.assertEqual("ephemeral", out_eph["scope"])
            self.assertEqual([], transport.calls)

            # 2. Missing --scope on actionable disposition -> fail closed (scope_required)
            rc_miss, out_miss = fh.handle_publish_feedback(
                argparse.Namespace(
                    disposition="needs_experiment",
                    scope=None,
                    skill_name="writing-plans",
                    title="Missing scope check",
                    missing_evidence="Need more trials",
                ),
                contract=contract,
                transport=transport,
            )
            self.assertEqual(1, rc_miss)
            self.assertEqual("scope_required", out_miss["status"])
            self.assertEqual("blocked_missing_scope", out_miss["action"])
            self.assertEqual([], transport.calls)

            # 3. Scope/disposition mismatches fail closed with zero transport calls
            for bad_disp in ("ready_edit", "needs_experiment"):
                rc_bad, out_bad = fh.handle_publish_feedback(
                    argparse.Namespace(
                        disposition=bad_disp,
                        scope="repo_local",
                        title="Local fixture quirk",
                        workspace_dir=target_repo,
                    ),
                    contract=contract,
                    transport=transport,
                )
                self.assertEqual(1, rc_bad)
                self.assertEqual("scope_blocked", out_bad["status"])
                self.assertEqual("blocked_repo_local_upstream", out_bad["action"])

            rc_up_loc, out_up_loc = fh.handle_publish_feedback(
                argparse.Namespace(
                    disposition="local_guidance",
                    scope="upstream_general",
                    skill_name="writing-plans",
                    title="Mismatched scope",
                ),
                contract=contract,
                transport=transport,
            )
            self.assertEqual(1, rc_up_loc)
            self.assertEqual("scope_blocked", out_up_loc["status"])
            self.assertEqual([], transport.calls)

            # 4. repo_local discovers AGENTS.md + CLAUDE.md, proposes dry-run approval card without writing
            local_args = dict(
                disposition="auto",
                scope="repo_local",
                skill_name="writing-plans",
                title="Keep synthetic fixtures under tests/fixtures",
                finding_summary="This repo stores offline test payloads under tests/fixtures.",
                recommendation="Put new offline test payloads under tests/fixtures rather than inline strings.",
                scope_rationale="Specific to this repository's directory layout.",
                workspace_dir=target_repo,
            )
            rc_dry, out_dry = fh.handle_publish_feedback(
                argparse.Namespace(write_local_guidance=False, **local_args),
                contract=contract,
                transport=transport,
            )
            self.assertEqual(1, rc_dry)
            self.assertEqual("approval_required", out_dry["status"])
            self.assertEqual("request_local_guidance_approval", out_dry["action"])
            self.assertTrue(out_dry["discovered_targets"]["has_paired_agents_claude"])
            self.assertIn("AGENTS.md", out_dry["recommendation_card"])
            self.assertIn("CLAUDE.md", out_dry["recommendation_card"])
            self.assertIn("What we recommend:", out_dry["approval_request"])
            self.assertFalse((target_repo / ".agents" / "local-lessons.md").exists())
            self.assertEqual([], transport.calls)

            # 5. Approved write persists lesson cleanly and repeat run deduplicates idempotently
            rc_write, out_write = fh.handle_publish_feedback(
                argparse.Namespace(write_local_guidance=True, **local_args),
                contract=contract,
                transport=transport,
            )
            self.assertEqual(0, rc_write)
            self.assertEqual("recorded_local_guidance", out_write["action"])
            lessons_file = target_repo / ".agents" / "local-lessons.md"
            self.assertTrue(lessons_file.is_file())
            first_content = lessons_file.read_text(encoding="utf-8")
            self.assertIn("Keep synthetic fixtures under tests/fixtures", first_content)

            rc_dup, out_dup = fh.handle_publish_feedback(
                argparse.Namespace(write_local_guidance=True, **local_args),
                contract=contract,
                transport=transport,
            )
            self.assertEqual(0, rc_dup)
            self.assertEqual("linked_existing_local_guidance", out_dup["action"])
            self.assertTrue(out_dup["reused_existing"])
            self.assertEqual(first_content, lessons_file.read_text(encoding="utf-8"))

            # 6. Private content blocked without echoing raw secret values (including direct store API, skill_name, lesson_id)
            sample_home = "/" + "Users" + "/demo/secret-dir"
            rc_priv, out_priv = fh.handle_publish_feedback(
                argparse.Namespace(
                    write_local_guidance=True,
                    **{**local_args, "title": "Private path test", "recommendation": f"Avoid {sample_home}"},
                ),
                contract=contract,
                transport=transport,
            )
            self.assertEqual(1, rc_priv)
            self.assertEqual("evidence_not_publishable", out_priv["status"])
            self.assertNotIn(sample_home, json.dumps(out_priv))

            direct_store = lg.MarkdownFileGuidanceStore(target_repo)
            synthetic_uuid = "-".join(("123e4567", "e89b", "12d3", "a456", "426614174000"))
            direct_priv = direct_store.record_lesson(
                lg.LocalLessonEntry(
                    lesson_id=synthetic_uuid,
                    title="UUID key leak check",
                    applies_when="Always",
                    guidance="Clean guidance body.",
                    skill_name="writing-plans",
                ),
                dry_run=True,
            )
            self.assertEqual("blocked_private_content", direct_priv["status"])
            self.assertNotIn("entry", direct_priv)
            self.assertNotIn(synthetic_uuid, json.dumps(direct_priv))

            # 6b. Non-ASCII titles, long shared-prefix titles, and multiline/### headings do not collide or corrupt parsing
            non_ascii_a = direct_store.record_lesson(
                lg.LocalLessonEntry(lesson_id="", title="設定ファイル検証ルール", applies_when="Always", guidance="First rule."),
                dry_run=False,
            )
            non_ascii_b = direct_store.record_lesson(
                lg.LocalLessonEntry(lesson_id="", title="ビルドキャッシュ管理手順", applies_when="Always", guidance="Second rule."),
                dry_run=False,
            )
            self.assertEqual("recorded", non_ascii_a["status"])
            self.assertEqual("recorded", non_ascii_b["status"])
            self.assertNotEqual(non_ascii_a["entry"]["lesson_id"], non_ascii_b["entry"]["lesson_id"])

            shared_prefix = "Always verify downstream contract schema invariants before "
            long_a = direct_store.record_lesson(
                lg.LocalLessonEntry(lesson_id="", title=shared_prefix + "alpha", applies_when="Always", guidance="Alpha rule."),
                dry_run=False,
            )
            long_b = direct_store.record_lesson(
                lg.LocalLessonEntry(lesson_id="", title=shared_prefix + "beta", applies_when="Always", guidance="Beta rule."),
                dry_run=False,
            )
            self.assertEqual("recorded", long_a["status"])
            self.assertEqual("recorded", long_b["status"])
            self.assertNotEqual(long_a["entry"]["lesson_id"], long_b["entry"]["lesson_id"])

            count_before = len(direct_store.list_lessons())
            multiline_res = direct_store.record_lesson(
                lg.LocalLessonEntry(
                    lesson_id="",
                    title="Multiline\ntitle check",
                    applies_when="When editing\n### Fake heading",
                    guidance="Line one.\n### Spurious heading\nLine two.",
                ),
                dry_run=False,
            )
            self.assertEqual("recorded", multiline_res["status"])
            self.assertEqual(count_before + 1, len(direct_store.list_lessons()))

            # 6c. CLAUDE.md-only repo reports discovered guidance instead of claiming none was found
            claude_only_repo = tmp_path / "claude-only-app"
            claude_only_repo.mkdir()
            (claude_only_repo / "CLAUDE.md").write_text("# Claude rules\n", encoding="utf-8")
            disc_claude = lg.discover_local_guidance_targets(claude_only_repo)
            self.assertNotIn("No existing repo guidance file was detected", disc_claude["recommendation_reason"])

            # 7. Size cap exceeded blocked cleanly; zero or negative max_bytes rejected instead of defaulting
            small_contract = json.loads(json.dumps(contract))
            small_contract["local_guidance"]["max_bytes"] = 200
            rc_cap, out_cap = fh.handle_publish_feedback(
                argparse.Namespace(
                    write_local_guidance=True,
                    **{**local_args, "title": "Oversized entry", "recommendation": "word " * 80},
                ),
                contract=small_contract,
                transport=transport,
            )
            self.assertEqual(1, rc_cap)
            self.assertEqual("blocked_local_guidance_size_cap", out_cap["action"])
            for bad_cap in (0, -10):
                with self.assertRaisesRegex(ValueError, "max_bytes must be a positive integer"):
                    lg.resolve_guidance_store(target_repo, config={"max_bytes": bad_cap})

            # 8. Containment, directory/.git refusal, symlink escape, plugin-repo refusal, and memory_service refusal
            for bad_rel in ("../escape.md", ".", "", ".agents", ".git/config"):
                with self.assertRaises(ValueError, msg=f"expected ValueError for {bad_rel!r}"):
                    lg.MarkdownFileGuidanceStore(target_repo, bad_rel)

            outside = tmp_path / "outside.md"
            outside.write_text("# outside\n", encoding="utf-8")
            sym = target_repo / ".agents" / "escape-link.md"
            try:
                os.symlink(outside, sym)
            except (OSError, NotImplementedError):
                pass
            else:
                with self.assertRaises(ValueError):
                    lg.MarkdownFileGuidanceStore(target_repo, ".agents/escape-link.md")

            plugin_repo = tmp_path / "owning-plugin-repo"
            plugin_repo.mkdir()
            sub_in_plugin = plugin_repo / "nested"
            sub_in_plugin.mkdir()
            with self.assertRaises(ValueError):
                lg.MarkdownFileGuidanceStore(
                    sub_in_plugin,
                    ".agents/local-lessons.md",
                    owning_plugin_repo_root=plugin_repo,
                )

            with self.assertRaisesRegex(ValueError, "memory_service backend is not configured"):
                lg.resolve_guidance_store(target_repo, backend="memory_service")

            cli_mem = _run_helper(
                "publish-feedback",
                "--scope", "repo_local",
                "--title", "Local lesson",
                "--workspace-dir", str(target_repo),
                "--local-guidance-backend", "memory_service",
            )
            self.assertEqual(2, cli_mem.returncode)
            self.assertIn("memory_service backend is not configured", cli_mem.stderr)

    def test_eval_receipt_gate_strict_validation_downgrade_and_script_bypass(self):
        import argparse
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "feedback_handoff_eval_gate_test", SKILL_ROOT / "scripts" / "feedback_handoff.py"
        )
        fh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fh)
        contract = json.loads((SKILL_ROOT / "contract-v1.json").read_text(encoding="utf-8"))

        class _Transport(fh.PublicationTransport):
            def __init__(self):
                self.prs = []
                self.issues = []

            def list_open_prs(self, repo):
                return list(self.prs)

            def list_open_issues(self, repo):
                return list(self.issues)

            def create_pr(self, repo, *, title, body, head, base):
                pr = {"number": 101, "title": title, "url": f"https://github.com/{repo}/pull/101", "headRefName": head, "body": body}
                self.prs.append(pr)
                return pr

            def create_issue(self, repo, *, title, body):
                issue = {"number": 201, "title": title, "url": f"https://github.com/{repo}/issues/201", "body": body}
                self.issues.append(issue)
                return issue

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            b_sha = "a" * 64
            a_sha = "b" * 64

            def _write_gate(name: str, *, change_kind: str = "prose", markdown_changed: bool = True, delta_bytes: int = 10) -> Path:
                p = tmp_path / name
                p.write_text(
                    json.dumps(
                        {
                            "passed": True,
                            "scope": "upstream_general",
                            "change_kind": change_kind,
                            "markdown_changed": markdown_changed,
                            "non_markdown_changed": not markdown_changed,
                            "before_sha256": b_sha,
                            "after_sha256": a_sha,
                            "delta_bytes": delta_bytes,
                            "after_bytes": 4000,
                            "violations": [],
                        }
                    ),
                    encoding="utf-8",
                )
                return p

            def _write_eval(name: str, *, tamper: bool = False, **overrides) -> Path:
                body = {
                    "schema_version": 1,
                    "receipt_kind": "checkpoint_replay_suite",
                    "skill_name": "writing-goals",
                    "comparison_mode": "prompt_or_skill_only",
                    "baseline_id": "base",
                    "candidate_id": "cand",
                    "baseline_bundle_sha256": b_sha,
                    "candidate_bundle_sha256": a_sha,
                    "checkpoint_count": 3,
                    "min_trials_per_checkpoint": 2,
                    "min_judges_per_checkpoint": 2,
                    "improved_checkpoints": 1,
                    "regressed_checkpoints": 0,
                    "tied_checkpoints": 2,
                    "deterministic_regressions": 0,
                    "criterion_regressions": 0,
                    "net_mean_score_delta": 0.2,
                    "verdict": "improved",
                }
                body.update(overrides)
                body["receipt_sha256"] = ("0" * 64) if tamper else fh._sha256_json(body)
                p = tmp_path / name
                p.write_text(json.dumps(body), encoding="utf-8")
                return p

            prose_gate = _write_gate("prose-gate.json", delta_bytes=12)
            compress_gate = _write_gate("compress-gate.json", delta_bytes=-24)
            script_gate = _write_gate("script-gate.json", change_kind="script_or_contract", markdown_changed=False, delta_bytes=0)

            base_kwargs = dict(
                scope="upstream_general",
                skill_name="writing-goals",
                repo="org-demo/plugin-p",
                base_branch="main",
                title="fix(writing-goals): preserve rollback evidence",
                finding_summary="Candidate preserved rollback evidence across checkpoints.",
                artifact_diff="Baseline dropped failing diff before rollback; candidate captured it.",
                regression_check="test_writing_goals.py passed",
                publish_authorized=True,
            )

            # 1. Explicit ready_edit prose PR without --eval-receipt -> eval_gate_failed
            t1 = _Transport()
            rc_missing, out_missing = fh.handle_publish_feedback(
                argparse.Namespace(disposition="ready_edit", edit_gate_receipt=prose_gate, eval_receipt=None, **base_kwargs),
                contract=contract,
                transport=t1,
            )
            self.assertEqual(1, rc_missing)
            self.assertEqual("eval_gate_failed", out_missing["status"])
            self.assertEqual([], t1.prs)

            # 2. disposition='auto' downgrades ONLY missing --eval-receipt to needs_experiment;
            #    explicit tampered or regressed receipts ALWAYS fail closed!
            t_auto = _Transport()
            rc_auto, out_auto = fh.handle_publish_feedback(
                argparse.Namespace(disposition="auto", edit_gate_receipt=prose_gate, eval_receipt=None, **base_kwargs),
                contract=contract,
                transport=t_auto,
            )
            self.assertEqual(0, rc_auto)
            self.assertEqual("opened_issue", out_auto["action"])
            self.assertEqual("needs_experiment", out_auto["disposition"])
            self.assertEqual(1, len(t_auto.issues))
            self.assertEqual(0, len(t_auto.prs))

            for fail_label, bad_ev in (
                ("tampered", _write_eval("e_auto_tamper.json", tamper=True)),
                ("regressed", _write_eval("e_auto_reg.json", regressed_checkpoints=1, verdict="regressed")),
            ):
                with self.subTest(auto_fail_closed=fail_label):
                    t_af = _Transport()
                    rc_af, out_af = fh.handle_publish_feedback(
                        argparse.Namespace(disposition="auto", edit_gate_receipt=prose_gate, eval_receipt=bad_ev, **base_kwargs),
                        contract=contract,
                        transport=t_af,
                    )
                    self.assertEqual(1, rc_af, out_af)
                    self.assertEqual("eval_gate_failed", out_af["status"])
                    self.assertEqual([], t_af.issues)
                    self.assertEqual([], t_af.prs)

            # 3. Every invalid eval receipt case fails closed with eval_gate_failed
            bad_cases = (
                ("tampered", _write_eval("e_tamper.json", tamper=True), prose_gate),
                ("bad_schema", _write_eval("e_schema.json", schema_version=2), prose_gate),
                ("bad_verdict", _write_eval("e_verdict.json", verdict="unknown"), prose_gate),
                ("non_numeric", _write_eval("e_str.json", checkpoint_count="three"), prose_gate),
                ("negative_count", _write_eval("e_neg.json", deterministic_regressions=-1), prose_gate),
                ("criterion_drop", _write_eval("e_drop.json", max_criterion_drop=0.25), prose_gate),
                ("too_few_checkpoints", _write_eval("e_cp2.json", checkpoint_count=2), prose_gate),
                ("too_few_trials", _write_eval("e_t1.json", min_trials_per_checkpoint=1), prose_gate),
                ("zero_judges", _write_eval("e_j0.json", min_judges_per_checkpoint=0), prose_gate),
                ("one_judge", _write_eval("e_j1.json", min_judges_per_checkpoint=1), prose_gate),
                ("baseline_sha_mismatch", _write_eval("e_bsha.json", baseline_bundle_sha256="c" * 64), prose_gate),
                ("candidate_sha_mismatch", _write_eval("e_csha.json", candidate_bundle_sha256="d" * 64), prose_gate),
                ("regressed_checkpoint", _write_eval("e_reg.json", regressed_checkpoints=1, verdict="regressed"), prose_gate),
                ("cross_harness_mode", _write_eval("e_mode.json", comparison_mode="cross_harness_config"), prose_gate),
                (
                    "non_compression_tie",
                    _write_eval("e_tie.json", improved_checkpoints=0, net_mean_score_delta=0.0, verdict="tied"),
                    prose_gate,
                ),
            )
            for label, ev_path, gate_path in bad_cases:
                with self.subTest(bad_eval=label):
                    tb = _Transport()
                    rc_b, out_b = fh.handle_publish_feedback(
                        argparse.Namespace(disposition="ready_edit", edit_gate_receipt=gate_path, eval_receipt=ev_path, **base_kwargs),
                        contract=contract,
                        transport=tb,
                    )
                    self.assertEqual(1, rc_b, out_b)
                    self.assertEqual("eval_gate_failed", out_b["status"])
                    self.assertEqual([], tb.prs)

            # 4. Pure compression tie (delta_bytes < 0, zero regressions) and deterministic-only improvement pass
            tie_eval = _write_eval(
                "e_compress_tie.json",
                improved_checkpoints=0,
                tied_checkpoints=3,
                regressed_checkpoints=0,
                net_mean_score_delta=0.0,
                verdict="tied",
            )
            t_comp = _Transport()
            rc_comp, out_comp = fh.handle_publish_feedback(
                argparse.Namespace(disposition="ready_edit", edit_gate_receipt=compress_gate, eval_receipt=tie_eval, **base_kwargs),
                contract=contract,
                transport=t_comp,
            )
            self.assertEqual(0, rc_comp, out_comp)
            self.assertEqual("opened_pr", out_comp["action"])

            det_imp_eval = _write_eval(
                "e_det_imp.json",
                improved_checkpoints=1,
                tied_checkpoints=2,
                regressed_checkpoints=0,
                deterministic_improvements=1,
                net_mean_score_delta=0.0,
                verdict="improved",
            )
            t_det = _Transport()
            rc_det, out_det = fh.handle_publish_feedback(
                argparse.Namespace(disposition="ready_edit", edit_gate_receipt=prose_gate, eval_receipt=det_imp_eval, **base_kwargs),
                contract=contract,
                transport=t_det,
            )
            self.assertEqual(0, rc_det, out_det)
            self.assertEqual("opened_pr", out_det["action"])

            # 4b. Edit-gate receipt missing upstream_general scope fails closed; mixed prose+script PR requires --regression-check
            no_scope_gate = tmp_path / "no-scope-gate.json"
            no_scope_gate.write_text(
                json.dumps({"passed": True, "change_kind": "prose", "before_sha256": b_sha, "after_sha256": a_sha, "violations": []}),
                encoding="utf-8",
            )
            rc_ns, out_ns = fh.handle_publish_feedback(
                argparse.Namespace(disposition="ready_edit", edit_gate_receipt=no_scope_gate, eval_receipt=det_imp_eval, **base_kwargs),
                contract=contract,
                transport=_Transport(),
            )
            self.assertEqual(1, rc_ns)
            self.assertEqual("edit_gate_failed", out_ns["status"])

            mixed_gate = tmp_path / "mixed-gate.json"
            mixed_gate.write_text(
                json.dumps(
                    {
                        "passed": True,
                        "scope": "upstream_general",
                        "change_kind": "prose",
                        "markdown_changed": True,
                        "non_markdown_changed": True,
                        "before_sha256": b_sha,
                        "after_sha256": a_sha,
                        "delta_bytes": 10,
                        "after_bytes": 4000,
                        "violations": [],
                    }
                ),
                encoding="utf-8",
            )
            rc_mix, out_mix = fh.handle_publish_feedback(
                argparse.Namespace(
                    disposition="ready_edit",
                    edit_gate_receipt=mixed_gate,
                    eval_receipt=det_imp_eval,
                    **{**base_kwargs, "regression_check": ""},
                ),
                contract=contract,
                transport=_Transport(),
            )
            self.assertEqual(1, rc_mix)
            self.assertEqual("blocked_missing_pr_evidence", out_mix["action"])

            # 5. script_or_contract bypasses --eval-receipt when --regression-check is given, blocks when missing
            t_script = _Transport()
            rc_sc_ok, out_sc_ok = fh.handle_publish_feedback(
                argparse.Namespace(disposition="ready_edit", edit_gate_receipt=script_gate, eval_receipt=None, **base_kwargs),
                contract=contract,
                transport=t_script,
            )
            self.assertEqual(0, rc_sc_ok, out_sc_ok)
            self.assertEqual("opened_pr", out_sc_ok["action"])

            rc_sc_miss, out_sc_miss = fh.handle_publish_feedback(
                argparse.Namespace(
                    disposition="ready_edit",
                    edit_gate_receipt=script_gate,
                    eval_receipt=None,
                    **{**base_kwargs, "regression_check": ""},
                ),
                contract=contract,
                transport=_Transport(),
            )
            self.assertEqual(1, rc_sc_miss)
            self.assertEqual("blocked_missing_pr_evidence", out_sc_miss["action"])

            # 6. Optional --behavior-compare-receipt blocks on regression and cannot replace --eval-receipt
            good_eval = _write_eval("e_good.json")
            bad_beh = tmp_path / "beh_bad.json"
            bad_beh.write_text(json.dumps({"verdict": "regressed", "pass_regressions": ["case_1"]}), encoding="utf-8")
            good_beh = tmp_path / "beh_good.json"
            good_beh.write_text(json.dumps({"verdict": "pareto_improved", "pass_regressions": []}), encoding="utf-8")

            rc_beh_bad, out_beh_bad = fh.handle_publish_feedback(
                argparse.Namespace(
                    disposition="ready_edit",
                    edit_gate_receipt=prose_gate,
                    eval_receipt=good_eval,
                    behavior_compare_receipt=bad_beh,
                    **base_kwargs,
                ),
                contract=contract,
                transport=_Transport(),
            )
            self.assertEqual(1, rc_beh_bad)
            self.assertEqual("eval_gate_failed", out_beh_bad["status"])

            rc_beh_only, out_beh_only = fh.handle_publish_feedback(
                argparse.Namespace(
                    disposition="ready_edit",
                    edit_gate_receipt=prose_gate,
                    eval_receipt=None,
                    behavior_compare_receipt=good_beh,
                    **base_kwargs,
                ),
                contract=contract,
                transport=_Transport(),
            )
            self.assertEqual(1, rc_beh_only)
            self.assertEqual("eval_gate_failed", out_beh_only["status"])

    def test_find_matching_item_strict_salient_title_matching(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "feedback_handoff_matcher_test", SKILL_ROOT / "scripts" / "feedback_handoff.py"
        )
        fh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fh)

        # 1. Body-only and generic workflow overlap must NOT produce false matches
        unrelated_issues = [
            {
                "number": 35,
                "title": "Audit sibling files before deleting",
                "url": "https://github.com/org-demo/plugin-p/issues/35",
                "body": "writing-goals plan check audit verify rule contract evidence scope bound stage",
            },
            {
                "number": 37,
                "title": "Isolate test fixtures from stale cache",
                "url": "https://github.com/org-demo/plugin-p/issues/37",
                "body": "writing-goals preserve rollback evidence before reverting failed edits in workflow",
            },
        ]
        m_none = fh.find_matching_item(
            unrelated_issues,
            kind="issue",
            marker_prefix="sparring-feedback-key:",
            feedback_key="writing-goals:preserve-rollback-evidence",
            branch_name=None,
            skill_name="writing-goals",
            title="fix(writing-goals): preserve rollback evidence before reverting",
            finding_summary="Audit sibling files and isolate test fixtures during plan check verify workflow.",
        )
        self.assertIsNone(m_none)

        # 1b. Cross-skill exact_title collision must NOT match across different skills
        other_skill_items = [
            {
                "number": 41,
                "title": "fix(writing-plans): omit inapplicable boilerplate",
                "url": "https://github.com/org-demo/plugin-p/issues/41",
                "body": "Applies to writing-plans only.",
            }
        ]
        m_cross = fh.find_matching_item(
            other_skill_items,
            kind="issue",
            marker_prefix="sparring-feedback-key:",
            feedback_key="writing-goals:omit-inapplicable-boilerplate",
            branch_name=None,
            skill_name="writing-goals",
            title="fix(writing-goals): omit inapplicable boilerplate",
            finding_summary="",
        )
        self.assertIsNone(m_cross)

        # 2. Exact rational 2/3 boundary (2 shared out of 3 union salient tokens) matches; 2/4 does not
        two_of_three = [
            {
                "number": 51,
                "title": "fix(writing-goals): preserve rollback snapshots",
                "url": "https://github.com/org-demo/plugin-p/issues/51",
                "body": "writing-goals",
            }
        ]
        m_2_3 = fh.find_matching_item(
            two_of_three,
            kind="issue",
            marker_prefix="sparring-feedback-key:",
            feedback_key="writing-goals:other",
            branch_name=None,
            skill_name="writing-goals",
            title="feat(writing-goals): preserve rollback",
            finding_summary="",
        )
        self.assertIsNotNone(m_2_3)
        self.assertEqual(51, m_2_3["number"])
        self.assertEqual("title_salient_overlap", m_2_3["match_reason"])

        two_of_four = [
            {
                "number": 52,
                "title": "fix(writing-goals): preserve rollback snapshots archive",
                "url": "https://github.com/org-demo/plugin-p/issues/52",
                "body": "writing-goals",
            }
        ]
        m_2_4 = fh.find_matching_item(
            two_of_four,
            kind="issue",
            marker_prefix="sparring-feedback-key:",
            feedback_key="writing-goals:other",
            branch_name=None,
            skill_name="writing-goals",
            title="feat(writing-goals): preserve rollback",
            finding_summary="",
        )
        self.assertIsNone(m_2_4)

        # 3. Best candidate ranking prefers higher Jaccard even with higher issue number
        ranked_items = [
            {
                "number": 10,
                "title": "fix(writing-goals): preserve rollback diagnostics extra",
                "url": "https://github.com/org-demo/plugin-p/issues/10",
                "body": "writing-goals",
            },
            {
                "number": 99,
                "title": "feat(writing-goals): preserve rollback diagnostics",
                "url": "https://github.com/org-demo/plugin-p/issues/99",
                "body": "writing-goals",
            },
        ]
        m_best = fh.find_matching_item(
            ranked_items,
            kind="issue",
            marker_prefix="sparring-feedback-key:",
            feedback_key="writing-goals:other",
            branch_name=None,
            skill_name="writing-goals",
            title="chore(writing-goals): preserve rollback diagnostics",
            finding_summary="",
        )
        self.assertIsNotNone(m_best)
        self.assertEqual(99, m_best["number"])
        self.assertEqual("exact_title", m_best["match_reason"])

        # 4. Ranking among non-exact title_salient_overlap candidates picks highest Jaccard
        m_rank = fh.find_matching_item(
            [
                {
                    "number": 12,
                    "title": "fix(writing-goals): preserve rollback diagnostics archive",
                    "url": "https://github.com/org-demo/plugin-p/issues/12",
                    "body": "writing-goals",
                },
                {
                    "number": 88,
                    "title": "fix(writing-goals): preserve rollback diagnostics",
                    "url": "https://github.com/org-demo/plugin-p/issues/88",
                    "body": "writing-goals",
                },
            ],
            kind="issue",
            marker_prefix="sparring-feedback-key:",
            feedback_key="writing-goals:other",
            branch_name=None,
            skill_name="writing-goals",
            title="fix(writing-goals): preserve rollback diagnostics bundle",
            finding_summary="",
        )
        self.assertIsNotNone(m_rank)
        self.assertEqual(88, m_rank["number"])
        self.assertEqual("title_salient_overlap", m_rank["match_reason"])

        # 5. Exact headRefName match still works for PRs
        m_branch = fh.find_matching_item(
            [
                {
                    "number": 77,
                    "title": "Unrelated title",
                    "url": "https://github.com/org-demo/plugin-p/pull/77",
                    "headRefName": "skill-feedback/writing-goals/rollback",
                    "body": "",
                }
            ],
            kind="pr",
            marker_prefix="sparring-feedback-key:",
            feedback_key="writing-goals:other",
            branch_name="skill-feedback/writing-goals/rollback",
            skill_name="writing-goals",
            title="Something else",
            finding_summary="",
        )
        self.assertIsNotNone(m_branch)
        self.assertEqual(77, m_branch["number"])
        self.assertEqual("head_branch", m_branch["match_reason"])

    def test_init_constrains_control_and_treatment_prompts_to_stage_deliverable(self):
        contract = json.loads((SKILL_ROOT / "contract-v1.json").read_text(encoding="utf-8"))
        deliverables = contract["worker_isolation"]["stage_deliverables"]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            brief = tmp_path / "brief.md"
            brief.write_text("Perform a read-only audit of helper error exits.\n", encoding="utf-8")
            work = tmp_path / "spar"
            for stage in contract["stages"]:
                expected = deliverables[stage]
                self.assertTrue(isinstance(expected, str) and expected.strip())
                with self.subTest(stage=stage):
                    r_init = _run_helper(
                        "init",
                        "--work-dir", str(work),
                        "--stage", stage,
                        "--skill-dir", str(PLUGIN_ROOT / "skills" / "writing-plans"),
                        "--brief", str(brief),
                        "--harness", "antigravity",
                        "--worker-model", "claude-sonnet-4-6",
                        "--round-id", f"round-{stage}",
                    )
                    self.assertEqual(0, r_init.returncode, r_init.stderr)
                    packet = json.loads(r_init.stdout)
                    self.assertIn(expected, packet["control_prompt"])
                    self.assertIn(expected, packet["treatment_prompt"])
                    if stage in ("plan", "goal", "review"):
                        self.assertIn("Do NOT", packet["control_prompt"])
                        self.assertIn("modify repository files", packet["control_prompt"])
                    elif stage == "execute":
                        self.assertIn("Execute the scoped work", packet["control_prompt"])

    def test_file_backed_judge_artifacts_wrap_role_banners_and_fail_on_candidate_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            brief = tmp_path / "brief.md"
            brief.write_text("# Brief Heading\nEvaluate two plans cleanly.\n", encoding="utf-8")
            ctx = tmp_path / "promoted-plan.md"
            ctx.write_text("# Promoted Context\nContext line 2\nContext line 3\n", encoding="utf-8")
            late = tmp_path / "late-ref.md"
            late.write_text("# Late Ref\nExtra note.\n", encoding="utf-8")

            work = tmp_path / "spar"
            r_init = _run_helper(
                "init",
                "--work-dir", str(work),
                "--stage", "goal",
                "--skill-dir", str(PLUGIN_ROOT / "skills" / "writing-goals"),
                "--brief", str(brief),
                "--harness", "antigravity",
                "--worker-model", "claude-sonnet-4-6",
                "--round-id", "g-wrap",
                "--context-file", str(ctx),
            )
            self.assertEqual(0, r_init.returncode, r_init.stderr)
            round_dir = work / "g-wrap"
            ctrl = round_dir / "control.md"
            treat = round_dir / "treatment.md"
            ctrl_text = "# Short Option\nRun tests without trailing newline"
            treat_text = "# Detailed Goal\nLine 2\nLine 3\nLine 4\n"
            ctrl.write_text(ctrl_text, encoding="utf-8")
            treat.write_text(treat_text, encoding="utf-8")

            r_anon = _run_helper(
                "anonymize",
                "--round-dir", str(round_dir),
                "--control-file", str(ctrl),
                "--treatment-file", str(treat),
                "--seed", "7",
            )
            self.assertEqual(0, r_anon.returncode, r_anon.stderr)
            anon_data = json.loads(r_anon.stdout)
            bundle_tag = anon_data["artifacts_sha256"][:12]

            r_jp = _run_helper("judge-packet", "--round-dir", str(round_dir), "--judge-model", "claude-sonnet-4-6", "--context-file", str(late))
            self.assertEqual(0, r_jp.returncode, r_jp.stderr)
            jp_meta = json.loads(r_jp.stdout)
            self.assertLess(jp_meta["max_prompt_bytes"], 12000)

            packets = json.loads((round_dir / "judge-packets.json").read_text(encoding="utf-8"))
            judge_dir = round_dir / "blinded" / "judge-files"
            self.assertEqual(str(judge_dir.resolve()), packets["judge_files_dir"])

            # Wrapped files carry unmistakable line-1 opening banners & closing banners while raw blinded/ stays untouched
            wrapped_specs = (
                ("SHARED BRIEF", "brief.md", judge_dir / "brief.md", round_dir / "blinded" / "brief.md", 2),
                ("CANDIDATE X", "candidate-X.md", judge_dir / "candidate-X.md", round_dir / "blinded" / "candidate-X.md", None),
                ("CANDIDATE Y", "candidate-Y.md", judge_dir / "candidate-Y.md", round_dir / "blinded" / "candidate-Y.md", None),
                ("CONTEXT (promoted-plan.md)", "promoted-plan.md", judge_dir / "context" / "promoted-plan.md", round_dir / "blinded" / "context" / "promoted-plan.md", 3),
                ("CONTEXT (late-ref.md)", "late-ref.md", judge_dir / "context" / "late-ref.md", round_dir / "blinded" / "context" / "late-ref.md", 2),
            )
            prompt = packets["requests"][0]["prompt"]
            self.assertIn("verify line-1 banners before attributing headings/lines", prompt.lower())
            self.assertIn("read sequentially", prompt.lower())

            for role, name, w_path, raw_path, expected_lines in wrapped_specs:
                raw_content = raw_path.read_text(encoding="utf-8")
                self.assertFalse(raw_content.startswith("=== SPARRING ARTIFACT:"))
                lines = w_path.read_text(encoding="utf-8").splitlines()
                line_count = len(raw_content.splitlines()) if expected_lines is None else expected_lines
                self.assertTrue(lines[0].startswith(f"=== SPARRING ARTIFACT: {role} | file={name} | content_lines={line_count} |"))
                self.assertIn(f"| bundle={bundle_tag} ===", lines[0])
                self.assertEqual(f"=== END SPARRING ARTIFACT: {role} | file={name} | bundle={bundle_tag} ===", lines[-1])
                self.assertEqual(raw_content.splitlines(), lines[1:-1])
                self.assertIn(str(w_path.resolve()), prompt)
                self.assertIn(f"({line_count} lines)", prompt)

            # Re-running judge-packet without --context-file removes stale late wrapped files
            r_jp2 = _run_helper("judge-packet", "--round-dir", str(round_dir), "--judge-model", "claude-sonnet-4-6")
            self.assertEqual(0, r_jp2.returncode, r_jp2.stderr)
            self.assertFalse((judge_dir / "context" / "late-ref.md").exists())
            self.assertTrue((judge_dir / "context" / "promoted-plan.md").is_file())

            # Inline mode leaves integrity instruction out and remains unaffected
            r_inline = _run_helper("judge-packet", "--round-dir", str(round_dir), "--judge-model", "claude-sonnet-4-6", "--inline")
            self.assertEqual(0, r_inline.returncode, r_inline.stderr)
            inline_packets = json.loads((round_dir / "judge-packets.json").read_text(encoding="utf-8"))
            self.assertNotIn("judge_files_dir", inline_packets)
            self.assertNotIn("=== SPARRING ARTIFACT:", inline_packets["requests"][0]["prompt"])

            # Tampering with candidate-X.md fails closed with exit 2
            (round_dir / "blinded" / "candidate-X.md").write_text("tampered\n", encoding="utf-8")
            r_tamper = _run_helper("judge-packet", "--round-dir", str(round_dir), "--judge-model", "claude-sonnet-4-6")
            self.assertEqual(2, r_tamper.returncode)

    def test_explicit_worker_and_judge_model_enforcement(self):
        self.assertLessEqual(len((SKILL_ROOT / "SKILL.md").read_bytes()), 8192)
        for name in ("claude-code.md", "codex.md", "antigravity.md"):
            text = (SKILL_ROOT / "references" / name).read_text(encoding="utf-8")
            self.assertIn("--worker-model", text)
            self.assertIn("--judge-model", text)
            self.assertNotIn("retaining the parent model", text)
            self.assertNotIn("inheriting the parent model", text)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            brief = tmp_path / "brief.md"
            brief.write_text("Evaluate explicit model enforcement.\n", encoding="utf-8")
            work = tmp_path / "spar"

            # Missing --worker-model fails closed (argparse exit 2)
            r_missing_worker = _run_helper(
                "init",
                "--work-dir", str(work),
                "--stage", "plan",
                "--skill-dir", str(PLUGIN_ROOT / "skills" / "writing-plans"),
                "--brief", str(brief),
                "--harness", "codex",
                "--round-id", "m-missing",
            )
            self.assertEqual(2, r_missing_worker.returncode)

            bad_names = (
                "auto",
                "default",
                "inherit",
                "inherited",
                "parent",
                "same",
                "claude",
                "claude-code",
                "codex",
                "antigravity",
                "agy",
                "openai",
                "anthropic",
                "google",
                "inherit:",
                "inherit:codex",
                "inherit:inherit:gemini-2.5-pro",
                "-bad-model",
                "claude-sonnet-4-6\ninjected",
            )
            for bad in bad_names:
                with self.subTest(bad_worker_model=bad):
                    r_bad = _run_helper(
                        "init",
                        "--work-dir", str(work),
                        "--stage", "plan",
                        "--skill-dir", str(PLUGIN_ROOT / "skills" / "writing-plans"),
                        "--brief", str(brief),
                        "--harness", "codex",
                        "--worker-model", bad,
                        "--round-id", "m-bad",
                    )
                    self.assertEqual(2, r_bad.returncode)

            r_ok = _run_helper(
                "init",
                "--work-dir", str(work),
                "--stage", "plan",
                "--skill-dir", str(PLUGIN_ROOT / "skills" / "writing-plans"),
                "--brief", str(brief),
                "--harness", "antigravity",
                "--worker-model", "inherit:gemini-2.5-pro",
                "--worker-reasoning-effort", "high",
                "--round-id", "m-ok",
            )
            self.assertEqual(0, r_ok.returncode, r_ok.stderr)
            round_dir = work / "m-ok"
            round_meta = json.loads((round_dir / "round.json").read_text(encoding="utf-8"))
            self.assertEqual("inherit:gemini-2.5-pro", round_meta["worker_model"])
            self.assertEqual("high", round_meta["worker_reasoning_effort"])
            wp_meta = json.loads((round_dir / "worker-packets.json").read_text(encoding="utf-8"))
            self.assertEqual("inherit:gemini-2.5-pro", wp_meta["worker_model"])

            ctrl = round_dir / "control.md"
            treat = round_dir / "treatment.md"
            ctrl.write_text("# Control\nStep 1.\n", encoding="utf-8")
            treat.write_text("# Treatment\nStep 1 with check.\n", encoding="utf-8")
            r_anon = _run_helper(
                "anonymize",
                "--round-dir", str(round_dir),
                "--control-file", str(ctrl),
                "--treatment-file", str(treat),
                "--seed", "5",
            )
            self.assertEqual(0, r_anon.returncode, r_anon.stderr)

            # Missing or disallowed --judge-model fails closed
            self.assertEqual(2, _run_helper("judge-packet", "--round-dir", str(round_dir)).returncode)
            for bad in bad_names:
                with self.subTest(bad_judge_model=bad):
                    r_bad_j = _run_helper(
                        "judge-packet",
                        "--round-dir", str(round_dir),
                        "--judge-model", bad,
                    )
                    self.assertEqual(2, r_bad_j.returncode)

            r_jp = _run_helper(
                "judge-packet",
                "--round-dir", str(round_dir),
                "--judge-model", "gpt-5.3-codex",
                "--judge-reasoning-effort", "medium",
            )
            self.assertEqual(0, r_jp.returncode, r_jp.stderr)
            jp_doc = json.loads((round_dir / "judge-packets.json").read_text(encoding="utf-8"))
            self.assertEqual("gpt-5.3-codex", jp_doc["judge_model"])
            self.assertEqual("medium", jp_doc["judge_reasoning_effort"])

            resp_path = round_dir / "responses.json"
            resp_path.write_text(
                json.dumps(
                    [
                        {
                            "request_id": req["request_id"],
                            "artifacts_sha256": jp_doc["artifacts_sha256"],
                            "axis_a_winner": "X",
                            "axis_b_winner": "X",
                            "overall_winner": "X",
                            "candidate_x_defects": [],
                            "candidate_y_defects": [],
                            "concrete_skill_gaps": [],
                            "unchecked": [],
                        }
                        for req in jp_doc["requests"]
                    ]
                ),
                encoding="utf-8",
            )

            # unblind-score succeeds and records full model metadata
            r_un = _run_helper("unblind-score", "--round-dir", str(round_dir), "--responses-file", str(resp_path))
            self.assertEqual(0, r_un.returncode, r_un.stderr)
            verdict = json.loads((round_dir / "verdict.json").read_text(encoding="utf-8"))
            self.assertEqual(
                {
                    "worker": "inherit:gemini-2.5-pro",
                    "judge": "gpt-5.3-codex",
                    "worker_reasoning_effort": "high",
                    "judge_reasoning_effort": "medium",
                },
                verdict["models"],
            )

            # unblind-score fails closed if worker_model or judge_model is tampered or stripped
            orig_jp = (round_dir / "judge-packets.json").read_text(encoding="utf-8")
            bad_jp = json.loads(orig_jp)
            bad_jp["judge_model"] = "inherit"
            (round_dir / "judge-packets.json").write_text(json.dumps(bad_jp), encoding="utf-8")
            self.assertEqual(
                2,
                _run_helper("unblind-score", "--round-dir", str(round_dir), "--responses-file", str(resp_path)).returncode,
            )
            (round_dir / "judge-packets.json").write_text(orig_jp, encoding="utf-8")

            bad_round = dict(round_meta)
            bad_round["worker_model"] = "codex"
            (round_dir / "round.json").write_text(json.dumps(bad_round), encoding="utf-8")
            self.assertEqual(
                2,
                _run_helper("unblind-score", "--round-dir", str(round_dir), "--responses-file", str(resp_path)).returncode,
            )
            (round_dir / "round.json").unlink()
            self.assertEqual(
                2,
                _run_helper("unblind-score", "--round-dir", str(round_dir), "--responses-file", str(resp_path)).returncode,
            )


if __name__ == "__main__":
    unittest.main()
