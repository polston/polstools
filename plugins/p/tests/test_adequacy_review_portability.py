import copy
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_ROOT = REPO_ROOT / "plugins" / "p"
SKILL_ROOT = PLUGIN_ROOT / "skills" / "adequacy-review"
CONTRACT_PATH = SKILL_ROOT / "contract-v1.json"
HELPER_PATH = SKILL_ROOT / "scripts" / "adequacy_review.py"
FIXTURE_PATH = Path(__file__).parent / "fixtures" / "adequacy-review-v1.json"
VALIDATOR_PATH = PLUGIN_ROOT / "bin" / "p_validate.py"
ADR_PATH = (
    REPO_ROOT / "docs" / "adr" / "0004-portable-blinded-adequacy-review.md"
)


def load_helper():
    spec = importlib.util.spec_from_file_location("adequacy_review", HELPER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_validator():
    spec = importlib.util.spec_from_file_location("p_validate", VALIDATOR_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AdequacyReviewContractTests(unittest.TestCase):
    def test_contract_preserves_versioned_review_semantics(self):
        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        self.assertEqual(1, contract["contract_version"])
        self.assertEqual(4, contract["defaults"]["reviewers"])
        self.assertEqual(2, contract["distillation"]["agreement_threshold"])
        self.assertEqual(5, contract["distillation"]["stable_cap"])
        self.assertEqual(
            ["critical", "important", "suggestion"],
            contract["distillation"]["severity_order"],
        )
        self.assertEqual(
            {
                "target",
                "spec",
                "repo",
                "exclusions",
                "reviewers",
                "reviewer_model",
                "distiller_model",
                "reasoning_effort",
            },
            set(contract["inputs"]),
        )
        self.assertTrue(
            all(
                isinstance(description, str) and description.strip()
                for description in contract["inputs"].values()
            )
        )
        self.assertEqual(
            ["request_id", "verdict", "findings", "unchecked"],
            contract["reviewer_schema"]["required"],
        )
        self.assertEqual(
            ["clusters", "reviews_sha256"],
            contract["distiller_schema"]["required"],
        )
        finding = contract["reviewer_schema"]["properties"]["findings"]["items"]
        self.assertEqual(["issue", "severity"], finding["required"])
        policy = json.dumps(contract, sort_keys=True)
        for phrase in (
            "BLINDED",
            "GROUND",
            "TRACE",
            "sandbox",
            "unchecked",
            "contested",
        ):
            self.assertIn(phrase.lower(), policy.lower())

    def test_skill_routes_to_exactly_one_native_adapter(self):
        skill = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("references/claude-code.md", skill)
        self.assertIn("references/codex.md", skill)
        self.assertIn("Read exactly one adapter", skill)
        self.assertIn("contract-v1.json", skill)
        self.assertNotIn("workflows/adequacy-review.js", skill)

    def test_skill_requires_author_context_exclusions_from_target_and_grounding(self):
        skill = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("target itself", skill)
        self.assertIn("grounding", skill)
        for adapter in ("claude-code", "codex"):
            text = (SKILL_ROOT / "references" / (adapter + ".md")).read_text(
                encoding="utf-8"
            )
            self.assertIn("--exclude", text)
            self.assertIn("--packet-file", text)
            self.assertIn("canonical request order", text)

    def test_render_policy_is_not_duplicated_in_helper(self):
        helper = HELPER_PATH.read_text(encoding="utf-8")
        for policy_literal in (
            '"## "',
            '"None."',
            '"None disclosed."',
            '("critical", "important")',
            '"TARGET: "',
            '"Two non-negotiable steps:"',
            '"REVIEWS:"',
            '"Models: "',
            '"RESPONSE SCHEMA (return JSON only):"',
            '"DISTILLER RESPONSE SCHEMA (return JSON only):"',
        ):
            self.assertNotIn(policy_literal, helper)

    def test_native_adapters_contain_transport_not_review_policy(self):
        adapters = {
            "claude-code": SKILL_ROOT / "references" / "claude-code.md",
            "codex": SKILL_ROOT / "references" / "codex.md",
            "antigravity": SKILL_ROOT / "references" / "antigravity.md",
        }
        forbidden = ("agreement_threshold", "stable_cap", "GROUND", "TRACE")
        for harness, path in adapters.items():
            with self.subTest(harness=harness):
                text = path.read_text(encoding="utf-8")
                self.assertIn("scripts/adequacy_review.py", text)
                self.assertIn("contract-v1.json", text)
                self.assertIn("distiller-packet", text)
                self.assertIn("--reviewer-model", text)
                self.assertIn("--distiller-model", text)
                self.assertNotIn("Use `sonnet` when available", text)
                self.assertNotIn("retain the parent model", text)
                self.assertTrue(all(token not in text for token in forbidden))
        self.assertIn("Agent", adapters["claude-code"].read_text(encoding="utf-8"))
        self.assertIn("spawn_agent", adapters["codex"].read_text(encoding="utf-8"))
        self.assertIn("invoke_subagent", adapters["antigravity"].read_text(encoding="utf-8"))

    def test_legacy_claude_only_workflow_is_removed(self):
        self.assertFalse((PLUGIN_ROOT / "workflows" / "adequacy-review.js").exists())

    def test_adequacy_review_adr_contains_decision_without_review_history(self):
        adr = ADR_PATH.read_text(encoding="utf-8")
        self.assertIn("## Context", adr)
        self.assertIn("## Decision", adr)
        self.assertIn("## Consequences", adr)
        for leaked_history in ("Progress log", "Codex review", "review-fix", "commit `"):
            self.assertNotIn(leaked_history, adr)

    def test_skill_documents_single_pass_and_bounded_re_review_semantics(self):
        skill = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("single-pass", skill)
        self.assertIn("1–2 passes", skill)
        self.assertIn("correlated blind spots", skill)


class AdequacyReviewParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.helper = load_helper()
        cls.fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

    def _bound_reviews(self, reviews, packet):
        bound = copy.deepcopy(reviews)
        requests = packet["canonical"]["review_requests"]
        for review, request in zip(bound, requests):
            review["request_id"] = request["request_id"]
        return bound

    @staticmethod
    def _bound_clusters(clusters, distiller_request):
        bound = copy.deepcopy(clusters)
        bound["reviews_sha256"] = distiller_request["reviews_sha256"]
        return bound

    def _build_packet(self, harness, *args, **kwargs):
        kwargs.setdefault("reviewer_model", "claude-sonnet-4-6")
        kwargs.setdefault("distiller_model", "claude-sonnet-4-6")
        return self.helper.build_packet(harness, *args, **kwargs)

    def test_adapters_receive_equivalent_canonical_packets(self):
        invocation = self.fixture["invocation"]
        claude = self._build_packet("claude-code", **invocation)
        codex = self._build_packet("codex", **invocation)
        self.assertNotEqual(claude["transport"], codex["transport"])
        self.assertEqual(claude["canonical"], codex["canonical"])

    def test_packet_embeds_schema_for_schema_less_native_transports(self):
        packet = self._build_packet("codex", **self.fixture["invocation"])
        request = packet["canonical"]["review_requests"][0]
        self.assertIn("RESPONSE SCHEMA", request["prompt"])
        self.assertIn(json.dumps(request["schema"], sort_keys=True), request["prompt"])
        self.assertIn("unchecked", request["prompt"])
        self.assertIn("EXCLUDED AUTHOR CONTEXT", request["prompt"])
        self.assertIn("docs/plans/progress.md", request["prompt"])
        request_ids = [
            item["request_id"] for item in packet["canonical"]["review_requests"]
        ]
        self.assertEqual(4, len(set(request_ids)))
        self.assertEqual(
            request_ids[0], request["schema"]["properties"]["request_id"]["const"]
        )
        self.assertIn(request_ids[0], request["prompt"])
        self.assertEqual(
            ["docs/plans/progress.md"],
            packet["canonical"]["input"]["exclusions"],
        )
        self.assertNotIn("model", packet["transport"])
        self.assertNotIn("parallel", packet["transport"])

    def test_no_spec_prompt_does_not_require_an_unreportable_inference(self):
        packet = self._build_packet(
            "codex", "example.py", repo=".", reviewers=1
        )
        prompt = packet["canonical"]["review_requests"][0]["prompt"]
        self.assertNotIn("state what you inferred", prompt)

    def test_distiller_packet_embeds_schema_and_reviews(self):
        packet = self._build_packet(
            "codex", **self.fixture["invocation"]
        )
        reviews = self._bound_reviews(self.fixture["reviews"], packet)
        request = self.helper.build_distiller_request(
            reviews, packet
        )
        self.assertIn("DISTILLER RESPONSE SCHEMA", request["prompt"])
        self.assertIn(json.dumps(request["schema"], sort_keys=True), request["prompt"])
        self.assertIn("Cache entries survive invalidation", request["prompt"])
        self.assertEqual(
            request["reviews_sha256"],
            request["schema"]["properties"]["reviews_sha256"]["const"],
        )

    def test_review_without_unchecked_disclosure_is_rejected(self):
        review = {"verdict": "good", "findings": []}
        packet = self._build_packet("codex", "example.py", reviewers=1)
        review["request_id"] = packet["canonical"]["review_requests"][0][
            "request_id"
        ]
        with self.assertRaisesRegex(self.helper.ContractError, "unchecked"):
            self.helper.build_distiller_request([review], packet)

    def test_reviewer_results_reject_excess_fields_and_blank_disclosures(self):
        packet = self._build_packet("codex", "example.py", reviewers=1)
        base = self._bound_reviews(
            [{"verdict": "good", "findings": [], "unchecked": []}], packet
        )[0]
        mutations = {
            "review": lambda value: value.update(extra=True),
            "finding": lambda value: value.update(
                verdict="has-issues",
                findings=[{"issue": "Issue", "severity": "important", "extra": True}],
            ),
            "blank unchecked": lambda value: value.update(unchecked=[""]),
            "non-string severity": lambda value: value.update(
                verdict="has-issues",
                findings=[{"issue": "Issue", "severity": []}],
            ),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label):
                review = copy.deepcopy(base)
                mutate(review)
                with self.assertRaises(self.helper.ContractError):
                    self.helper.build_distiller_request([review], packet)

    def test_distiller_results_reject_excess_fields(self):
        packet = self._build_packet("codex", "example.py", reviewers=1)
        reviews = self._bound_reviews(
            [
                {
                    "verdict": "has-issues",
                    "findings": [{"issue": "Issue", "severity": "important"}],
                    "unchecked": [],
                }
            ],
            packet,
        )
        request = self.helper.build_distiller_request(reviews, packet)
        base = self._bound_clusters(
            {"clusters": [{"finding_refs": [{"review": 1, "finding": 1}]}]},
            request,
        )
        mutations = {
            "result": lambda value: value.update(extra=True),
            "cluster": lambda value: value["clusters"][0].update(extra=True),
            "reference": lambda value: value["clusters"][0]["finding_refs"][0].update(
                extra=True
            ),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label):
                clusters = copy.deepcopy(base)
                mutate(clusters)
                with self.assertRaises(self.helper.ContractError):
                    self.helper.distill_reviews(reviews, clusters, packet=packet)

    def test_supported_schema_constraints_are_enforced_at_runtime(self):
        contract = self.helper.load_contract()
        contract = copy.deepcopy(contract)
        contract["reviewer_schema"]["properties"]["findings"]["items"][
            "properties"
        ]["issue"]["enum"] = ["Allowed"]
        with mock.patch.object(self.helper, "load_contract", return_value=contract):
            packet = self._build_packet("codex", "example.py", reviewers=1)
            review = self._bound_reviews(
                [
                    {
                        "verdict": "has-issues",
                        "findings": [
                            {"issue": "Not allowed", "severity": "important"}
                        ],
                        "unchecked": [],
                    }
                ],
                packet,
            )
            with self.assertRaises(self.helper.ContractError):
                self.helper.build_distiller_request(review, packet)

    def test_contract_verdicts_and_step_labels_drive_runtime_behavior(self):
        contract = copy.deepcopy(self.helper.load_contract())
        contract["reviewer_schema"]["properties"]["verdict"]["enum"] = [
            "accepted",
            "rejected",
        ]
        contract["review"]["required_steps"][0]["label"] = "SEARCH"
        with mock.patch.object(self.helper, "load_contract", return_value=contract):
            packet = self._build_packet("codex", "example.py", reviewers=1)
            self.assertIn("1. SEARCH -", packet["canonical"]["review_requests"][0]["prompt"])
            review = self._bound_reviews(
                [{"verdict": "accepted", "findings": [], "unchecked": []}], packet
            )
            request = self.helper.build_distiller_request(review, packet)
        self.assertEqual(64, len(request["reviews_sha256"]))

    def test_contract_ranking_policy_drives_result_order(self):
        contract = copy.deepcopy(self.helper.load_contract())
        contract["distillation"]["ranking_tiebreakers"] = [
            "agreement_desc",
            "severity",
            "first_seen",
        ]
        with mock.patch.object(self.helper, "load_contract", return_value=contract):
            packet = self._build_packet("codex", "example.py", reviewers=3)
            reviews = self._bound_reviews(
                [
                    {
                        "verdict": "has-issues",
                        "findings": [
                            {"issue": "Critical pair", "severity": "critical"},
                            {"issue": "Suggestion trio", "severity": "suggestion"},
                        ],
                        "unchecked": [],
                    },
                    {
                        "verdict": "has-issues",
                        "findings": [
                            {"issue": "Critical pair", "severity": "critical"},
                            {"issue": "Suggestion trio", "severity": "suggestion"},
                        ],
                        "unchecked": [],
                    },
                    {
                        "verdict": "has-issues",
                        "findings": [
                            {"issue": "Suggestion trio", "severity": "suggestion"}
                        ],
                        "unchecked": [],
                    },
                ],
                packet,
            )
            request = self.helper.build_distiller_request(reviews, packet)
            clusters = self._bound_clusters(
                {
                    "clusters": [
                        {
                            "finding_refs": [
                                {"review": 1, "finding": 1},
                                {"review": 2, "finding": 1},
                            ]
                        },
                        {
                            "finding_refs": [
                                {"review": 1, "finding": 2},
                                {"review": 2, "finding": 2},
                                {"review": 3, "finding": 1},
                            ]
                        },
                    ]
                },
                request,
            )
            result = self.helper.distill_reviews(reviews, clusters, packet=packet)
        self.assertEqual("Suggestion trio", result["stable"][0]["issue"])

    def test_distillation_requires_the_packet_reviewer_count(self):
        packet = self._build_packet(
            "codex", **self.fixture["invocation"]
        )
        reviews = self._bound_reviews(self.fixture["reviews"], packet)
        with self.assertRaisesRegex(self.helper.ContractError, "expected 4 reviewer"):
            self.helper.build_distiller_request(reviews[:3], packet)
        with self.assertRaisesRegex(self.helper.ContractError, "expected 4 reviewer"):
            self.helper.distill_reviews(
                reviews[:3],
                {"clusters": []},
                packet=packet,
            )

    def test_distillation_rejects_a_packet_from_another_contract(self):
        packet = self._build_packet(
            "codex", **self.fixture["invocation"]
        )
        packet = copy.deepcopy(packet)
        packet["canonical"]["contract_sha256"] = "0" * 64
        with self.assertRaisesRegex(self.helper.ContractError, "packet contract"):
            self.helper.build_distiller_request(self.fixture["reviews"], packet)

    def test_packet_prompt_and_stale_review_results_are_rejected(self):
        packet_a = self._build_packet("codex", "a.py", reviewers=1)
        packet_b = self._build_packet("codex", "b.py", reviewers=1)
        reviews_a = self._bound_reviews(
            [{"verdict": "good", "findings": [], "unchecked": []}], packet_a
        )
        with self.assertRaisesRegex(self.helper.ContractError, "request identity"):
            self.helper.build_distiller_request(reviews_a, packet_b)
        changed = copy.deepcopy(packet_a)
        changed["canonical"]["review_requests"][0]["prompt"] = "altered"
        with self.assertRaisesRegex(self.helper.ContractError, "canonical"):
            self.helper.build_distiller_request(reviews_a, changed)

    def test_stale_clusters_are_rejected_for_changed_reviews(self):
        packet = self._build_packet("codex", "example.py", reviewers=1)
        reviews = self._bound_reviews(
            [
                {
                    "verdict": "has-issues",
                    "findings": [{"issue": "First", "severity": "important"}],
                    "unchecked": [],
                }
            ],
            packet,
        )
        request = self.helper.build_distiller_request(reviews, packet)
        clusters = self._bound_clusters(
            {"clusters": [{"finding_refs": [{"review": 1, "finding": 1}]}]},
            request,
        )
        changed_reviews = copy.deepcopy(reviews)
        changed_reviews[0]["findings"][0]["issue"] = "Changed"
        with self.assertRaisesRegex(self.helper.ContractError, "reviews digest"):
            self.helper.distill_reviews(
                changed_reviews, clusters, packet=packet
            )

    def test_multiline_reviewer_text_is_rejected_before_markdown_rendering(self):
        packet = self._build_packet("codex", "example.py", reviewers=1)
        base = {
            "verdict": "has-issues",
            "unchecked": [],
            "findings": [{"issue": "Issue", "severity": "important"}],
        }
        mutations = {
            "issue": lambda review: review["findings"][0].update(issue="x\n## injected"),
            "where": lambda review: review["findings"][0].update(where="x.py:1\n2"),
            "agreement key": lambda review: review["findings"][0].update(
                agreement_key="key\rhidden"
            ),
            "unchecked": lambda review: review.update(unchecked=["x\n- injected"]),
            "unicode separator": lambda review: review["findings"][0].update(
                issue="x\u2028## injected"
            ),
            "next line": lambda review: review["findings"][0].update(
                where="x.py:1\u0085hidden"
            ),
            "vertical tab": lambda review: review.update(unchecked=["x\vhidden"]),
            "form feed": lambda review: review["findings"][0].update(
                agreement_key="x\fhidden"
            ),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label):
                review = copy.deepcopy(base)
                mutate(review)
                review = self._bound_reviews([review], packet)[0]
                with self.assertRaisesRegex(self.helper.ContractError, "single line"):
                    self.helper.build_distiller_request([review], packet)

    def test_fake_reviewers_produce_equivalent_stable_and_contested_results(self):
        results = []
        for harness in ("claude-code", "codex"):
            results.append(
                self.helper.run_fixture(
                    harness,
                    self.fixture["invocation"],
                    self.fixture["reviews"],
                    self.fixture["clusters"],
                    self.fixture["unchecked"],
                )
            )
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.fixture["expected"], results[0])

    def test_semantic_clusters_preserve_paraphrases_multibyte_and_unchecked(self):
        reviews = [
            {
                "verdict": "has-issues",
                "unchecked": ["Runtime integration was not executed."],
                "findings": [
                    {
                        "issue": "Cache entries survive invalidation",
                        "severity": "important",
                        "agreement_key": "stale-cache",
                    },
                    {"issue": "缓存失效", "severity": "suggestion"},
                ],
            },
            {
                "verdict": "has-issues",
                "unchecked": [],
                "findings": [
                    {
                        "issue": "Invalidation leaves stale cache entries",
                        "severity": "important",
                        "agreement_key": "cache-invalidation-stale",
                    }
                ],
            },
        ]
        clusters = {
            "clusters": [
                {
                    "finding_refs": [
                        {"review": 1, "finding": 1},
                        {"review": 2, "finding": 1},
                    ]
                },
                {"finding_refs": [{"review": 1, "finding": 2}]},
            ]
        }
        packet = self._build_packet("codex", "example.py", reviewers=2)
        reviews = self._bound_reviews(reviews, packet)
        request = self.helper.build_distiller_request(reviews, packet)
        clusters = self._bound_clusters(clusters, request)
        result = self.helper.distill_reviews(reviews, clusters, packet=packet)
        self.assertEqual("2/2", result["stable"][0]["agreement"])
        self.assertEqual("缓存失效", result["contested"][0]["issue"])
        self.assertEqual(["Runtime integration was not executed."], result["unchecked"])

    def test_stable_cap_keeps_all_blocking_bugs_and_caps_suggestions(self):
        # 6 agreed critical/important findings + 2 agreed suggestions -> all 6 bugs shown, 2 suggestions capped
        severities = ["critical", "important", "important", "important", "important", "important", "suggestion", "suggestion"]
        reviews = []
        for reviewer in range(2):
            reviews.append(
                {
                    "verdict": "has-issues",
                    "unchecked": [],
                    "findings": [
                        {
                            "issue": "Reviewer %d issue %d" % (reviewer + 1, idx + 1),
                            "severity": sev,
                        }
                        for idx, sev in enumerate(severities)
                    ],
                }
            )
        clusters = {
            "clusters": [
                {
                    "finding_refs": [
                        {"review": 1, "finding": finding},
                        {"review": 2, "finding": finding},
                    ]
                }
                for finding in range(1, len(severities) + 1)
            ]
        }
        packet = self._build_packet("codex", "example.py", reviewers=2)
        reviews = self._bound_reviews(reviews, packet)
        request = self.helper.build_distiller_request(reviews, packet)
        clusters = self._bound_clusters(clusters, request)
        result = self.helper.distill_reviews(reviews, clusters, packet=packet)
        self.assertEqual(6, len(result["stable"]))
        self.assertEqual(2, result["stable_omitted"])
        self.assertIn(
            "Additional agreed findings omitted by cap: 2.",
            result["distilled"],
        )
        self.assertNotIn("[SUGGESTION]", result["distilled"])

        # Pure suggestions still respect stable_cap=5
        sugg_reviews = [
            {
                "verdict": "has-issues",
                "unchecked": [],
                "findings": [
                    {"issue": "Nit %d-%d" % (r + 1, idx + 1), "severity": "suggestion"}
                    for idx in range(6)
                ],
            }
            for r in range(2)
        ]
        sugg_clusters = {
            "clusters": [
                {"finding_refs": [{"review": 1, "finding": idx}, {"review": 2, "finding": idx}]}
                for idx in range(1, 7)
            ]
        }
        sugg_reviews = self._bound_reviews(sugg_reviews, packet)
        sugg_req = self.helper.build_distiller_request(sugg_reviews, packet)
        sugg_clusters = self._bound_clusters(sugg_clusters, sugg_req)
        sugg_res = self.helper.distill_reviews(sugg_reviews, sugg_clusters, packet=packet)
        self.assertEqual(5, len(sugg_res["stable"]))
        self.assertEqual(1, sugg_res["stable_omitted"])
        self.assertIn("Additional agreed findings omitted by cap: 1.", sugg_res["distilled"])

    def test_contested_cap_is_disclosed_and_matches_stable_noise_budget(self):
        reviews = [
            {
                "verdict": "has-issues",
                "unchecked": [],
                "findings": [
                    {
                        "issue": "Single-reviewer note %d" % (idx + 1),
                        "severity": "suggestion",
                        "where": "file.py:%d" % (idx + 1),
                    }
                    for idx in range(7)
                ],
            },
            {"verdict": "good", "unchecked": [], "findings": []},
        ]
        clusters = {
            "clusters": [
                {"finding_refs": [{"review": 1, "finding": idx}]}
                for idx in range(1, 8)
            ]
        }
        packet = self._build_packet("codex", "example.py", reviewers=2)
        reviews = self._bound_reviews(reviews, packet)
        request = self.helper.build_distiller_request(reviews, packet)
        clusters = self._bound_clusters(clusters, request)
        result = self.helper.distill_reviews(reviews, clusters, packet=packet)
        self.assertEqual(5, len(result["contested"]))
        self.assertEqual(2, result["contested_omitted"])
        self.assertIn(
            "Additional single-reviewer findings omitted by cap: 2.",
            result["distilled"],
        )
        self.assertIn("Single-reviewer: 7", result["distilled"])

    def test_near_duplicate_unchecked_items_collapse_without_dropping_distinct_areas(self):
        reviews = [
            {
                "verdict": "good",
                "unchecked": [
                    "No tests or code were executed on the host runtime; all findings are derived from static reading and tracing.",
                    "SQLite WAL concurrency was not exercised against live concurrent processes.",
                ],
                "findings": [],
            },
            {
                "verdict": "good",
                "unchecked": [
                    "No code or unit test suite was executed on the host runtime (analysis performed strictly by static reading and tracing).",
                    "Frontend integration between annotation_ui.py and ui/annotation/app.js was not executed.",
                ],
                "findings": [],
            },
        ]
        packet = self._build_packet("codex", "example.py", reviewers=2)
        reviews = self._bound_reviews(reviews, packet)
        request = self.helper.build_distiller_request(reviews, packet)
        clusters = self._bound_clusters({"clusters": []}, request)
        result = self.helper.distill_reviews(reviews, clusters, packet=packet)
        self.assertEqual(3, len(result["unchecked"]))
        self.assertTrue(
            any("SQLite WAL concurrency" in item for item in result["unchecked"])
        )
        self.assertTrue(
            any("Frontend integration" in item for item in result["unchecked"])
        )

    def test_paired_lenses_and_tui_cards_render_markers_and_fix_divergence(self):
        packet_4 = self._build_packet("antigravity", "main...HEAD", reviewers=4)
        prompts_4 = [req["prompt"] for req in packet_4["canonical"]["review_requests"]]
        self.assertIn("Two non-negotiable steps:", prompts_4[0])
        self.assertIn("Two non-negotiable steps:", prompts_4[1])
        self.assertIn("Operational, State-Transition & Fail-Open lens", prompts_4[2])
        self.assertIn("Operational, State-Transition & Fail-Open lens", prompts_4[3])
        self.assertIn("1-hop caller, callee", prompts_4[2])
        self.assertIn("SEVERITY CALIBRATION", prompts_4[0])

        packet_2 = self._build_packet("antigravity", "main...HEAD", reviewers=2)
        for req in packet_2["canonical"]["review_requests"]:
            self.assertNotIn("Operational, State-Transition & Fail-Open lens", req["prompt"])

        reviews = [
            {
                "verdict": "has-issues",
                "unchecked": [],
                "findings": [
                    {
                        "title": "Adapter alters evidence without version bump",
                        "issue": "Changing prompt text while keeping adapter_version = 5 breaks existing stores.",
                        "severity": "critical",
                        "where": "adapters/antigravity.py:74",
                        "suggested_fix": "Bump adapter_version to 6.",
                    }
                ],
            },
            {
                "verdict": "has-issues",
                "unchecked": [],
                "findings": [
                    {
                        "title": "Adapter alters evidence without version bump",
                        "issue": "Existing stores raise WorkflowError on re-capture.",
                        "severity": "critical",
                        "where": "adapters/antigravity.py:74",
                        "suggested_fix": "Keep raw prompt evidence in the adapter and unwrap inside packs.py instead.",
                    }
                ],
            },
        ]
        reviews = self._bound_reviews(reviews, packet_2)
        request = self.helper.build_distiller_request(reviews, packet_2)
        clusters = self._bound_clusters(
            {"clusters": [{"finding_refs": [{"review": 1, "finding": 1}, {"review": 2, "finding": 1}]}]},
            request,
        )
        result = self.helper.distill_reviews(reviews, clusters, packet=packet_2)
        text = result["distilled"]
        self.assertNotIn("**", text)
        self.assertNotIn("| # |", text)
        self.assertIn("1. [CRITICAL] Adapter alters evidence without version bump (2/2)", text)
        self.assertIn("- Where: `adapters/antigravity.py:74`", text)
        self.assertIn("- Why: Changing prompt text while keeping adapter_version = 5 breaks existing stores.", text)
        self.assertIn("- Suggested fixes (reviewers diverged):", text)
        self.assertIn("Option 1: Bump adapter_version to 6.", text)
        self.assertIn("Option 2: Keep raw prompt evidence in the adapter and unwrap inside packs.py instead.", text)

    def test_stage2_adversarial_verification_promotes_confirmed_and_filters_false_alarms(self):
        packet = self._build_packet(
            "antigravity",
            "main...HEAD",
            spec="docs/plans/example.md",
            repo=".",
            exclusions=["docs/plans/progress.md"],
            reviewers=4,
        )
        reviews = [
            {
                "verdict": "has-issues",
                "unchecked": [],
                "findings": [
                    {
                        "title": "Internal flag allows glob path",
                        "issue": "Internal build script does not guard -File with -LiteralPath.",
                        "severity": "important",
                        "where": "scripts/build.ps1:14",
                        "concrete_trigger": "Pass '[bad]' as -File.",
                    },
                    {
                        "title": "Phantom null dereference",
                        "issue": "Helper dereferences cfg without null check.",
                        "severity": "important",
                        "where": "src/app.py:42",
                        "concrete_trigger": "Call run(None).",
                    },
                ],
            },
            {
                "verdict": "has-issues",
                "unchecked": [],
                "findings": [
                    {
                        "title": "Internal flag lacks LiteralPath",
                        "issue": "Build script uses Test-Path without -LiteralPath.",
                        "severity": "important",
                        "where": "scripts/build.ps1:14",
                    },
                    {
                        "title": "Unchecked None cfg",
                        "issue": "cfg may be None in run().",
                        "severity": "important",
                        "where": "src/app.py:42",
                    },
                ],
            },
            {
                "verdict": "has-issues",
                "unchecked": [],
                "findings": [
                    {
                        "title": "Silent exit 0 when ref missing",
                        "issue": "CLI exits 0 when --ref is omitted even when input contains items.",
                        "severity": "important",
                        "where": "tools/check.py:88",
                        "concrete_trigger": "Run check.py --items a.json without --ref.",
                    }
                ],
            },
            {
                "verdict": "good",
                "unchecked": [],
                "findings": [],
            },
        ]
        reviews = self._bound_reviews(reviews, packet)
        distiller_req = self.helper.build_distiller_request(reviews, packet)
        # Distiller prompt receives target, repo, spec, and exclusions so it can verify safely
        self.assertIn("TARGET: main...HEAD", distiller_req["prompt"])
        self.assertIn("SEALED SPEC: docs/plans/example.md", distiller_req["prompt"])
        self.assertIn("docs/plans/progress.md", distiller_req["prompt"])

        clusters = self._bound_clusters(
            {
                "clusters": [
                    {
                        "finding_refs": [{"review": 1, "finding": 1}, {"review": 2, "finding": 1}],
                        "verification": "downgrade_to_suggestion",
                        "verification_reason": "Contrived caller misuse on internal build script.",
                    },
                    {
                        "finding_refs": [{"review": 1, "finding": 2}, {"review": 2, "finding": 2}],
                        "verification": "refuted",
                        "verification_reason": "Line 38 already raises ValueError when cfg is None.",
                    },
                    {
                        "finding_refs": [{"review": 3, "finding": 1}],
                        "verification": "confirmed",
                        "verification_reason": "Line 88 returns 0 before reading --items.",
                    },
                ]
            },
            distiller_req,
        )
        result = self.helper.distill_reviews(reviews, clusters, packet=packet)
        # Single-reviewer orthogonal catch promoted to Fix first
        self.assertEqual(1, len(result["stable"]))
        self.assertEqual("1/4, verified", result["stable"][0]["agreement"])
        self.assertEqual("Run check.py --items a.json without --ref.", result["stable"][0]["concrete_trigger"])
        # Downgraded 2/4 nitpick moved to contested as suggestion; refuted 2/4 removed completely
        self.assertEqual(1, len(result["contested"]))
        self.assertEqual("suggestion", result["contested"][0]["severity"])
        self.assertEqual(2, len(result["filtered"]))
        text = result["distilled"]
        self.assertNotIn("Clean:", text)
        self.assertIn("1. [IMPORTANT] Silent exit 0 when ref missing (1/4, verified)", text)
        self.assertIn("- Trigger: Run check.py --items a.json without --ref.", text)
        self.assertIn("## Filtered / downgraded by verification", text)
        self.assertIn("[refuted] Phantom null dereference (2/4) - Line 38 already raises ValueError when cfg is None.", text)

        # When ALL blocking clusters are refuted/downgraded, report renders Clean
        clusters_clean = self._bound_clusters(
            {
                "clusters": [
                    {
                        "finding_refs": [{"review": 1, "finding": 1}, {"review": 2, "finding": 1}],
                        "verification": "downgrade_to_suggestion",
                        "verification_reason": "Defensive hardening only.",
                    },
                    {
                        "finding_refs": [{"review": 1, "finding": 2}, {"review": 2, "finding": 2}],
                        "verification": "refuted",
                        "verification_reason": "Guarded at line 38.",
                    },
                    {
                        "finding_refs": [{"review": 3, "finding": 1}],
                        "verification": "refuted",
                        "verification_reason": "Guarded at line 85.",
                    },
                ]
            },
            distiller_req,
        )
        clean_res = self.helper.distill_reviews(reviews, clusters_clean, packet=packet)
        self.assertEqual([], clean_res["stable"])
        self.assertIn("Clean: no important or critical finding reached ensemble agreement.", clean_res["distilled"])

    def test_option_injection_rejected_on_target_and_exclusions_but_allowed_in_review_text(self):
        for bad_target in ("--output=foo", " -n"):
            with self.subTest(bad_target=bad_target):
                with self.assertRaisesRegex(self.helper.ContractError, "target must not start with '-'"):
                    self._build_packet("codex", bad_target, reviewers=1)

        for bad_exclusion in ("--exec=bad", " -rf"):
            with self.subTest(bad_exclusion=bad_exclusion):
                with self.assertRaisesRegex(self.helper.ContractError, "exclusion must not start with '-'"):
                    self._build_packet("codex", "main...HEAD", exclusions=[bad_exclusion], reviewers=1)

        packet = self._build_packet("codex", "example.py", reviewers=1)
        reviews = self._bound_reviews(
            [
                {
                    "verdict": "has-issues",
                    "unchecked": ["- Live SQLite tests were not executed."],
                    "findings": [
                        {
                            "issue": "--verify-test-cmd rejects leading dashes in user arguments.",
                            "severity": "important",
                        }
                    ],
                }
            ],
            packet,
        )
        req = self.helper.build_distiller_request(reviews, packet)
        clusters = self._bound_clusters({"clusters": [{"finding_refs": [{"review": 1, "finding": 1}]}]}, req)
        res = self.helper.distill_reviews(reviews, clusters, packet=packet)
        self.assertEqual("- Live SQLite tests were not executed.", res["unchecked"][0])
        self.assertEqual("--verify-test-cmd rejects leading dashes in user arguments.", res["contested"][0]["issue"])

    def test_git_range_prompt_rendering_is_syntactic_idempotent_and_preserves_canonical_input(self):
        packet = self._build_packet(
            "codex",
            "main...HEAD",
            repo=".",
            exclusions=["docs/plans/progress.md"],
            reviewers=2,
        )
        self.assertEqual("main...HEAD", packet["canonical"]["input"]["target"])
        expected_target = 'TARGET: main...HEAD -- ":(exclude)docs/plans/progress.md"'
        for req in packet["canonical"]["review_requests"]:
            self.assertIn(expected_target, req["prompt"])
        reviews = self._bound_reviews(
            [
                {"verdict": "good", "findings": [], "unchecked": []},
                {"verdict": "good", "findings": [], "unchecked": []},
            ],
            packet,
        )
        distiller_req = self.helper.build_distiller_request(reviews, packet)
        self.assertIn(expected_target, distiller_req["prompt"])
        clusters = self._bound_clusters({"clusters": []}, distiller_req)
        self.assertEqual(["good", "good"], self.helper.distill_reviews(reviews, clusters, packet=packet)["reviewer_verdicts"])

        # Explicit `--` separator (including trailing space stripped by _required_text) forces Git-range handling
        forced = self._build_packet(
            "codex",
            "main..fix.py -- ",
            exclusions=["docs/plans/progress.md"],
            reviewers=1,
        )
        self.assertEqual("main..fix.py --", forced["canonical"]["input"]["target"])
        self.assertIn(
            'TARGET: main..fix.py -- ":(exclude)docs/plans/progress.md"\n',
            forced["canonical"]["review_requests"][0]["prompt"],
        )

        # Dotted version/rc refs are still treated as Git ranges
        for git_range in ("main..v1.0.rc1", "v1.0..v1.0.post1", "v1.0.0..v1.1.0", "HEAD~3..HEAD"):
            with self.subTest(git_range=git_range):
                pkt = self._build_packet("codex", git_range, exclusions=["docs/a.md"], reviewers=1)
                self.assertIn(
                    f'TARGET: {git_range} -- ":(exclude)docs/a.md"\n',
                    pkt["canonical"]["review_requests"][0]["prompt"],
                )

        # Already-present exclusions (various pathspec syntaxes) are not duplicated
        idempotent_target = (
            'main...HEAD -- src/ :(exclude)docs/a.md \':(exclude)docs/b.md\' '
            '":(exclude)docs/c.md" :!docs/d.md :(exclude,top)docs/e.md'
        )
        pkt_idem = self._build_packet(
            "codex",
            idempotent_target,
            exclusions=["docs/a.md", "docs/b.md", "docs/c.md", "docs/d.md", "docs/e.md", "docs/f.md"],
            reviewers=1,
        )
        self.assertIn(
            f'TARGET: {idempotent_target} ":(exclude)docs/f.md"\n',
            pkt_idem["canonical"]["review_requests"][0]["prompt"],
        )

        # Non-ranges (file paths with extensions, relative/parent segments, prose, 4-dot ellipsis) stay untouched
        for non_range in (
            "main..fix.py",
            "v1..v2.md",
            "docs/v1..v2.md",
            "./main..v2",
            "plugins/p/../README.md",
            "notes -- draft.md",
            "a....b",
        ):
            with self.subTest(non_range=non_range):
                pkt = self._build_packet("codex", non_range, exclusions=["docs/a.md"], reviewers=1)
                self.assertIn(
                    f"TARGET: {non_range}\n",
                    pkt["canonical"]["review_requests"][0]["prompt"],
                )

        # Cross-shell quoting: apostrophes, spaces, Windows backslashes
        pkt_quote = self._build_packet(
            "codex",
            "main...HEAD",
            exclusions=["notes/don't read.md", r"docs\plans\progress.md"],
            reviewers=1,
        )
        prompt_quote = pkt_quote["canonical"]["review_requests"][0]["prompt"]
        self.assertIn(
            'TARGET: main...HEAD -- ":(exclude)notes/don\'t read.md" ":(exclude)docs/plans/progress.md"\n',
            prompt_quote,
        )
        self.assertNotIn("'\\''", prompt_quote)

    def test_severity_aggregation_prevents_lone_blocking_vote_escalation_and_aligns_representative(self):
        # [critical, suggestion, suggestion] without confirmation -> suggestion, R2 representative, Clean report
        packet_3 = self._build_packet("codex", "example.py", reviewers=3)
        reviews_3 = self._bound_reviews(
            [
                {
                    "verdict": "has-issues",
                    "unchecked": [],
                    "findings": [
                        {
                            "title": "Alarmist critical title",
                            "issue": "R1 critical claim.",
                            "severity": "critical",
                            "where": "a.py:1",
                            "concrete_trigger": "R1 trigger",
                        }
                    ],
                },
                {
                    "verdict": "has-issues",
                    "unchecked": [],
                    "findings": [
                        {
                            "title": "Calibrated suggestion title",
                            "issue": "R2 suggestion issue.",
                            "severity": "suggestion",
                            "where": "a.py:2",
                        }
                    ],
                },
                {
                    "verdict": "has-issues",
                    "unchecked": [],
                    "findings": [
                        {
                            "title": "Third reviewer suggestion",
                            "issue": "R3 suggestion issue.",
                            "severity": "suggestion",
                            "where": "a.py:3",
                        }
                    ],
                },
            ],
            packet_3,
        )
        req_3 = self.helper.build_distiller_request(reviews_3, packet_3)
        clusters_3 = self._bound_clusters(
            {"clusters": [{"finding_refs": [{"review": 1, "finding": 1}, {"review": 2, "finding": 1}, {"review": 3, "finding": 1}]}]},
            req_3,
        )
        res_3 = self.helper.distill_reviews(reviews_3, clusters_3, packet=packet_3)
        self.assertEqual("suggestion", res_3["stable"][0]["severity"])
        self.assertEqual("Calibrated suggestion title", res_3["stable"][0]["title"])
        self.assertEqual("R2 suggestion issue.", res_3["stable"][0]["issue"])
        self.assertEqual("a.py:2", res_3["stable"][0]["where"])
        self.assertIn("Clean: no important or critical finding reached ensemble agreement.", res_3["distilled"])

        # [critical, important] -> important (2nd-worst rank), R2 representative, still blocks Clean
        packet_2 = self._build_packet("codex", "example.py", reviewers=2)
        reviews_ci = self._bound_reviews(
            [
                {
                    "verdict": "has-issues",
                    "unchecked": [],
                    "findings": [{"title": "Critical title", "issue": "R1 critical.", "severity": "critical", "where": "a.py:1"}],
                },
                {
                    "verdict": "has-issues",
                    "unchecked": [],
                    "findings": [{"title": "Important title", "issue": "R2 important.", "severity": "important", "where": "a.py:2"}],
                },
            ],
            packet_2,
        )
        req_ci = self.helper.build_distiller_request(reviews_ci, packet_2)
        clusters_ci = self._bound_clusters(
            {"clusters": [{"finding_refs": [{"review": 1, "finding": 1}, {"review": 2, "finding": 1}]}]},
            req_ci,
        )
        res_ci = self.helper.distill_reviews(reviews_ci, clusters_ci, packet=packet_2)
        self.assertEqual("important", res_ci["stable"][0]["severity"])
        self.assertEqual("Important title", res_ci["stable"][0]["title"])
        self.assertNotIn("Clean:", res_ci["distilled"])

        # [important, suggestion] WITH adversarial confirmation -> keeps important + "(2/2, verified)", R1 representative
        reviews_is = self._bound_reviews(
            [
                {
                    "verdict": "has-issues",
                    "unchecked": [],
                    "findings": [{"title": "Confirmed blocking bug", "issue": "R1 important.", "severity": "important", "where": "a.py:10"}],
                },
                {
                    "verdict": "has-issues",
                    "unchecked": [],
                    "findings": [{"title": "Downgraded view", "issue": "R2 suggestion.", "severity": "suggestion", "where": "a.py:11"}],
                },
            ],
            packet_2,
        )
        req_is = self.helper.build_distiller_request(reviews_is, packet_2)
        clusters_is = self._bound_clusters(
            {
                "clusters": [
                    {
                        "finding_refs": [{"review": 1, "finding": 1}, {"review": 2, "finding": 1}],
                        "verification": "confirmed",
                        "verification_reason": "Verified concrete failure at line 10.",
                    }
                ]
            },
            req_is,
        )
        res_is = self.helper.distill_reviews(reviews_is, clusters_is, packet=packet_2)
        self.assertEqual("important", res_is["stable"][0]["severity"])
        self.assertEqual("2/2, verified", res_is["stable"][0]["agreement"])
        self.assertEqual("Confirmed blocking bug", res_is["stable"][0]["title"])

        # One reviewer emitting 2 findings in the same cluster counts as 1/2 (contested, not stable)
        reviews_same = self._bound_reviews(
            [
                {
                    "verdict": "has-issues",
                    "unchecked": [],
                    "findings": [
                        {"issue": "First phrasing", "severity": "important"},
                        {"issue": "Second phrasing", "severity": "important"},
                    ],
                },
                {"verdict": "good", "unchecked": [], "findings": []},
            ],
            packet_2,
        )
        req_same = self.helper.build_distiller_request(reviews_same, packet_2)
        clusters_same = self._bound_clusters(
            {"clusters": [{"finding_refs": [{"review": 1, "finding": 1}, {"review": 1, "finding": 2}]}]},
            req_same,
        )
        res_same = self.helper.distill_reviews(reviews_same, clusters_same, packet=packet_2)
        self.assertEqual([], res_same["stable"])
        self.assertEqual("1/2", res_same["contested"][0]["agreement"])

    def test_fix_deduplication_prefers_longer_specific_fix_while_unchecked_stays_concise(self):
        packet = self._build_packet("codex", "example.py", reviewers=2)
        specific_fix = "Update both plugins/p/skills/auditing-agent-contracts/SKILL.md and tests/fixtures/adequacy-review-v1.json."
        reviews = self._bound_reviews(
            [
                {
                    "verdict": "has-issues",
                    "unchecked": ["Windows runtime tests were not executed."],
                    "findings": [
                        {
                            "issue": "Fix lacks file targets",
                            "severity": "important",
                            "suggested_fix": "Update both plugin skills and fixtures.",
                        }
                    ],
                },
                {
                    "verdict": "has-issues",
                    "unchecked": ["SQLite integration tests were not executed."],
                    "findings": [
                        {
                            "issue": "Fix omits explicit file paths",
                            "severity": "important",
                            "suggested_fix": specific_fix,
                        }
                    ],
                },
            ],
            packet,
        )
        req = self.helper.build_distiller_request(reviews, packet)
        clusters = self._bound_clusters(
            {"clusters": [{"finding_refs": [{"review": 1, "finding": 1}, {"review": 2, "finding": 1}]}]},
            req,
        )
        res = self.helper.distill_reviews(reviews, clusters, packet=packet)
        self.assertEqual([specific_fix], res["stable"][0]["suggested_fixes"])
        self.assertEqual(
            [
                "Windows runtime tests were not executed.",
                "SQLite integration tests were not executed.",
            ],
            res["unchecked"],
        )

    def test_where_locator_normalization_strips_backticks_backslashes_and_leading_dot_slash(self):
        packet = self._build_packet("codex", "example.py", reviewers=2)
        reviews = self._bound_reviews(
            [
                {
                    "verdict": "has-issues",
                    "unchecked": [],
                    "findings": [
                        {"issue": "Windows backtick locator", "severity": "important", "where": r"`plugins\p\foo.py:12`"},
                        {"issue": "Comma list dot-slash", "severity": "suggestion", "where": "./a.py:1, ./b.py:2"},
                        {"issue": "Parent traversal", "severity": "suggestion", "where": "../parent.py:3"},
                    ],
                },
                {
                    "verdict": "has-issues",
                    "unchecked": [],
                    "findings": [
                        {"issue": "Windows backtick locator", "severity": "important", "where": r"./plugins\p\foo.py:12"},
                    ],
                },
            ],
            packet,
        )
        req = self.helper.build_distiller_request(reviews, packet)
        clusters = self._bound_clusters(
            {
                "clusters": [
                    {"finding_refs": [{"review": 1, "finding": 1}, {"review": 2, "finding": 1}]},
                    {"finding_refs": [{"review": 1, "finding": 2}]},
                    {"finding_refs": [{"review": 1, "finding": 3}]},
                ]
            },
            req,
        )
        res = self.helper.distill_reviews(reviews, clusters, packet=packet)
        self.assertEqual("plugins/p/foo.py:12", res["stable"][0]["where"])
        self.assertEqual("a.py:1, b.py:2", res["contested"][0]["where"])
        self.assertEqual("../parent.py:3", res["contested"][1]["where"])

        bad_multiline = self._bound_reviews(
            [{"verdict": "has-issues", "unchecked": [], "findings": [{"issue": "Multiline", "severity": "important", "where": "a.py:1\nb.py:2"}]}],
            self._build_packet("codex", "example.py", reviewers=1),
        )
        with self.assertRaisesRegex(self.helper.ContractError, "single line"):
            self.helper.build_distiller_request(bad_multiline, self._build_packet("codex", "example.py", reviewers=1))

    def test_odd_reviewer_count_gives_primary_lens_the_extra_seat(self):
        marker = "Operational, State-Transition & Fail-Open lens"
        packet_5 = self._build_packet("codex", "main...HEAD", reviewers=5)
        secondary_5 = [marker in req["prompt"] for req in packet_5["canonical"]["review_requests"]]
        self.assertEqual([False, False, False, True, True], secondary_5)

        packet_6 = self._build_packet("codex", "main...HEAD", reviewers=6)
        secondary_6 = [marker in req["prompt"] for req in packet_6["canonical"]["review_requests"]]
        self.assertEqual([False, False, False, True, True, True], secondary_6)

        contract = copy.deepcopy(self.helper.load_contract())
        contract["review"]["secondary_lens_min_reviewers"] = 3
        with mock.patch.object(self.helper, "load_contract", return_value=contract):
            packet_3 = self._build_packet("codex", "main...HEAD", reviewers=3)
        secondary_3 = [marker in req["prompt"] for req in packet_3["canonical"]["review_requests"]]
        self.assertEqual([False, False, True], secondary_3)

    def test_clean_report_with_agreed_suggestions_uses_non_blocking_heading(self):
        packet = self._build_packet("codex", "example.py", reviewers=2)
        sugg_reviews = self._bound_reviews(
            [
                {
                    "verdict": "has-issues",
                    "unchecked": [],
                    "findings": [
                        {
                            "title": "Clarify helper naming",
                            "issue": "Rename internal helper for clarity.",
                            "severity": "suggestion",
                            "where": "helper.py:12",
                        }
                    ],
                },
                {
                    "verdict": "has-issues",
                    "unchecked": [],
                    "findings": [
                        {
                            "title": "Clarify helper naming",
                            "issue": "Helper name is slightly ambiguous.",
                            "severity": "suggestion",
                            "where": "helper.py:12",
                        }
                    ],
                },
            ],
            packet,
        )
        req = self.helper.build_distiller_request(sugg_reviews, packet)
        clusters = self._bound_clusters(
            {"clusters": [{"finding_refs": [{"review": 1, "finding": 1}, {"review": 2, "finding": 1}]}]},
            req,
        )
        res = self.helper.distill_reviews(sugg_reviews, clusters, packet=packet)
        self.assertEqual("suggestion", res["stable"][0]["severity"])
        self.assertIn("Clean: no important or critical finding reached ensemble agreement.", res["distilled"])
        self.assertIn("## Agreed suggestions (2+ reviewers; non-blocking)", res["distilled"])
        self.assertNotIn("## Fix first", res["distilled"])

        empty_reviews = self._bound_reviews(
            [
                {"verdict": "good", "unchecked": [], "findings": []},
                {"verdict": "good", "unchecked": [], "findings": []},
            ],
            packet,
        )
        empty_req = self.helper.build_distiller_request(empty_reviews, packet)
        empty_clusters = self._bound_clusters({"clusters": []}, empty_req)
        empty_res = self.helper.distill_reviews(empty_reviews, empty_clusters, packet=packet)
        self.assertIn("Clean: no important or critical finding reached ensemble agreement.", empty_res["distilled"])
        self.assertIn("## Fix first (agreed by 2+ reviewers)\nNone.", empty_res["distilled"])

    def test_overflow_index_lists_omitted_titles_and_unchecked_items(self):
        packet = self._build_packet("codex", "example.py", reviewers=2)
        stable_reviews = self._bound_reviews(
            [
                {
                    "verdict": "has-issues",
                    "unchecked": [],
                    "findings": [
                        {"title": "Stable nit %d" % idx, "issue": "Detail %d." % idx, "severity": "suggestion"}
                        for idx in range(1, 7)
                    ],
                }
                for _ in range(2)
            ],
            packet,
        )
        stable_req = self.helper.build_distiller_request(stable_reviews, packet)
        stable_clusters = self._bound_clusters(
            {
                "clusters": [
                    {"finding_refs": [{"review": 1, "finding": idx}, {"review": 2, "finding": idx}]}
                    for idx in range(1, 7)
                ]
            },
            stable_req,
        )
        stable_res = self.helper.distill_reviews(stable_reviews, stable_clusters, packet=packet)
        self.assertIn("Additional agreed findings omitted by cap: 1.\nOmitted: Stable nit 6", stable_res["distilled"])

        contested_reviews = self._bound_reviews(
            [
                {
                    "verdict": "has-issues",
                    "unchecked": [
                        "Alpha service live HTTP probe did not run.",
                        "Beta queue failover integration was skipped.",
                        "Gamma cache eviction benchmark stayed unread.",
                        "Delta Windows symlink permissions remained unverified.",
                        "Epsilon migration rollback timing was not measured.",
                        "Zeta long external telemetry stream integration was never exercised under production backpressure.",
                    ],
                    "findings": [
                        {"title": "Contested note %d" % idx, "issue": "Note %d." % idx, "severity": "suggestion"}
                        for idx in range(1, 8)
                    ],
                },
                {"verdict": "good", "unchecked": [], "findings": []},
            ],
            packet,
        )
        contested_req = self.helper.build_distiller_request(contested_reviews, packet)
        contested_clusters = self._bound_clusters(
            {"clusters": [{"finding_refs": [{"review": 1, "finding": idx}]} for idx in range(1, 8)]},
            contested_req,
        )
        contested_res = self.helper.distill_reviews(contested_reviews, contested_clusters, packet=packet)
        self.assertIn(
            "Additional single-reviewer findings omitted by cap: 2.\nOmitted: Contested note 6; Contested note 7",
            contested_res["distilled"],
        )
        self.assertIn(
            "Additional unchecked items omitted by cap: 1.\nOmitted: Zeta long external telemetry stream integration was never exercised...",
            contested_res["distilled"],
        )

    def test_explicit_models_and_reasoning_effort_enforcement(self):
        for bad_cli in (
            ["packet", "--harness", "codex", "--target", "example.py"],
            ["packet", "--harness", "codex", "--target", "example.py", "--reviewer-model", "claude-sonnet-4-6"],
            ["packet", "--harness", "codex", "--target", "example.py", "--distiller-model", "claude-sonnet-4-6"],
            [
                "packet",
                "--harness",
                "codex",
                "--target",
                "example.py",
                "--reviewer-model",
                "codex",
                "--distiller-model",
                "claude-sonnet-4-6",
            ],
        ):
            with self.subTest(bad_cli=bad_cli):
                proc = subprocess.run(
                    [sys.executable, "-B", str(HELPER_PATH), *bad_cli],
                    text=True,
                    encoding="utf-8",
                    capture_output=True,
                )
                self.assertEqual(2, proc.returncode, proc.stdout + proc.stderr)

        for bad_model in (
            "",
            "   ",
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
            "-flag-injection",
            "claude-sonnet-4-6\ninjected",
        ):
            with self.subTest(bad_model=bad_model):
                with self.assertRaises(self.helper.ContractError):
                    self.helper.build_packet(
                        "codex",
                        "example.py",
                        reviewers=1,
                        reviewer_model=bad_model,
                        distiller_model="claude-sonnet-4-6",
                    )
                with self.assertRaises(self.helper.ContractError):
                    self.helper.build_packet(
                        "codex",
                        "example.py",
                        reviewers=1,
                        reviewer_model="claude-sonnet-4-6",
                        distiller_model=bad_model,
                    )

        with self.assertRaises(self.helper.ContractError):
            self.helper.build_packet(
                "codex",
                "example.py",
                reviewers=1,
                reviewer_model="claude-sonnet-4-6",
                distiller_model="claude-sonnet-4-6",
                reasoning_effort="-high",
            )

        packet = self.helper.build_packet(
            "antigravity",
            "example.py",
            reviewers=1,
            reviewer_model="inherit:gemini-2.5-pro",
            distiller_model="gpt-5.3-codex",
            reasoning_effort="high",
        )
        self.assertNotIn("model", packet["transport"])
        self.assertEqual("inherit:gemini-2.5-pro", packet["canonical"]["input"]["reviewer_model"])
        self.assertEqual("gpt-5.3-codex", packet["canonical"]["input"]["distiller_model"])
        self.assertEqual("high", packet["canonical"]["input"]["reasoning_effort"])

        reviews = self._bound_reviews([{"verdict": "good", "findings": [], "unchecked": []}], packet)
        distiller_req = self.helper.build_distiller_request(reviews, packet)
        clusters = self._bound_clusters({"clusters": []}, distiller_req)
        res = self.helper.distill_reviews(reviews, clusters, packet=packet)
        self.assertEqual(
            {
                "reviewer": "inherit:gemini-2.5-pro",
                "distiller": "gpt-5.3-codex",
                "reasoning_effort": "high",
            },
            res["models"],
        )
        self.assertIn(
            "Models: reviewers=inherit:gemini-2.5-pro | distiller=gpt-5.3-codex | reasoning_effort=high",
            res["distilled"],
        )

        tampered = copy.deepcopy(packet)
        tampered["canonical"]["input"]["reviewer_model"] = "claude-opus-4-6"
        with self.assertRaisesRegex(self.helper.ContractError, "canonical"):
            self.helper.build_distiller_request(reviews, tampered)
        with self.assertRaisesRegex(self.helper.ContractError, "canonical"):
            self.helper.distill_reviews(reviews, clusters, packet=tampered)


class AdequacyReviewInstalledCopyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.helper = load_helper()
        cls.validator = load_validator()

    def test_helper_self_check_runs_from_an_installed_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = Path(tmp) / "p"
            shutil.copytree(PLUGIN_ROOT, plugin)
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(
                        plugin
                        / "skills"
                        / "adequacy-review"
                        / "scripts"
                        / "adequacy_review.py"
                    ),
                    "self-check",
                ],
                text=True,
                encoding="utf-8",
                capture_output=True,
            )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn('"contract_version": 1', result.stdout)
        self.assertIn('"claude-code"', result.stdout)
        self.assertIn('"codex"', result.stdout)

    def test_validator_flags_adapter_contract_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = Path(tmp) / "p"
            shutil.copytree(PLUGIN_ROOT, plugin)
            adapter = (
                plugin
                / "skills"
                / "adequacy-review"
                / "references"
                / "codex.md"
            )
            adapter.write_text(
                adapter.read_text(encoding="utf-8").replace("contract-v1.json", "contract.json"),
                encoding="utf-8",
            )
            errors = self.validator.validate_package(plugin)
        self.assertIn("Codex adequacy-review adapter does not load contract-v1.json", errors)

    def test_validator_flags_changed_contract_invariant(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = Path(tmp) / "p"
            shutil.copytree(PLUGIN_ROOT, plugin)
            contract_path = plugin / "skills" / "adequacy-review" / "contract-v1.json"
            contract = json.loads(contract_path.read_text(encoding="utf-8"))
            contract["distillation"]["agreement_threshold"] = 0
            contract_path.write_text(json.dumps(contract), encoding="utf-8")
            errors = self.validator.validate_package(plugin)
        self.assertIn("adequacy-review contract self-check failed", errors)

    def test_validator_flags_empty_reviewer_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = Path(tmp) / "p"
            shutil.copytree(PLUGIN_ROOT, plugin)
            contract_path = plugin / "skills" / "adequacy-review" / "contract-v1.json"
            contract = json.loads(contract_path.read_text(encoding="utf-8"))
            contract["reviewer_schema"] = {}
            contract_path.write_text(json.dumps(contract), encoding="utf-8")
            errors = self.validator.validate_package(plugin)
        self.assertIn("adequacy-review contract self-check failed", errors)

    def test_contract_rejects_nested_schema_contradictions(self):
        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        mutations = {
            "finding issue type": lambda value: value["reviewer_schema"]["properties"][
                "findings"
            ]["items"]["properties"]["issue"].update(type="integer"),
            "clusters type": lambda value: value["distiller_schema"]["properties"][
                "clusters"
            ].update(type="string"),
            "defaults container": lambda value: value.update(defaults=[]),
            "finding schema container": lambda value: value["reviewer_schema"][
                "properties"
            ]["findings"].update(items=[]),
            "review step container": lambda value: value["review"].update(
                required_steps=[7, 8]
            ),
            "unsupported findings constraint": lambda value: value[
                "reviewer_schema"
            ]["properties"]["findings"].update(maxItems=0),
            "unsupported reference constraint": lambda value: value[
                "distiller_schema"
            ]["properties"]["clusters"]["items"]["properties"][
                "finding_refs"
            ]["items"]["properties"]["review"].update(maximum=1),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                changed = json.loads(json.dumps(contract))
                mutate(changed)
                path = Path(tmp) / "contract.json"
                path.write_text(json.dumps(changed), encoding="utf-8")
                with self.assertRaises(self.helper.ContractError):
                    self.helper.load_contract(path)

    def test_contract_rejects_excess_v1_fields(self):
        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        mutations = {
            "root": lambda value: value.update(extra=True),
            "defaults": lambda value: value["defaults"].update(extra=True),
            "review": lambda value: value["review"].update(extra=True),
            "distillation": lambda value: value["distillation"].update(extra=True),
            "reviewer property": lambda value: value["reviewer_schema"][
                "properties"
            ].update(extra={"type": "string"}),
            "distiller property": lambda value: value["distiller_schema"][
                "properties"
            ].update(extra={"type": "string"}),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                changed = copy.deepcopy(contract)
                mutate(changed)
                path = Path(tmp) / "contract.json"
                path.write_text(json.dumps(changed), encoding="utf-8")
                with self.assertRaises(self.helper.ContractError):
                    self.helper.load_contract(path)

    def test_contract_rejects_prompt_template_drift(self):
        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        mutations = {
            "missing spec placeholder": lambda value: value["review"].update(
                spec_present="SEALED SPEC"
            ),
            "unknown repo placeholder": lambda value: value["review"].update(
                repo_present="REPO: {project}"
            ),
            "missing count placeholder": lambda value: value["distillation"].update(
                stable_omitted_line="Additional findings omitted."
            ),
            "wrong heading placeholder": lambda value: value["distillation"].update(
                heading_template="## {title}"
            ),
            "incomplete finding template": lambda value: value["distillation"].update(
                finding_line_template="{index}. {title}"
            ),
            "incomplete summary line": lambda value: value["distillation"].update(
                summary_line_template="Verdicts: {verdicts}"
            ),
            "incomplete where line": lambda value: value["distillation"].update(
                where_line_template="Where"
            ),
            "missing contested omitted count": lambda value: value["distillation"].update(
                contested_omitted_line="Additional single-reviewer findings omitted."
            ),
            "invalid contested cap": lambda value: value["distillation"].update(
                contested_cap=0
            ),
            "title max chars too small": lambda value: value["distillation"].update(
                title_max_chars=10
            ),
            "invalid unchecked cap": lambda value: value["distillation"].update(
                unchecked_cap=0
            ),
            "invalid secondary lens min": lambda value: value["review"].update(
                secondary_lens_min_reviewers=1
            ),
            "empty finding separator": lambda value: value["distillation"].update(
                finding_separator=""
            ),
            "missing omitted index placeholder": lambda value: value["distillation"].update(
                omitted_index_template="Omitted."
            ),
            "empty omitted index separator": lambda value: value["distillation"].update(
                omitted_index_separator=""
            ),
            "empty non-blocking stable heading": lambda value: value["distillation"].update(
                stable_non_blocking_heading="   "
            ),
            "incomplete models line": lambda value: value["distillation"].update(
                models_line_template="Models: {reviewer_model}"
            ),
            "incomplete models effort line": lambda value: value["distillation"].update(
                models_effort_line_template="Models: {reviewer_model} | {distiller_model}"
            ),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                changed = json.loads(json.dumps(contract))
                mutate(changed)
                path = Path(tmp) / "contract.json"
                path.write_text(json.dumps(changed), encoding="utf-8")
                with self.assertRaises(self.helper.ContractError):
                    self.helper.load_contract(path)


if __name__ == "__main__":
    unittest.main()
