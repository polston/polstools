from pathlib import Path
import re
import unittest


REPO_ROOT = Path(__file__).resolve().parents[3]
SKILL_ROOT = REPO_ROOT / "plugins" / "p" / "skills" / "writing-goals"
SKILL = SKILL_ROOT / "SKILL.md"
REFERENCES = SKILL_ROOT / "references"
CLAUDE_ADAPTER = REFERENCES / "claude-code.md"
ANTIGRAVITY_ADAPTER = REFERENCES / "antigravity.md"
ADAPTERS = sorted(REFERENCES.glob("*.md"))
SHARED_SLOTS = {
    "Objective",
    "Baseline",
    "Read first",
    "Evidence",
    "Protected scope",
    "Execution loop",
    "Other exits",
    "Handoff",
}
ADAPTER_SLOTS = {"EVIDENCE", "ARTIFACT", "CONSTRAINTS", "PARKED", "BOUNDS"}
ANTIGRAVITY_SLOTS = {
    "OBJECTIVE",
    "BASELINE",
    "READ FIRST",
    "ARTIFACTS",
    "CONSTRAINTS & AUTHORITY",
    "EVIDENCE",
    "EXECUTION LOOP",
    "EXITS",
    "HANDOFF",
}
ADAPTER_HEADINGS = (
    "## Capability or semantic",
    "## Adapter",
    "## Equivalent outcome",
    "## Disposition",
)
HARNESS_INTERNAL_TOOL_NAMES = (
    "invoke_subagent",
    "ArtifactMetadata",
    "update_steps",
    "manage_task",
    "NotificationTimeoutSeconds",
)


def section(text, heading):
    body = text.split(heading, 1)[1]
    return body.split("\n## ", 1)[0]


def table_keys(text):
    return {
        cells[0]
        for line in text.splitlines()
        if line.startswith("|")
        and (cells := [cell.strip() for cell in line.strip("|").split("|")])
        and cells[0] not in {"Field", "Slot", "---"}
    }


