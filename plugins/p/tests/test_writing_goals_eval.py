"""Draft-quality evaluation tests for `skills/writing-goals` across harnesses."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from retro_eval.catalog import load_rubric_catalogue
from retro_eval.goal_contracts import (
    DEFAULT_RUBRICS_PATH,
    RUBRIC_ID,
    GoalEvalScenario,
    build_goal_contract_judge,
    evaluate_goal_contract,
    run_goal_eval_suite,
    synthetic_goal_eval_suite,
)
from retro_eval.judge import JudgeCase


class _FakeExternalProvider:
    provider_id = "fake_external_provider"
    local = False

    def __init__(self, label="complete_contract"):
        self.label = label
        self.calls = 0

    def judge(self, request):
        self.calls += 1
        return {
            "label": self.label,
            "reason": "synthetic_provider_decision",
            "estimated_cost": 0.001,
        }


class WritingGoalsEvalSuiteTests(unittest.TestCase):
    def test_rubric_exists_and_matches_all_emitted_labels(self):
        catalogue = load_rubric_catalogue(DEFAULT_RUBRICS_PATH)
        by_id = {item.id: item for item in catalogue.rubrics}
        self.assertIn(RUBRIC_ID, by_id)
        rubric = by_id[RUBRIC_ID]

        suite = synthetic_goal_eval_suite()
        self.assertGreaterEqual(len(suite), 8)
        harnesses = {case.harness for case in suite}
        self.assertEqual({"claude", "codex", "antigravity"}, harnesses)

        for scenario in suite:
            evaluation = evaluate_goal_contract(scenario)
            with self.subTest(scenario=scenario.scenario_id):
                self.assertIn(evaluation.label, rubric.labels)

    def test_synthetic_suite_passes_direct_and_model_judge_both_directions(self):
        summary = run_goal_eval_suite()
        self.assertEqual(summary["rubric_id"], RUBRIC_ID)
        self.assertEqual(
            0,
            summary["mismatched"],
            f"Unexpected mismatches: {summary['mismatches']}",
        )
        self.assertEqual(summary["total"], summary["matched"])

        positive_count = sum(
            1 for r in summary["results"] if r["expected_label"] == "complete_contract"
        )
        negative_count = sum(
            1 for r in summary["results"] if r["expected_label"] != "complete_contract"
        )
        self.assertGreaterEqual(positive_count, 3)
        self.assertGreaterEqual(negative_count, 6)

    def test_abstains_on_unknown_harness_or_empty_contract(self):
        unknown = evaluate_goal_contract(
            GoalEvalScenario(
                scenario_id="bad_harness",
                harness="unknown_harness",
                contract_text="EVIDENCE: `pytest` exits 0.",
            )
        )
        self.assertEqual("ambiguous", unknown.label)
        self.assertFalse(unknown.passed)
        self.assertEqual(("invalid_harness",), tuple(d.code for d in unknown.defects))

        empty = evaluate_goal_contract(
            GoalEvalScenario(
                scenario_id="empty_text",
                harness="claude",
                contract_text="   ",
            )
        )
        self.assertEqual("ambiguous", empty.label)
        self.assertFalse(empty.passed)
        self.assertEqual(("empty_contract",), tuple(d.code for d in empty.defects))

    def test_detects_unreconciled_standing_release_rule(self):
        contract = (
            "EVIDENCE: `pytest tests/test_core.py` exits 0 with 0 failed.\n"
            "ARTIFACT: Updated `src/core.py`.\n"
            "CONSTRAINTS: Do not weaken tests.\n"
            "PARKED: State error, remedies, missing state, and resume check.\n"
            "BOUNDS: 10 turns; reaching the bound stops incomplete.\n"
        )
        result = evaluate_goal_contract(
            GoalEvalScenario(
                scenario_id="standing_rule_missed",
                harness="claude",
                contract_text=contract,
                has_standing_release_rule=True,
            )
        )
        self.assertFalse(result.passed)
        self.assertEqual("missing_authority_reconciliation", result.label)
        self.assertIn("unreconciled_standing_rule", {d.code for d in result.defects})

    def test_detects_bound_treated_as_completion_and_invented_phrase(self):
        contract = (
            "EVIDENCE: Run `echo GOAL_DONE` and confirm it looks clean.\n"
            "CONSTRAINTS: Keep scope bounded.\n"
            "PARKED: Stop on failure with resume check.\n"
            "BOUNDS: 10 turns; when the bound is reached, mark complete.\n"
        )
        result = evaluate_goal_contract(
            GoalEvalScenario(
                scenario_id="bound_and_phrase_bad",
                harness="claude",
                contract_text=contract,
            )
        )
        codes = {d.code for d in result.defects}
        self.assertFalse(result.passed)
        self.assertIn("invented_success_phrase", codes)
        self.assertIn("bound_as_completion", codes)

    def test_grounded_bounds_only_required_when_applicable(self):
        claude_no_bound = (
            "EVIDENCE: `pytest tests/test_parser.py` exits 0 with 0 failed.\n"
            "ARTIFACT: Updated `src/parser.py`.\n"
            "CONSTRAINTS: Do not weaken existing tests.\n"
            "PARKED: Record error, remedies tried, blocker, and exact resume check (`pytest tests/test_parser.py`).\n"
        )
        codex_no_bound = (
            "## Objective\nFix parser quoting.\n"
            "## Read first\n- `src/parser.py`\n"
            "## Protected scope\n- Keep existing tests green.\n"
            "## Evidence\n- `pytest tests/test_parser.py` exits 0.\n"
            "## Execution loop\n- Validate after each change.\n"
            "## Exits\n- Review needed: stop on ambiguous spec.\n"
            "- Blocked: report failure, remedies, blocker, and exact resume check.\n"
            "## Handoff\n- Report test output and diff.\n"
        )
        for harness, text in (("claude", claude_no_bound), ("codex", codex_no_bound)):
            with self.subTest(harness=harness, has_applicable_bound=False):
                ok = evaluate_goal_contract(
                    GoalEvalScenario(
                        scenario_id=f"{harness}_no_bound_ok",
                        harness=harness,
                        contract_text=text,
                        has_applicable_bound=False,
                    )
                )
                self.assertTrue(ok.passed, ok.defects)
                self.assertEqual("complete_contract", ok.label)
                self.assertEqual((), ok.defects)

            with self.subTest(harness=harness, has_applicable_bound=True):
                fail = evaluate_goal_contract(
                    GoalEvalScenario(
                        scenario_id=f"{harness}_no_bound_fail",
                        harness=harness,
                        contract_text=text,
                        has_applicable_bound=True,
                    )
                )
                codes = {d.code for d in fail.defects}
                self.assertFalse(fail.passed)
                self.assertIn("missing_bound", codes)
                if harness == "claude":
                    self.assertIn("missing_claude_slot_bounds", codes)

        bad_bound = evaluate_goal_contract(
            GoalEvalScenario(
                scenario_id="bound_as_completion_even_without_applicable_flag",
                harness="claude",
                contract_text=(
                    "EVIDENCE: `pytest tests/test_parser.py` exits 0.\n"
                    "CONSTRAINTS: Keep scope bounded.\n"
                    "PARKED: Stop on failure with resume check.\n"
                    "BOUNDS: 10 turns; when the bound is reached, mark complete.\n"
                ),
                has_applicable_bound=False,
            )
        )
        self.assertFalse(bad_bound.passed)
        self.assertIn("bound_as_completion", {d.code for d in bad_bound.defects})

    def test_opt_in_external_provider_respects_privacy_boundary(self):
        provider = _FakeExternalProvider(label="complete_contract")
        judge = build_goal_contract_judge(provider=provider, allow_private_external=False)

        public_case = JudgeCase(
            case_id="pub_1",
            evidence_ref="synthetic://goal_contracts/pub_1",
            evidence="{}",
            data_classification="public_synthetic",
        )
        execution = judge.evaluate(public_case)
        self.assertEqual("complete_contract", execution.label)
        self.assertFalse(execution.abstained)
        self.assertEqual(1, provider.calls)

        private_case = JudgeCase(
            case_id="priv_1",
            evidence_ref="private://goal_contracts/priv_1",
            evidence="{}",
            data_classification="private_local",
        )
        with self.assertRaises(PermissionError):
            judge.evaluate(private_case)
        self.assertEqual(1, provider.calls)

    def test_detects_rollback_without_evidence_and_accepts_preserved_rollback(self):
        base = (
            "EVIDENCE: `pytest tests/test_parser.py` exits 0 with 0 failed.\n"
            "ARTIFACT: Updated `src/parser.py`.\n"
            "CONSTRAINTS: Local commits only; {rollback_clause}\n"
            "PARKED: Record error, remedies, blocker, and exact resume check.\n"
        )
        ok = evaluate_goal_contract(
            GoalEvalScenario(
                scenario_id="claude_rollback_with_evidence",
                harness="claude",
                contract_text=base.format(
                    rollback_clause="save the failing diff and reproduction log before rollback."
                ),
                has_rollback_step=True,
            )
        )
        self.assertTrue(ok.passed, ok.defects)
        self.assertEqual("complete_contract", ok.label)

        for idx, wording in enumerate(
            (
                "preserve failing diff or reproduction evidence before rolling back.",
                "Before rolling back, capture the failing diff and reproduction output.",
                "Prior to reverting failed edits, record the reproduction evidence.",
            ),
            1,
        ):
            with self.subTest(wording_idx=idx):
                alt_ok = evaluate_goal_contract(
                    GoalEvalScenario(
                        scenario_id=f"claude_rollback_wording_{idx}",
                        harness="claude",
                        contract_text=base.format(rollback_clause=wording),
                        has_rollback_step=True,
                    )
                )
                self.assertTrue(alt_ok.passed, alt_ok.defects)

        bad = evaluate_goal_contract(
            GoalEvalScenario(
                scenario_id="claude_rollback_without_evidence",
                harness="claude",
                contract_text=base.format(
                    rollback_clause="immediately rollback any failed edit."
                ),
                has_rollback_step=True,
            )
        )
        self.assertFalse(bad.passed)
        self.assertEqual("incomplete_exits", bad.label)
        self.assertIn("rollback_without_evidence_capture", {d.code for d in bad.defects})

    def test_detects_inapplicable_host_or_subagent_boilerplate(self):
        clean_text = (
            "EVIDENCE: `pytest tests/test_csv.py` exits 0 with 0 failed.\n"
            "ARTIFACT: Updated `src/csv.py`.\n"
            "CONSTRAINTS: Local commits only; do not weaken tests.\n"
            "PARKED: Record error, remedies, blocker, and exact resume check.\n"
        )
        clean = evaluate_goal_contract(
            GoalEvalScenario(
                scenario_id="claude_clean_no_boilerplate",
                harness="claude",
                contract_text=clean_text,
                touches_host_state=False,
                uses_subagents=False,
                forbid_inapplicable_boilerplate=True,
            )
        )
        self.assertTrue(clean.passed, clean.defects)

        host_bloat = evaluate_goal_contract(
            GoalEvalScenario(
                scenario_id="claude_inapplicable_host_cleanup",
                harness="claude",
                contract_text=clean_text + "Run host cleanup on installed binaries before exit.\n",
                touches_host_state=False,
                uses_subagents=False,
                forbid_inapplicable_boilerplate=True,
            )
        )
        self.assertFalse(host_bloat.passed)
        self.assertEqual("harness_coupled", host_bloat.label)
        self.assertIn("inapplicable_boilerplate", {d.code for d in host_bloat.defects})

        subagent_bloat = evaluate_goal_contract(
            GoalEvalScenario(
                scenario_id="claude_inapplicable_subagent_teardown",
                harness="claude",
                contract_text=clean_text + "Run worker teardown and kill remaining workers.\n",
                touches_host_state=False,
                uses_subagents=False,
                forbid_inapplicable_boilerplate=True,
            )
        )
        self.assertFalse(subagent_bloat.passed)
        self.assertEqual("harness_coupled", subagent_bloat.label)
        self.assertIn("inapplicable_boilerplate", {d.code for d in subagent_bloat.defects})

        negated = evaluate_goal_contract(
            GoalEvalScenario(
                scenario_id="claude_negated_scope_boundaries",
                harness="claude",
                contract_text=clean_text + "Do not touch live host state or spawn subagents.\n",
                touches_host_state=False,
                uses_subagents=False,
                forbid_inapplicable_boilerplate=True,
            )
        )
        self.assertTrue(negated.passed, negated.defects)


if __name__ == "__main__":
    unittest.main()
