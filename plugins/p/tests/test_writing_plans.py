from pathlib import Path
import re
import sys
import unittest


REPO_ROOT = Path(__file__).resolve().parents[3]
BIN_DIR = REPO_ROOT / "plugins" / "p" / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import p_validate  # noqa: E402

SKILL_ROOT = REPO_ROOT / "plugins" / "p" / "skills" / "writing-plans"
SKILL = SKILL_ROOT / "SKILL.md"
FOLLOW_UP = SKILL_ROOT / "references" / "follow-up.md"
REFERENCES = sorted((SKILL_ROOT / "references").glob("*.md"))
MAX_MARKDOWN_BYTES = 8192
REQUIRED_SECTIONS = (
    "## Ground the route",
    "## Make the next work executable",
    "## Revise from observed state",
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


class WritingPlansGuidanceTests(unittest.TestCase):
    def test_frontmatter_activation_preflight_sections_and_reference(self):
        text = SKILL.read_text(encoding="utf-8")
        fields = p_validate.parse_frontmatter(text)
        self.assertEqual("writing-plans", fields.get("name"))
        self.assertTrue(fields.get("description", "").strip())
        self.assertIn("skill-profile-ctl check writing-plans", text)

        positions = []
        for heading in REQUIRED_SECTIONS:
            with self.subTest(heading=heading):
                self.assertIn(heading, text)
                positions.append(text.index(heading))
        self.assertEqual(sorted(positions), positions)

        self.assertTrue(FOLLOW_UP.is_file(), "references/follow-up.md must exist")
        self.assertIn("references/follow-up.md", text)

    def test_skill_and_references_respect_byte_cap_and_hygiene(self):
        for path in [SKILL, *REFERENCES]:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                self.assertLessEqual(
                    len(text.encode("utf-8")),
                    MAX_MARKDOWN_BYTES,
                    f"{path.name} exceeds {MAX_MARKDOWN_BYTES} bytes",
                )
                self.assertIsNone(
                    re.search(r"^## .+\n\s*\n## ", text, re.MULTILINE),
                    f"Empty section heading found in {path.name}",
                )
                for tool_name in HARNESS_INTERNAL_TOOL_NAMES:
                    self.assertNotIn(tool_name, text)
                self.assertIsNone(
                    HARDCODED_MODEL_RE.search(text),
                    f"Hardcoded vendor model ID found in {path.name}",
                )
                self.assertIsNone(
                    PRIVATE_PATH_RE.search(text),
                    f"Private host path found in {path.name}",
                )

    def test_excludes_overfitted_clauses(self):
        text = " ".join(SKILL.read_text(encoding="utf-8").lower().split())
        for forbidden in (
            "periodic rule ladders",
            "saved-profile/preset",
            "hotkeys",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, text)


class WritingPlansSparringFindingsTests(unittest.TestCase):
    def test_dependencies_come_from_inputs_and_protections_span_the_whole_step(self):
        text = " ".join(SKILL.read_text(encoding="utf-8").lower().split())

        for required in (
            "derive each task's dependencies from everything it consumes",
            "including probe findings",
            "including background or concurrent ones",
            "for its whole duration, not only at its start",
        ):
            with self.subTest(required=required):
                self.assertIn(required, text)


if __name__ == "__main__":
    unittest.main()