class CrossHarnessGoalGuidanceTests(unittest.TestCase):
    def test_rollback_preserves_evidence_from_failed_changes(self):
        rules = " ".join(section(SKILL.read_text(encoding="utf-8"), "## Shared rules").lower().split())
        for obligation in ("failed change", "failing diff", "reproduction", "before rollback"):
            with self.subTest(obligation=obligation):
                self.assertIn(obligation, rules)

    def test_standalone_goal_keeps_the_discriminating_plan_case_and_expected_result(self):
        contract = section(SKILL.read_text(encoding="utf-8"), "## Shared contract")
        evidence = next(line.lower() for line in contract.splitlines() if line.startswith("| Evidence |"))
        for obligation in ("plan", "standalone goal", "test case", "plausible wrong result", "expected result"):
            with self.subTest(obligation=obligation):
                self.assertIn(obligation, evidence)

    def test_entrypoint_routes_to_every_adapter_before_the_shared_method(self):
        text = SKILL.read_text(encoding="utf-8")
        route = text.index("## Route before drafting")
        contract = text.index("## Shared contract")
        routed = set(re.findall(r"`(references/[^`]+\.md)`", text))

        self.assertLess(route, contract)
        self.assertEqual({"references/" + path.name for path in ADAPTERS}, routed)
        self.assertGreaterEqual(len(ADAPTERS), 3)

    def test_shared_contract_lists_every_slot_and_cites_no_adapter_source(self):
        text = SKILL.read_text(encoding="utf-8")

        self.assertEqual(SHARED_SLOTS, table_keys(section(text, "## Shared contract")))
        sources = {
            url
            for path in ADAPTERS
            for url in re.findall(r"https://[^\s)>\]]+", path.read_text(encoding="utf-8"))
        }
        for url in sources:
            with self.subTest(url=url):
                self.assertNotIn(url, text)

    def test_every_adapter_has_the_adapter_template_headings(self):
        for path in ADAPTERS:
            text = path.read_text(encoding="utf-8")
            for heading in ADAPTER_HEADINGS:
                with self.subTest(adapter=path.name, heading=heading):
                    self.assertIn(heading, text)

    def test_claude_adapter_keeps_the_goal_slots_it_maps_to(self):
        claude = CLAUDE_ADAPTER.read_text(encoding="utf-8")

        self.assertEqual(ADAPTER_SLOTS, table_keys(section(claude, "## Adapter")))

    def test_antigravity_adapter_aligns_slots_with_shared_contract(self):
        agy = ANTIGRAVITY_ADAPTER.read_text(encoding="utf-8")

        self.assertEqual(ANTIGRAVITY_SLOTS, table_keys(section(agy, "## Adapter")))

    def test_skill_and_adapters_have_no_empty_sections_or_brittle_tool_names(self):
        for path in [SKILL, *ADAPTERS]:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                self.assertIsNone(
                    re.search(r"^## .+\n\s*\n## ", text, re.MULTILINE),
                    f"Empty section heading found in {path.name}",
                )
                for tool_name in HARNESS_INTERNAL_TOOL_NAMES:
                    self.assertNotIn(tool_name, text)

    def test_shared_rules_cover_delegation_right_sizing_and_authority(self):
        text = SKILL.read_text(encoding="utf-8")
        rules = section(text, "## Shared rules")

        self.assertIn("cost", rules.lower())
        self.assertIn("speed", rules.lower())
        self.assertIn("reasoning", rules.lower())
        self.assertIn("subagent", rules.lower())
        self.assertIn("host state", rules.lower())
        self.assertIn("flag-separator", rules.lower())
        self.assertIn("verified operational constraint", rules.lower())
        self.assertIn("ask for missing scope-changing thresholds", rules.lower())
        self.assertNotIn("required turn or time bound", CLAUDE_ADAPTER.read_text().lower())
        self.assertIn("self-contained", rules.lower())
        self.assertIn("ephemeral", rules.lower())
        self.assertIn("exit code", rules.lower())
        self.assertIn("absence greps", " ".join(rules.lower().split()))
        self.assertNotIn("negated greps", " ".join(rules.lower().split()))
        self.assertIn("compile/lint", rules.lower())
        self.assertIn("audit inherited", rules.lower())
        self.assertIn("isolate tests", rules.lower())
        self.assertIn("pre-flight", rules.lower())
        self.assertIn("overlapping", rules.lower())
        self.assertIn("untracked", rules.lower())
        self.assertIn("'--'", rules.lower())
        self.assertIn("stale outputs", rules.lower())
        self.assertIn("keep setup mutations in the loop", " ".join(rules.lower().split()))
        self.assertIn("pre-launch notes outside", " ".join(rules.lower().split()))
        self.assertNotIn("=(?!=)", rules)
        self.assertNotIn("per-command timeouts", rules.lower())
        self.assertNotIn("per-checkpoint failure retry cap", rules.lower())

    def test_shared_rules_keep_a_plans_checks_order_and_repairs(self):
        text = SKILL.read_text(encoding="utf-8")
        rules = " ".join(section(text, "## Shared rules").lower().split())

        for obligation in (
            "as written",
            "never a weaker command or a reordered step",
            "never hands the operator a step the run can take itself",
            "a finding the plan already repairs continues under that repair",
            "`review needed` is for a difference no plan section covers",
            "states what each result does",
            "against repo manifests",
            "non-`/tmp`",
            "before merging prs",
            "reconcile aggregate call and total wall-clock caps",
            "per-phase live runtime rollback",
            "stop/kill rules",
            "without copying procedure lists",
            "only when scope touches live host state",
            "omit host-cleanup precautions when out of scope",
            "omit subagent/teardown boilerplate otherwise",
        ):
            with self.subTest(obligation=obligation):
                self.assertIn(obligation, rules)

        agy = " ".join(ANTIGRAVITY_ADAPTER.read_text(encoding="utf-8").lower().split())
        for obligation in (
            "omit host precautions when out of scope",
            "omit delegation and teardown boilerplate",
            "rather than copying its procedure list",
        ):
            with self.subTest(antigravity_obligation=obligation):
                self.assertIn(obligation, agy)


if __name__ == "__main__":
    unittest.main()
