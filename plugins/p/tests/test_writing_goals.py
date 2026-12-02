from pathlib import Path
import re
import sys
import unittest


REPO_ROOT = Path(__file__).resolve().parents[3]
BIN_DIR = REPO_ROOT / "plugins" / "p" / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import p_validate  # noqa: E402

SKILL_ROOT = REPO_ROOT / "plugins" / "p" / "skills" / "writing-goals"
SKILL = SKILL_ROOT / "SKILL.md"
REFERENCES = SKILL_ROOT / "references"
CLAUDE_ADAPTER = REFERENCES / "claude-code.md"
ANTIGRAVITY_ADAPTER = REFERENCES / "antigravity.md"
ADAPTERS = sorted(REFERENCES.glob("*.md"))
MAX_MARKDOWN_BYTES = 8192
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
HARDCODED_MODEL_RE = re.compile(
    r"\b(?:claude-[0-9][\w.-]*|gpt-[0-9][\w.-]*|gemini-[0-9][\w.-]*|o[134]-mini)\b",
    re.IGNORECASE,
)
PRIVATE_PATH_RE = re.compile(r"(?:[A-Za-z]:\\Users\\|/Users/|/home/)[A-Za-z0-9._-]+")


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
    def test_skill_frontmatter_and_activation_preflight(self):
        text = SKILL.read_text(encoding="utf-8")
        fields = p_validate.parse_frontmatter(text)
        self.assertEqual("writing-goals", fields.get("name"))
        self.assertTrue(fields.get("description", "").strip())
        self.assertIn("skill-profile-ctl check writing-goals", text)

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

    def test_skill_and_adapters_respect_byte_cap_and_hygiene(self):
        for path in [SKILL, *ADAPTERS]:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                self.assertLessEqual(
                    len(text.encode("utf-8")),
                    MAX_MARKDOWN_BYTES,
                    f"{path.name} exceeds {MAX_MARKDOWN_BYTES} bytes",
                )
                self.assertIsNone(
                    HARDCODED_MODEL_RE.search(text),
                    f"Hardcoded vendor model ID found in {path.name}",
                )
                self.assertIsNone(
                    PRIVATE_PATH_RE.search(text),
                    f"Private host path found in {path.name}",
                )


class GoalSparringFindingsTests(unittest.TestCase):
    def test_review_gate_names_differences_and_nothing_is_invented(self):
        text = " ".join(SKILL.read_text(encoding="utf-8").lower().split())

        for required in (
            "`review needed` names each difference no plan section covers that would change what gets built",
            'never a catch-all such as "any other difference"',
            "smaller ones are recorded and work continues",
            "never invent wrappers, file paths, or success phrases",
            "the run finds a path its inputs leave open",
        ):
            with self.subTest(required=required):
                self.assertIn(required, text)

    def test_evidence_maps_every_required_outcome_to_a_check(self):
        lines = SKILL.read_text(encoding="utf-8").splitlines()
        evidence = next(line.lower() for line in lines if line.startswith("| Evidence |"))
        self.assertIn("one check per required outcome of the request or plan", evidence)


if __name__ == "__main__":
    unittest.main()
