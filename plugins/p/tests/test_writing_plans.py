from pathlib import Path
import unittest


REPO_ROOT = Path(__file__).resolve().parents[3]
SKILL = REPO_ROOT / "plugins" / "p" / "skills" / "writing-plans" / "SKILL.md"


class WritingPlansGuidanceTests(unittest.TestCase):
    def test_keeps_generalizable_planning_rules_and_excludes_overfitted_clauses(self):
        text = " ".join(SKILL.read_text(encoding="utf-8").lower().split())

        for required in (
            "state each fact, file list, or invariant once",
            '"a or b"',
            "omit authorization ceremony",
            "a mental trace or reviewer agreement cannot certify runtime behavior",
            "retained/frozen inputs",
            "already-serialized continuation inputs",
            "local fixtures for offline edits",
            "separate historical rescue from fresh normal-operation checks",
            "do not add meta-disclaimers about plan authority",
            "audit new feature defaults across execution modes",
            "guard ordering (apply offsets before safety clips)",
            "confirming each check enables the feature it tests",
        ):
            with self.subTest(required=required):
                self.assertIn(required, text)

        for forbidden in (
            "periodic rule ladders",
            "saved-profile/preset",
            "hotkeys",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, text)


if __name__ == "__main__":
    unittest.main()
