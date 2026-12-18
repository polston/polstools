#!/usr/bin/env python3
"""Render and distill the versioned portable adequacy-review contract."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path
import re
import string
import sys


SKILL_ROOT = Path(__file__).resolve().parent.parent
CONTRACT_PATH = SKILL_ROOT / "contract-v1.json"
ADAPTERS = {
    "antigravity": "references/antigravity.md",
    "claude-code": "references/claude-code.md",
    "codex": "references/codex.md",
}


class ContractError(ValueError):
    pass


SCHEMA_KEYWORDS = {
    "additionalProperties",
    "const",
    "description",
    "enum",
    "items",
    "minLength",
    "minimum",
    "properties",
    "required",
    "type",
}
SCHEMA_TYPES = {"array", "integer", "object", "string"}
LINE_BOUNDARIES = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
DISALLOWED_MODEL_NAMES = frozenset(
    {
        "auto",
        "default",
        "inherit",
        "inherited",
        "parent",
        "same",
        "none",
        "null",
        "unknown",
        "n/a",
        "na",
        "tbd",
        "claude",
        "claude-code",
        "codex",
        "antigravity",
        "agy",
        "openai",
        "anthropic",
        "google",
    }
)
_NON_REF_FILE_EXTENSIONS = frozenset(
    {
        ".bat",
        ".c",
        ".cfg",
        ".cmd",
        ".cpp",
        ".cs",
        ".css",
        ".csv",
        ".env",
        ".gif",
        ".go",
        ".gz",
        ".h",
        ".hpp",
        ".html",
        ".ini",
        ".java",
        ".jpeg",
        ".jpg",
        ".js",
        ".json",
        ".jsx",
        ".kt",
        ".lock",
        ".log",
        ".md",
        ".pdf",
        ".php",
        ".png",
        ".ps1",
        ".py",
        ".rb",
        ".rs",
        ".rst",
        ".scss",
        ".sh",
        ".sql",
        ".svg",
        ".tar",
        ".toml",
        ".ts",
        ".tsx",
        ".txt",
        ".xml",
        ".yaml",
        ".yml",
        ".zip",
    }
)
_EXPLICIT_GIT_SEPARATOR_RE = re.compile(r"^(\S+)\s+--(?:\s+(.*))?$")
_PATHSPEC_TOKEN_RE = re.compile(r'"(?:\\.|[^"])*"|\'(?:\\.|[^\'])*\'|\S+')
_EXCLUDE_MAGIC_RE = re.compile(r"^:\(([^)]*)\)(.*)$")
_REDUNDANT_DOT_SLASH_RE = re.compile(r"(?:^|(?<=[\s,;]))(?:\./)+")


def _validate_schema_keywords(schema, label):
    if not isinstance(schema, dict):
        raise ContractError(label + " schema must be an object")
    if set(schema) - SCHEMA_KEYWORDS:
        raise ContractError(label + " schema uses unsupported constraints")
    schema_type = schema.get("type")
    if schema_type not in SCHEMA_TYPES:
        raise ContractError(label + " schema type is invalid")
    if "additionalProperties" in schema and (
        schema_type != "object" or type(schema["additionalProperties"]) is not bool
    ):
        raise ContractError(label + " schema additionalProperties is invalid")
    if "required" in schema and (
        schema_type != "object"
        or not isinstance(schema["required"], list)
        or not all(isinstance(item, str) for item in schema["required"])
        or len(schema["required"]) != len(set(schema["required"]))
    ):
        raise ContractError(label + " schema required fields are invalid")
    if "enum" in schema and (
        not isinstance(schema["enum"], list)
        or not schema["enum"]
        or any(not _schema_type_matches(item, schema_type) for item in schema["enum"])
        or len({json.dumps(item, sort_keys=True) for item in schema["enum"]})
        != len(schema["enum"])
    ):
        raise ContractError(label + " schema enum is invalid")
    if "const" in schema and not _schema_type_matches(schema["const"], schema_type):
        raise ContractError(label + " schema const is invalid")
    if "minLength" in schema and (
        schema_type != "string"
        or type(schema["minLength"]) is not int
        or schema["minLength"] < 0
    ):
        raise ContractError(label + " schema minLength is invalid")
    if "minimum" in schema and (
        schema_type != "integer"
        or type(schema["minimum"]) is not int
    ):
        raise ContractError(label + " schema minimum is invalid")
    properties = schema.get("properties")
    if properties is not None:
        if not isinstance(properties, dict):
            raise ContractError(label + " schema properties are invalid")
        if schema_type != "object":
            raise ContractError(label + " schema properties are invalid")
        required = schema.get("required", [])
        if set(required) - set(properties):
            raise ContractError(label + " schema required fields are invalid")
        for name, nested in properties.items():
            _validate_schema_keywords(nested, label + "." + name)
    if "items" in schema:
        if schema_type != "array":
            raise ContractError(label + " schema items are invalid")
        _validate_schema_keywords(schema["items"], label + ".items")


def _schema_type_matches(value, schema_type):
    return {
        "array": isinstance(value, list),
        "integer": type(value) is int,
        "object": isinstance(value, dict),
        "string": isinstance(value, str),
    }.get(schema_type, False)


def _validate_schema_value(value, schema, label):
    schema_type = schema["type"]
    if not _schema_type_matches(value, schema_type):
        raise ContractError(label + " has an invalid type")
    if "enum" in schema and value not in schema["enum"]:
        raise ContractError(label + " is outside the contract enum")
    if "const" in schema and value != schema["const"]:
        if label.endswith(".request_id"):
            raise ContractError(
                label.rsplit(".", 1)[0] + " request identity does not match contract"
            )
        if label.endswith(".reviews_sha256"):
            raise ContractError("distiller reviews digest does not match review results")
        raise ContractError(label + " does not match the contract identity")
    if schema_type == "string" and len(value) < schema.get("minLength", 0):
        raise ContractError(label + " is shorter than the contract minimum")
    if schema_type == "integer" and value < schema.get("minimum", value):
        raise ContractError(label + " is below the contract minimum")
    if schema_type == "object":
        properties = schema.get("properties", {})
        missing = [name for name in schema.get("required", []) if name not in value]
        if missing:
            raise ContractError(
                label + " is missing required fields: " + ", ".join(missing)
            )
        if schema.get("additionalProperties") is False and set(value) - set(properties):
            raise ContractError(label + " contains excess fields")
        for name, nested in properties.items():
            if name in value:
                _validate_schema_value(value[name], nested, label + "." + name)
    if schema_type == "array":
        for index, item in enumerate(value):
            _validate_schema_value(item, schema["items"], "%s[%d]" % (label, index))


def _validate_template(value, expected_fields, label):
    if not isinstance(value, str) or not value.strip():
        raise ContractError(label + " template is invalid")
    fields = []
    try:
        parsed = string.Formatter().parse(value)
        for unused_literal, field, format_spec, conversion in parsed:
            if field is None:
                continue
            if format_spec or conversion or "." in field or "[" in field:
                raise ContractError(label + " template is invalid")
            fields.append(field)
    except ValueError:
        raise ContractError(label + " template is invalid") from None
    if set(fields) != set(expected_fields):
        raise ContractError(label + " template placeholders are invalid")


def load_contract(path=CONTRACT_PATH):
    try:
        contract = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError("adequacy-review contract is unreadable") from exc
    required = {
        "contract_version",
        "defaults",
        "inputs",
        "reviewer_schema",
        "distiller_schema",
        "review",
        "distillation",
    }
    if not isinstance(contract, dict) or set(contract) != required:
        raise ContractError("adequacy-review contract is incomplete")
    if contract["contract_version"] != 1:
        raise ContractError("unsupported adequacy-review contract version")
    defaults = contract["defaults"]
    inputs = contract["inputs"]
    reviewer_schema = contract["reviewer_schema"]
    distiller_schema = contract["distiller_schema"]
    review = contract["review"]
    distillation = contract["distillation"]
    if not all(
        isinstance(value, dict)
        for value in (
            defaults,
            inputs,
            reviewer_schema,
            distiller_schema,
            review,
            distillation,
        )
    ):
        raise ContractError("adequacy-review contract containers are invalid")
    if (
        set(defaults) != {"reviewers"}
        or type(defaults.get("reviewers")) is not int
        or defaults["reviewers"] < 1
    ):
        raise ContractError("default reviewer count must be positive")
    if (
        set(inputs)
        != {
            "target",
            "spec",
            "repo",
            "exclusions",
            "reviewers",
            "reviewer_model",
            "distiller_model",
            "reasoning_effort",
        }
        or not all(
            isinstance(value, str) and value.strip() for value in inputs.values()
        )
    ):
        raise ContractError("contract inputs are invalid")
    _validate_schema_keywords(reviewer_schema, "reviewer")
    _validate_schema_keywords(distiller_schema, "distiller")
    try:
        reviewer_properties = reviewer_schema["properties"]
        findings_schema = reviewer_properties["findings"]
        finding_schema = findings_schema["items"]
        unchecked_schema = reviewer_properties["unchecked"]
        distiller_properties = distiller_schema["properties"]
        clusters_schema = distiller_properties["clusters"]
        cluster_schema = clusters_schema["items"]
        cluster_properties = cluster_schema["properties"]
        finding_refs_schema = cluster_properties["finding_refs"]
        reference_schema = finding_refs_schema["items"]
    except (KeyError, TypeError):
        raise ContractError("reviewer or distiller schema is incomplete") from None
    if not all(
        isinstance(value, dict)
        for value in (
            reviewer_properties,
            findings_schema,
            finding_schema,
            unchecked_schema,
            distiller_properties,
            clusters_schema,
            cluster_schema,
            cluster_properties,
            finding_refs_schema,
            reference_schema,
        )
    ):
        raise ContractError("reviewer or distiller schema containers are invalid")
    if (
        reviewer_schema.get("type") != "object"
        or reviewer_schema.get("additionalProperties") is not False
        or reviewer_schema.get("required")
        != ["request_id", "verdict", "findings", "unchecked"]
        or set(reviewer_properties)
        != {"request_id", "verdict", "findings", "unchecked"}
    ):
        raise ContractError("reviewer schema root is invalid")
    if reviewer_properties.get("request_id", {}).get("type") != "string":
        raise ContractError("reviewer request identity schema is invalid")
    verdict_schema = reviewer_properties.get("verdict", {})
    if (
        verdict_schema.get("type") != "string"
        or not isinstance(verdict_schema.get("enum"), list)
        or not verdict_schema["enum"]
    ):
        raise ContractError("reviewer verdict schema is invalid")
    if (
        findings_schema.get("type") != "array"
        or finding_schema.get("type") != "object"
        or finding_schema.get("additionalProperties") is not False
        or finding_schema.get("required") != ["issue", "severity"]
    ):
        raise ContractError("reviewer finding schema is invalid")
    finding_properties = finding_schema.get("properties", {})
    if not isinstance(finding_properties, dict):
        raise ContractError("reviewer finding schema is invalid")
    if set(finding_properties) != {
        "title",
        "issue",
        "severity",
        "where",
        "concrete_trigger",
        "suggested_fix",
        "agreement_key",
    }:
        raise ContractError("reviewer finding schema is invalid")
    if finding_properties.get("issue", {}).get("type") != "string":
        raise ContractError("reviewer issue schema is invalid")
    severity_schema = finding_properties.get("severity", {})
    if (
        severity_schema.get("type") != "string"
        or not isinstance(severity_schema.get("enum"), list)
        or not severity_schema["enum"]
    ):
        raise ContractError("reviewer severity schema is invalid")
    for field in ("title", "where", "concrete_trigger", "suggested_fix", "agreement_key"):
        if finding_properties.get(field, {}).get("type") != "string":
            raise ContractError("reviewer optional field schema is invalid")
    if unchecked_schema.get("type") != "array" or unchecked_schema.get("items", {}).get(
        "type"
    ) != "string":
        raise ContractError("reviewer unchecked schema is invalid")
    if (
        distiller_schema.get("type") != "object"
        or distiller_schema.get("additionalProperties") is not False
        or distiller_schema.get("required") != ["clusters", "reviews_sha256"]
        or set(distiller_properties) != {"clusters", "reviews_sha256"}
        or clusters_schema.get("type") != "array"
    ):
        raise ContractError("distiller schema root is invalid")
    if distiller_properties.get("reviews_sha256", {}).get("type") != "string":
        raise ContractError("distiller reviews digest schema is invalid")
    if (
        cluster_schema.get("type") != "object"
        or cluster_schema.get("additionalProperties") is not False
        or cluster_schema.get("required") != ["finding_refs"]
        or set(cluster_properties)
        != {"finding_refs", "verification", "verification_reason"}
        or finding_refs_schema.get("type") != "array"
    ):
        raise ContractError("distiller cluster schema is invalid")
    verification_schema = cluster_properties.get("verification", {})
    if (
        verification_schema.get("type") != "string"
        or not isinstance(verification_schema.get("enum"), list)
        or not verification_schema["enum"]
    ):
        raise ContractError("distiller verification schema is invalid")
    if cluster_properties.get("verification_reason", {}).get("type") != "string":
        raise ContractError("distiller verification_reason schema is invalid")
    if (
        reference_schema.get("type") != "object"
        or reference_schema.get("additionalProperties") is not False
        or reference_schema.get("required") != ["review", "finding"]
        or set(reference_schema.get("properties", {})) != {"review", "finding"}
    ):
        raise ContractError("distiller finding reference schema is invalid")
    for field in ("review", "finding"):
        value = reference_schema.get("properties", {}).get(field, {})
        if value.get("type") != "integer" or value.get("minimum") != 1:
            raise ContractError("distiller finding reference schema is invalid")
    required_review_fields = {
        "preamble",
        "target_line",
        "target_instruction",
        "spec_present",
        "spec_absent",
        "repo_present",
        "repo_absent",
        "exclusions_present",
        "exclusions_absent",
        "steps_heading",
        "step_line_template",
        "required_steps",
        "secondary_lens_min_reviewers",
        "secondary_lens_heading",
        "secondary_lens_steps",
        "report",
        "reviewer_schema_heading",
    }
    if not isinstance(review, dict) or set(review) != required_review_fields:
        raise ContractError("review prompt contract is incomplete")
    if (
        type(review["secondary_lens_min_reviewers"]) is not int
        or review["secondary_lens_min_reviewers"] < 2
    ):
        raise ContractError("secondary lens minimum reviewers must be at least 2")
    for step_field in ("required_steps", "secondary_lens_steps"):
        steps = review[step_field]
        if (
            not isinstance(steps, list)
            or not steps
            or not all(
                isinstance(step, dict) and set(step) == {"label", "instruction"}
                for step in steps
            )
            or not all(
                isinstance(step["label"], str) and step["label"].strip()
                for step in steps
            )
            or len({step["label"] for step in steps}) != len(steps)
            or not all(
                isinstance(step.get("instruction"), str)
                and step["instruction"].strip()
                for step in steps
            )
        ):
            raise ContractError("review steps are invalid")
    for field in required_review_fields - {
        "required_steps",
        "secondary_lens_steps",
        "secondary_lens_min_reviewers",
    }:
        if not isinstance(review[field], str) or not review[field].strip():
            raise ContractError("review prompt contract is invalid")
    _validate_template(review["spec_present"], {"spec"}, "spec_present")
    _validate_template(review["repo_present"], {"repo"}, "repo_present")
    _validate_template(review["target_line"], {"target"}, "target_line")
    _validate_template(
        review["exclusions_present"], {"exclusions"}, "exclusions_present"
    )
    _validate_template(
        review["step_line_template"],
        {"index", "label", "instruction"},
        "step_line",
    )
    required_distillation_fields = {
        "agreement_threshold",
        "stable_cap",
        "stable_uncapped_severities",
        "contested_cap",
        "unchecked_cap",
        "title_max_chars",
        "severity_order",
        "summary_heading",
        "summary_line_template",
        "summary_none_label",
        "models_line_template",
        "models_effort_line_template",
        "stable_heading",
        "stable_non_blocking_heading",
        "contested_heading",
        "filtered_heading",
        "unchecked_heading",
        "stable_omitted_line",
        "contested_omitted_line",
        "unchecked_omitted_line",
        "omitted_index_template",
        "omitted_index_separator",
        "heading_template",
        "finding_line_template",
        "verified_agreement_template",
        "where_line_template",
        "why_line_template",
        "trigger_line_template",
        "fix_line_template",
        "fix_diverged_heading",
        "fix_diverged_item_template",
        "filtered_item_template",
        "filtered_default_reason",
        "finding_separator",
        "unchecked_item_template",
        "empty_findings_line",
        "empty_unchecked_line",
        "clean_line",
        "semantic_instruction",
        "reviews_heading",
        "distiller_schema_heading",
        "reviewer_verdicts_heading",
        "verdict_line_template",
        "verdict_separator",
        "clean_blocking_severities",
        "downgraded_severity",
        "verification_confirmed_label",
        "verification_downgrade_label",
        "verification_refuted_label",
        "section_order",
        "ranking_tiebreakers",
    }
    if set(distillation) != required_distillation_fields:
        raise ContractError("distillation contract fields are invalid")
    if (
        type(distillation["agreement_threshold"]) is not int
        or distillation["agreement_threshold"] < 1
    ):
        raise ContractError("agreement threshold must be positive")
    if type(distillation["stable_cap"]) is not int or distillation["stable_cap"] < 1:
        raise ContractError("stable finding cap must be positive")
    if (
        type(distillation["contested_cap"]) is not int
        or distillation["contested_cap"] < 1
    ):
        raise ContractError("contested finding cap must be positive")
    if (
        type(distillation["unchecked_cap"]) is not int
        or distillation["unchecked_cap"] < 1
    ):
        raise ContractError("unchecked item cap must be positive")
    if (
        type(distillation["title_max_chars"]) is not int
        or distillation["title_max_chars"] < 20
    ):
        raise ContractError("title max chars must be at least 20")
    severity_order = distillation["severity_order"]
    if (
        not isinstance(severity_order, list)
        or not severity_order
        or not all(isinstance(item, str) and item.strip() for item in severity_order)
        or len(severity_order) != len(set(severity_order))
        or severity_schema["enum"] != severity_order
    ):
        raise ContractError("severity order is invalid")
    separator_fields = {
        "finding_separator",
        "verdict_separator",
        "omitted_index_separator",
    }
    for field in separator_fields:
        if not isinstance(distillation.get(field), str) or not distillation[field]:
            raise ContractError("distillation separator is invalid")
    for field in required_distillation_fields - {
        "agreement_threshold",
        "stable_cap",
        "stable_uncapped_severities",
        "contested_cap",
        "unchecked_cap",
        "title_max_chars",
        "severity_order",
        "clean_blocking_severities",
        "section_order",
        "ranking_tiebreakers",
    } - separator_fields:
        if not isinstance(distillation.get(field), str) or not distillation[field].strip():
            raise ContractError("distillation text is invalid")
    blocking = distillation["clean_blocking_severities"]
    if (
        not isinstance(blocking, list)
        or not all(item in severity_order for item in blocking)
        or len(blocking) != len(set(blocking))
    ):
        raise ContractError("clean blocking severities are invalid")
    uncapped = distillation["stable_uncapped_severities"]
    if (
        not isinstance(uncapped, list)
        or not all(item in severity_order for item in uncapped)
        or len(uncapped) != len(set(uncapped))
    ):
        raise ContractError("stable uncapped severities are invalid")
    section_order = distillation["section_order"]
    if (
        not isinstance(section_order, list)
        or len(section_order) != 5
        or set(section_order)
        != {"summary", "stable", "contested", "unchecked", "verdicts"}
    ):
        raise ContractError("distillation section order is invalid")
    ranking_tiebreakers = distillation["ranking_tiebreakers"]
    if (
        not isinstance(ranking_tiebreakers, list)
        or len(ranking_tiebreakers) != 3
        or set(ranking_tiebreakers)
        != {"severity", "agreement_desc", "first_seen"}
    ):
        raise ContractError("distillation ranking policy is invalid")
    _validate_template(
        distillation["summary_line_template"],
        {"verdicts", "stable_total", "stable_breakdown", "contested_total"},
        "summary_line",
    )
    _validate_template(
        distillation["models_line_template"],
        {"reviewer_model", "distiller_model"},
        "models_line",
    )
    _validate_template(
        distillation["models_effort_line_template"],
        {"reviewer_model", "distiller_model", "reasoning_effort"},
        "models_effort_line",
    )
    _validate_template(
        distillation["stable_omitted_line"], {"count"}, "stable_omitted_line"
    )
    _validate_template(
        distillation["contested_omitted_line"], {"count"}, "contested_omitted_line"
    )
    _validate_template(
        distillation["unchecked_omitted_line"], {"count"}, "unchecked_omitted_line"
    )
    _validate_template(
        distillation["omitted_index_template"], {"items"}, "omitted_index"
    )
    _validate_template(distillation["heading_template"], {"heading"}, "heading")
    _validate_template(
        distillation["finding_line_template"],
        {"index", "severity_upper", "title", "agreement"},
        "finding_line",
    )
    _validate_template(distillation["where_line_template"], {"where"}, "where_line")
    _validate_template(distillation["why_line_template"], {"issue"}, "why_line")
    _validate_template(
        distillation["trigger_line_template"], {"trigger"}, "trigger_line"
    )
    _validate_template(
        distillation["verified_agreement_template"],
        {"agreement"},
        "verified_agreement",
    )
    _validate_template(distillation["fix_line_template"], {"fix"}, "fix_line")
    _validate_template(
        distillation["fix_diverged_item_template"],
        {"index", "fix"},
        "fix_diverged_item",
    )
    _validate_template(
        distillation["filtered_item_template"],
        {"index", "disposition", "title", "agreement", "reason"},
        "filtered_item",
    )
    _validate_template(
        distillation["unchecked_item_template"], {"item"}, "unchecked_item"
    )
    _validate_template(
        distillation["verdict_line_template"], {"index", "verdict"}, "verdict_line"
    )
    if distillation["downgraded_severity"] not in severity_order:
        raise ContractError("downgraded severity is invalid")
    verification_enum = set(verification_schema["enum"])
    for key in (
        "verification_confirmed_label",
        "verification_downgrade_label",
        "verification_refuted_label",
    ):
        if distillation[key] not in verification_enum:
            raise ContractError("verification label is outside schema enum")
    return contract


def contract_sha256(path=CONTRACT_PATH):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _json_sha256(value):
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _required_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ContractError(label + " must be non-empty")
    if any(boundary in value for boundary in LINE_BOUNDARIES):
        raise ContractError(label + " must be a single line")
    return value.strip()


def _optional_text(value, label):
    if not isinstance(value, str):
        raise ContractError(label + " must be a string")
    if any(boundary in value for boundary in LINE_BOUNDARIES):
        raise ContractError(label + " must be a single line")
    return value.strip()


def _validate_explicit_model(value, label):
    cleaned = _required_text(value, label)
    if cleaned.startswith("-"):
        raise ContractError(label + " must not start with '-'")
    low = cleaned.lower()
    if low.startswith("inherit:"):
        suffix = cleaned.split(":", 1)[1].strip()
        if (
            not suffix
            or suffix.startswith("-")
            or suffix.lower().startswith("inherit:")
            or suffix.lower() in DISALLOWED_MODEL_NAMES
        ):
            raise ContractError(
                label + " must identify an explicit model ID after 'inherit:'"
            )
        return "inherit:" + suffix
    if low in DISALLOWED_MODEL_NAMES:
        raise ContractError(
            label
            + " must specify an explicit model ID rather than a bare harness or placeholder"
        )
    return cleaned


def _normalize_exclusions(exclusions):
    if exclusions is None:
        return []
    if not isinstance(exclusions, list):
        raise ContractError("exclusions must be an array of non-empty strings")
    normalized = []
    for item in exclusions:
        value = _required_text(item, "exclusion")
        if value.startswith("-"):
            raise ContractError("exclusion must not start with '-'")
        normalized.append(value)
    return normalized


def _is_git_rev_range(spec, *, allow_file_extension=False):
    if not spec or any(ch.isspace() for ch in spec) or "\\" in spec:
        return False
    separator = "..." if "..." in spec else ".."
    if separator not in spec:
        return False
    parts = spec.split(separator)
    if len(parts) != 2:
        return False
    left, right = parts
    if not left or not right or ".." in left or ".." in right:
        return False
    if left.endswith(".") or right.startswith("."):
        return False
    for side in (left, right):
        if any(segment in ("", ".", "..") for segment in side.split("/")):
            return False
    if not allow_file_extension:
        tail = right.rsplit("/", 1)[-1]
        if "." in tail:
            ext = "." + tail.rsplit(".", 1)[1].lower()
            if ext in _NON_REF_FILE_EXTENSIONS:
                return False
    return True


def _normalize_git_exclusion_path(entry):
    text = entry.replace("\\", "/")
    magic = _EXCLUDE_MAGIC_RE.match(text)
    if magic and "exclude" in [part.strip() for part in magic.group(1).split(",")]:
        stripped = magic.group(2)
    elif text.startswith(":!"):
        stripped = text[2:]
    else:
        stripped = text
    while stripped.startswith("./") and len(stripped) > 2:
        stripped = stripped[2:]
    return stripped or text


def _extract_existing_git_exclusions(tail):
    existing = set()
    for raw in _PATHSPEC_TOKEN_RE.findall(tail):
        token = raw
        if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
            token = token[1:-1].replace('\\"', '"')
        elif len(token) >= 2 and token[0] == "'" and token[-1] == "'":
            token = token[1:-1]
        magic = _EXCLUDE_MAGIC_RE.match(token)
        if magic and "exclude" in [part.strip() for part in magic.group(1).split(",")]:
            existing.add(_normalize_git_exclusion_path(token))
        elif token.startswith(":!"):
            existing.add(_normalize_git_exclusion_path(token))
    return existing


def _format_git_exclude_pathspec(norm_path):
    escaped = norm_path.replace('"', '\\"')
    return f'":(exclude){escaped}"'


def _render_target_for_prompt(target, exclusions):
    if not exclusions:
        return target
    match = _EXPLICIT_GIT_SEPARATOR_RE.match(target)
    if match:
        head = match.group(1)
        tail = (match.group(2) or "").strip()
        if not _is_git_rev_range(head, allow_file_extension=True):
            return target
        seen = _extract_existing_git_exclusions(tail)
        missing = []
        for entry in exclusions:
            norm_path = _normalize_git_exclusion_path(entry)
            if norm_path not in seen:
                seen.add(norm_path)
                missing.append(_format_git_exclude_pathspec(norm_path))
        if not missing:
            return target
        parts = [head, "--"]
        if tail:
            parts.append(tail)
        parts.extend(missing)
        return " ".join(parts)
    if not _is_git_rev_range(target, allow_file_extension=False):
        return target
    seen = set()
    missing = []
    for entry in exclusions:
        norm_path = _normalize_git_exclusion_path(entry)
        if norm_path not in seen:
            seen.add(norm_path)
            missing.append(_format_git_exclude_pathspec(norm_path))
    if not missing:
        return target
    return " ".join([target, "--", *missing])


def _normalize_where(value):
    text = _optional_text(value, "finding where")
    if not text:
        return ""
    text = text.replace("`", "").strip()
    if not text:
        return ""
    text = text.replace("\\", "/")
    return _REDUNDANT_DOT_SLASH_RE.sub("", text)


def _first_present(items, field):
    return next((item[field] for item in items if item.get(field)), "")


def _reviewer_prompt(
    contract,
    target,
    spec,
    repo,
    exclusions,
    reviewer_schema,
    *,
    use_secondary_lens=False,
):
    review = contract["review"]
    rendered_target = _render_target_for_prompt(target, exclusions)
    lines = [
        review["preamble"],
        "",
        review["target_line"].format(target=rendered_target),
        review["target_instruction"],
    ]
    lines.append(
        review["spec_present"].format(spec=spec)
        if spec
        else review["spec_absent"]
    )
    lines.append(
        review["repo_present"].format(repo=repo)
        if repo
        else review["repo_absent"]
    )
    lines.append(
        review["exclusions_present"].format(
            exclusions=json.dumps(exclusions, ensure_ascii=False)
        )
        if exclusions
        else review["exclusions_absent"]
    )
    steps_heading = (
        review["secondary_lens_heading"]
        if use_secondary_lens
        else review["steps_heading"]
    )
    steps = (
        review["secondary_lens_steps"]
        if use_secondary_lens
        else review["required_steps"]
    )
    lines.extend(["", steps_heading])
    for index, step in enumerate(steps, start=1):
        lines.append(
            review["step_line_template"].format(
                index=index,
                label=step["label"],
                instruction=step["instruction"],
            )
        )
    lines.extend(
        [
            "",
            review["report"],
            "",
            review["reviewer_schema_heading"],
            json.dumps(reviewer_schema, sort_keys=True),
        ]
    )
    return "\n".join(lines)


def build_packet(
    harness,
    target,
    spec="",
    repo="",
    reviewers=None,
    exclusions=None,
    *,
    reviewer_model=None,
    distiller_model=None,
    reasoning_effort="",
):
    if harness not in ADAPTERS:
        raise ContractError("unsupported harness: " + str(harness))
    contract = load_contract()
    target = _required_text(target, "target")
    if target.startswith("-"):
        raise ContractError("target must not start with '-'")
    spec = _optional_text(spec, "spec")
    repo = _optional_text(repo, "repo")
    exclusions = _normalize_exclusions(exclusions)
    reviewer_model = _validate_explicit_model(reviewer_model, "reviewer_model")
    distiller_model = _validate_explicit_model(distiller_model, "distiller_model")
    reasoning_effort = _optional_text(reasoning_effort, "reasoning_effort")
    if reasoning_effort.startswith("-"):
        raise ContractError("reasoning_effort must not start with '-'")
    count = contract["defaults"]["reviewers"] if reviewers is None else reviewers
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        raise ContractError("reviewer count must be a positive integer")
    invocation = {
        "target": target,
        "spec": spec,
        "repo": repo,
        "exclusions": exclusions,
        "reviewers": count,
        "reviewer_model": reviewer_model,
        "distiller_model": distiller_model,
        "reasoning_effort": reasoning_effort,
    }
    digest = contract_sha256()
    run_id = _json_sha256(
        {"contract_sha256": digest, "input": invocation}
    )
    secondary_min = contract["review"]["secondary_lens_min_reviewers"]
    primary_count = (count + 1) // 2
    requests = []
    for index in range(count):
        request_id = _json_sha256(
            {"run_id": run_id, "review": index + 1}
        )
        schema = copy.deepcopy(contract["reviewer_schema"])
        schema["properties"]["request_id"]["const"] = request_id
        use_secondary = count >= secondary_min and index >= primary_count
        prompt = _reviewer_prompt(
            contract,
            target,
            spec,
            repo,
            exclusions,
            schema,
            use_secondary_lens=use_secondary,
        )
        requests.append(
            {
                "label": "review:%d" % (index + 1),
                "request_id": request_id,
                "prompt": prompt,
                "schema": schema,
            }
        )
    canonical = {
        "contract_version": contract["contract_version"],
        "contract_sha256": digest,
        "run_id": run_id,
        "input": invocation,
        "review_requests": requests,
    }
    return {
        "transport": {"harness": harness, "adapter": ADAPTERS[harness]},
        "canonical": canonical,
    }


def _validate_review(review, index, contract, request_id):
    schema = copy.deepcopy(contract["reviewer_schema"])
    schema["properties"]["request_id"]["const"] = request_id
    _validate_schema_value(review, schema, "review %d" % (index + 1))
    findings = review["findings"]
    unchecked = [_required_text(item, "unchecked item") for item in review["unchecked"]]
    normalized = []
    for finding_index, finding in enumerate(findings):
        title = _optional_text(finding.get("title", ""), "finding title")
        issue = _required_text(finding.get("issue"), "finding issue")
        severity = finding.get("severity")
        where = _normalize_where(finding.get("where", ""))
        concrete_trigger = _optional_text(
            finding.get("concrete_trigger", ""), "finding concrete_trigger"
        )
        suggested_fix = _optional_text(
            finding.get("suggested_fix", ""), "finding suggested_fix"
        )
        agreement_key = _optional_text(
            finding.get("agreement_key", ""), "finding agreement_key"
        )
        normalized.append(
            {
                "title": title,
                "issue": issue,
                "severity": severity,
                "where": where,
                "concrete_trigger": concrete_trigger,
                "suggested_fix": suggested_fix,
                "agreement_key": agreement_key,
                "reviewer": index,
                "order": finding_index,
            }
        )
    return {
        "request_id": request_id,
        "verdict": review["verdict"],
        "findings": normalized,
        "unchecked": unchecked,
    }


def _packet_reviewer_count(packet, contract):
    if not isinstance(packet, dict) or not isinstance(packet.get("canonical"), dict):
        raise ContractError("packet must contain canonical review data")
    canonical = packet["canonical"]
    if (
        canonical.get("contract_version") != contract["contract_version"]
        or canonical.get("contract_sha256") != contract_sha256()
    ):
        raise ContractError("packet contract does not match the active contract")
    invocation = canonical.get("input")
    transport = packet.get("transport")
    if not isinstance(invocation, dict) or not isinstance(transport, dict):
        raise ContractError("packet canonical review data is invalid")
    if set(invocation) != {
        "target",
        "spec",
        "repo",
        "exclusions",
        "reviewers",
        "reviewer_model",
        "distiller_model",
        "reasoning_effort",
    }:
        raise ContractError("packet canonical review data is invalid")
    harness = transport.get("harness")
    try:
        expected = build_packet(
            harness,
            invocation["target"],
            spec=invocation["spec"],
            repo=invocation["repo"],
            exclusions=invocation["exclusions"],
            reviewers=invocation["reviewers"],
            reviewer_model=invocation["reviewer_model"],
            distiller_model=invocation["distiller_model"],
            reasoning_effort=invocation["reasoning_effort"],
        )
    except (ContractError, KeyError, TypeError):
        raise ContractError("packet canonical review data is invalid") from None
    if packet != expected:
        raise ContractError("packet is not the canonical rendered packet")
    return invocation["reviewers"]


def _require_reviewer_count(reviews, packet, contract):
    reviewers = _packet_reviewer_count(packet, contract)
    if not isinstance(reviews, list) or len(reviews) != reviewers:
        raise ContractError(
            "expected %d reviewer results, received %d"
            % (reviewers, len(reviews) if isinstance(reviews, list) else 0)
        )
    return reviewers


def _checked_reviews(reviews, packet, contract):
    _require_reviewer_count(reviews, packet, contract)
    requests = packet["canonical"]["review_requests"]
    return [
        _validate_review(review, index, contract, requests[index]["request_id"])
        for index, review in enumerate(reviews)
    ]


def _public_reviews(checked):
    return [
        {
            "request_id": review["request_id"],
            "verdict": review["verdict"],
            "findings": [
                {
                    key: finding[key]
                    for key in (
                        "title",
                        "issue",
                        "severity",
                        "where",
                        "concrete_trigger",
                        "suggested_fix",
                        "agreement_key",
                    )
                    if key in ("issue", "severity", "where", "agreement_key")
                    or finding[key]
                }
                for finding in review["findings"]
            ],
            "unchecked": review["unchecked"],
        }
        for review in checked
    ]


def build_distiller_request(reviews, packet):
    contract = load_contract()
    checked = _checked_reviews(reviews, packet, contract)
    public_reviews = _public_reviews(checked)
    reviews_sha256 = _json_sha256(public_reviews)
    schema = copy.deepcopy(contract["distiller_schema"])
    schema["properties"]["reviews_sha256"]["const"] = reviews_sha256
    review_cfg = contract["review"]
    invocation = packet["canonical"]["input"]
    rendered_target = _render_target_for_prompt(
        invocation["target"], invocation["exclusions"]
    )
    context_lines = [
        review_cfg["target_line"].format(target=rendered_target),
        review_cfg["spec_present"].format(spec=invocation["spec"])
        if invocation["spec"]
        else review_cfg["spec_absent"],
        review_cfg["repo_present"].format(repo=invocation["repo"])
        if invocation["repo"]
        else review_cfg["repo_absent"],
        review_cfg["exclusions_present"].format(
            exclusions=json.dumps(invocation["exclusions"], ensure_ascii=False)
        )
        if invocation["exclusions"]
        else review_cfg["exclusions_absent"],
    ]
    prompt = "\n".join(
        [
            contract["distillation"]["semantic_instruction"],
            "",
            *context_lines,
            "",
            contract["distillation"]["reviews_heading"],
            json.dumps(public_reviews, ensure_ascii=False, sort_keys=True),
            "",
            contract["distillation"]["distiller_schema_heading"],
            json.dumps(schema, sort_keys=True),
        ]
    )
    return {
        "prompt": prompt,
        "schema": schema,
        "reviews_sha256": reviews_sha256,
    }


def _cluster_groups(checked, cluster_result, reviews_sha256, contract):
    schema = copy.deepcopy(contract["distiller_schema"])
    schema["properties"]["reviews_sha256"]["const"] = reviews_sha256
    _validate_schema_value(cluster_result, schema, "distiller result")
    expected = {
        (review_index + 1, finding_index + 1)
        for review_index, review in enumerate(checked)
        for finding_index, unused in enumerate(review["findings"])
    }
    used = set()
    groups = []
    for cluster in cluster_result["clusters"]:
        if not cluster["finding_refs"]:
            raise ContractError("distiller cluster cannot be empty")
        group = []
        for reference in cluster["finding_refs"]:
            review_number = reference.get("review")
            finding_number = reference.get("finding")
            identity = (review_number, finding_number)
            if identity not in expected:
                raise ContractError("distiller finding reference is out of range")
            if identity in used:
                raise ContractError("distiller finding reference is duplicated")
            used.add(identity)
            group.append(checked[review_number - 1]["findings"][finding_number - 1])
        verification = cluster.get("verification")
        verification_reason = _optional_text(
            cluster.get("verification_reason", ""), "cluster verification_reason"
        )
        groups.append(
            {
                "findings": group,
                "verification": verification,
                "verification_reason": verification_reason,
            }
        )
    if used != expected:
        raise ContractError("distiller must assign every finding exactly once")
    return groups


def _clip_headline(text, max_chars):
    collapsed = " ".join(text.split())
    if len(collapsed) <= max_chars:
        return collapsed
    cutoff = max_chars - 3
    trimmed = collapsed[:cutoff]
    if " " in trimmed:
        head = trimmed.rsplit(" ", 1)[0]
        if len(head) >= cutoff // 2:
            trimmed = head
    return trimmed.rstrip(" ,;:") + "..."


def _dedupe_phrases(
    items,
    *,
    min_tokens=3,
    min_overlap=3,
    jaccard_min=0.35,
    containment_min=0.55,
    prefer_longer=False,
):
    clusters = []
    for item in items:
        normalized = " ".join(item.lower().split()).rstrip(".")
        tokens = _unchecked_tokens(item)
        matched = None
        for cluster in clusters:
            if normalized == cluster["norm"]:
                matched = cluster
                break
            if len(tokens) >= min_tokens and len(cluster["tokens"]) >= min_tokens:
                overlap = len(tokens & cluster["tokens"])
                if overlap >= min_overlap:
                    jaccard = overlap / len(tokens | cluster["tokens"])
                    containment = overlap / min(len(tokens), len(cluster["tokens"]))
                    if jaccard >= jaccard_min or containment >= containment_min:
                        matched = cluster
                        break
        if matched is None:
            clusters.append({"norm": normalized, "tokens": tokens, "rep": item})
        elif prefer_longer:
            if len(item) > len(matched["rep"]):
                matched["rep"] = item
        elif len(item) < len(matched["rep"]):
            matched["rep"] = item
    return [cluster["rep"] for cluster in clusters]


def _display_finding(
    group,
    total,
    severity_rank,
    title_max_chars,
    *,
    severity_override=None,
    verified_agreement_template=None,
):
    if severity_override is not None:
        target_rank = severity_rank[severity_override]
        candidates = sorted(
            [
                item
                for item in group
                if severity_rank[item["severity"]] >= target_rank
            ]
            or group,
            key=lambda item: (
                abs(severity_rank[item["severity"]] - target_rank),
                item["reviewer"],
                item["order"],
            ),
        )
        representative = candidates[0]
    else:
        candidates = sorted(
            group,
            key=lambda item: (
                severity_rank[item["severity"]],
                item["reviewer"],
                item["order"],
            ),
        )
        representative = candidates[0]
    ordered_sources = []
    for source in (representative, *candidates, *group):
        if all(source is not seen for seen in ordered_sources):
            ordered_sources.append(source)
    raw_title = _first_present(ordered_sources, "title")
    if not raw_title:
        first_sentence = re.split(r"(?<=[.!?])\s+", representative["issue"], maxsplit=1)[0]
        raw_title = first_sentence.rstrip(".")
    title = _clip_headline(raw_title, title_max_chars)
    where = _first_present(ordered_sources, "where")
    trigger = _first_present(ordered_sources, "concrete_trigger")
    raw_fixes = [
        item["suggested_fix"]
        for item in sorted(group, key=lambda it: (it["reviewer"], it["order"]))
        if item.get("suggested_fix")
    ]
    fixes = _dedupe_phrases(
        raw_fixes,
        min_tokens=3,
        min_overlap=3,
        jaccard_min=0.35,
        containment_min=0.60,
        prefer_longer=True,
    )
    agreement = "%d/%d" % (len({item["reviewer"] for item in group}), total)
    if verified_agreement_template:
        agreement = verified_agreement_template.format(agreement=agreement)
    result = {
        "title": title,
        "issue": representative["issue"],
        "severity": severity_override or representative["severity"],
        "where": where,
        "agreement": agreement,
    }
    if trigger:
        result["concrete_trigger"] = trigger
    if fixes:
        result["suggested_fixes"] = fixes
    return result


_UNCHECKED_STOPWORDS = frozenset(
    {
        "a",
        "against",
        "all",
        "also",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "by",
        "checked",
        "could",
        "did",
        "executed",
        "exercised",
        "for",
        "from",
        "full",
        "had",
        "has",
        "have",
        "in",
        "into",
        "is",
        "it",
        "its",
        "live",
        "no",
        "not",
        "of",
        "on",
        "only",
        "or",
        "performed",
        "rather",
        "such",
        "tested",
        "than",
        "that",
        "the",
        "this",
        "to",
        "unchecked",
        "untested",
        "unverified",
        "verified",
        "via",
        "was",
        "were",
        "with",
        "without",
    }
)


def _unchecked_tokens(text):
    tokens = set()
    for raw in re.findall(r"[^\W_]+", text.lower()):
        if len(raw) <= 1 or raw in _UNCHECKED_STOPWORDS:
            continue
        if len(raw) > 4 and raw.endswith("s") and not raw.endswith("ss"):
            raw = raw[:-1]
        tokens.add(raw)
    return tokens


def _dedupe_unchecked(items):
    return _dedupe_phrases(
        items, min_tokens=2, min_overlap=2, jaccard_min=0.30, containment_min=0.50
    )


def _omitted_finding_titles(groups, reviewer_count, severity_rank, title_max_chars):
    return [
        _display_finding(
            item["group"],
            reviewer_count,
            severity_rank,
            title_max_chars,
            severity_override=item["severity_override"],
        )["title"]
        for item in groups
    ]


def _omitted_index_line(distillation, items):
    if not items:
        return None
    return distillation["omitted_index_template"].format(
        items=distillation["omitted_index_separator"].join(items)
    )


def _render_findings(
    distillation, title, findings, omitted_line=None, omitted_index_line=None
):
    lines = [distillation["heading_template"].format(heading=title)]
    if not findings:
        lines.append(distillation["empty_findings_line"])
        return lines
    rendered = []
    for index, finding in enumerate(findings, start=1):
        card = [
            distillation["finding_line_template"].format(
                index=index,
                severity_upper=finding["severity"].upper(),
                title=finding["title"],
                agreement=finding["agreement"],
            )
        ]
        if finding["where"]:
            card.append(
                distillation["where_line_template"].format(where=finding["where"])
            )
        card.append(distillation["why_line_template"].format(issue=finding["issue"]))
        if finding.get("concrete_trigger"):
            card.append(
                distillation["trigger_line_template"].format(
                    trigger=finding["concrete_trigger"]
                )
            )
        fixes = finding.get("suggested_fixes") or []
        if len(fixes) == 1:
            card.append(distillation["fix_line_template"].format(fix=fixes[0]))
        elif len(fixes) > 1:
            card.append(distillation["fix_diverged_heading"])
            for opt_index, fix in enumerate(fixes[:3], start=1):
                card.append(
                    distillation["fix_diverged_item_template"].format(
                        index=opt_index, fix=fix
                    )
                )
        rendered.append("\n".join(card))
    lines.append(distillation["finding_separator"].join(rendered))
    if omitted_line:
        lines.append("")
        lines.append(omitted_line)
        if omitted_index_line:
            lines.append(omitted_index_line)
    return lines


def _render_summary(
    distillation,
    checked,
    stable_groups,
    contested_groups,
    verdict_enum,
    models_info,
):
    severity_order = distillation["severity_order"]
    verdict_counts = {}
    for review in checked:
        verdict = review["verdict"]
        verdict_counts[verdict] = verdict_counts.get(verdict, 0) + 1
    verdict_parts = [
        f"{verdict_counts[name]} {name}"
        for name in verdict_enum
        if verdict_counts.get(name)
    ]
    sev_counts = {}
    for item in stable_groups:
        sev = severity_order[item["ranking"]["severity"]]
        sev_counts[sev] = sev_counts.get(sev, 0) + 1
    sev_parts = [
        f"{sev_counts[name]} {name}"
        for name in severity_order
        if sev_counts.get(name)
    ]
    lines = [
        distillation["heading_template"].format(
            heading=distillation["summary_heading"]
        ),
        distillation["summary_line_template"].format(
            verdicts=", ".join(verdict_parts),
            stable_total=len(stable_groups),
            stable_breakdown=", ".join(sev_parts) or distillation["summary_none_label"],
            contested_total=len(contested_groups),
        ),
    ]
    effort = models_info.get("reasoning_effort", "")
    if effort:
        lines.append(
            distillation["models_effort_line_template"].format(
                reviewer_model=models_info["reviewer"],
                distiller_model=models_info["distiller"],
                reasoning_effort=effort,
            )
        )
    else:
        lines.append(
            distillation["models_line_template"].format(
                reviewer_model=models_info["reviewer"],
                distiller_model=models_info["distiller"],
            )
        )
    return lines


def distill_reviews(reviews, clusters, unchecked=None, packet=None):
    contract = load_contract()
    checked = _checked_reviews(reviews, packet, contract)
    reviews_sha256 = _json_sha256(_public_reviews(checked))
    groups = _cluster_groups(checked, clusters, reviews_sha256, contract)
    distillation = contract["distillation"]
    severity_order = distillation["severity_order"]
    severity_rank = {
        severity: index for index, severity in enumerate(severity_order)
    }
    blocking_sevs = set(distillation["clean_blocking_severities"])
    confirmed_label = distillation["verification_confirmed_label"]
    downgrade_label = distillation["verification_downgrade_label"]
    refuted_label = distillation["verification_refuted_label"]
    downgraded_sev = distillation["downgraded_severity"]
    downgraded_rank = severity_rank[downgraded_sev]
    threshold = distillation["agreement_threshold"]
    title_max_chars = distillation["title_max_chars"]

    ranked = []
    filtered = []
    for cluster in groups:
        group = cluster["findings"]
        verification = cluster["verification"]
        verification_reason = cluster["verification_reason"]
        reviewer_sevs = {}
        for item in group:
            rank = severity_rank[item["severity"]]
            reviewer = item["reviewer"]
            if reviewer not in reviewer_sevs or rank < reviewer_sevs[reviewer]:
                reviewer_sevs[reviewer] = rank
        reviewers = len(reviewer_sevs)
        sorted_ranks = sorted(reviewer_sevs.values())
        max_severity = sorted_ranks[0]
        first_seen = min((item["reviewer"], item["order"]) for item in group)
        has_blocking = severity_order[max_severity] in blocking_sevs
        blocking_reviewers = sum(
            1 for rank in sorted_ranks if severity_order[rank] in blocking_sevs
        )
        if verification == refuted_label:
            disp = _display_finding(group, len(checked), severity_rank, title_max_chars)
            filtered.append(
                {
                    "title": disp["title"],
                    "disposition": refuted_label,
                    "agreement": disp["agreement"],
                    "reason": verification_reason or distillation["filtered_default_reason"],
                }
            )
            continue
        severity = max_severity
        severity_override = None
        verified_promoted = False
        if verification == downgrade_label:
            severity = downgraded_rank
            severity_override = downgraded_sev
            disp = _display_finding(
                group,
                len(checked),
                severity_rank,
                title_max_chars,
                severity_override=severity_override,
            )
            filtered.append(
                {
                    "title": disp["title"],
                    "disposition": downgrade_label,
                    "agreement": disp["agreement"],
                    "reason": verification_reason or distillation["filtered_default_reason"],
                }
            )
            bucket = "contested"
        elif verification == confirmed_label and has_blocking:
            bucket = "stable"
            if blocking_reviewers >= threshold:
                severity = sorted_ranks[threshold - 1]
                if severity != max_severity:
                    severity_override = severity_order[severity]
            else:
                verified_promoted = True
        elif reviewers >= threshold:
            severity = sorted_ranks[threshold - 1]
            if severity != max_severity:
                severity_override = severity_order[severity]
            bucket = "stable"
        else:
            bucket = "contested"
        ranked.append(
            {
                "agreement": reviewers,
                "group": group,
                "bucket": bucket,
                "severity_override": severity_override,
                "verified_promoted": verified_promoted,
                "ranking": {
                    "severity": severity,
                    "agreement_desc": -reviewers,
                    "first_seen": first_seen,
                },
            }
        )
    ranked.sort(
        key=lambda item: tuple(
            item["ranking"][name]
            for name in distillation["ranking_tiebreakers"]
        )
    )
    stable_groups = [item for item in ranked if item["bucket"] == "stable"]
    contested_groups = [item for item in ranked if item["bucket"] == "contested"]
    stable_cap = distillation["stable_cap"]
    contested_cap = distillation["contested_cap"]
    unchecked_cap = distillation["unchecked_cap"]
    uncapped = set(distillation["stable_uncapped_severities"])
    stable_selected = []
    stable_omitted_groups = []
    for idx, item in enumerate(stable_groups):
        if severity_order[item["ranking"]["severity"]] in uncapped or idx < stable_cap:
            stable_selected.append(item)
        else:
            stable_omitted_groups.append(item)
    stable = [
        _display_finding(
            item["group"],
            len(checked),
            severity_rank,
            title_max_chars,
            severity_override=item["severity_override"],
            verified_agreement_template=(
                distillation["verified_agreement_template"]
                if item["verified_promoted"]
                else None
            ),
        )
        for item in stable_selected
    ]
    contested_selected_groups = contested_groups[:contested_cap]
    contested_omitted_groups = contested_groups[contested_cap:]
    contested = [
        _display_finding(
            item["group"],
            len(checked),
            severity_rank,
            title_max_chars,
            severity_override=item["severity_override"],
        )
        for item in contested_selected_groups
    ]
    if unchecked is None:
        unchecked = []
    if not isinstance(unchecked, list):
        raise ContractError("unchecked must be an array of strings")
    unchecked = [_optional_text(item, "unchecked item") for item in unchecked]
    combined_unchecked = [item for review in checked for item in review["unchecked"]]
    combined_unchecked.extend(item.strip() for item in unchecked if item.strip())
    deduped_unchecked = _dedupe_unchecked(combined_unchecked)
    unchecked_omitted_items = deduped_unchecked[unchecked_cap:]
    unchecked_omitted = len(unchecked_omitted_items)
    unchecked = deduped_unchecked[:unchecked_cap]
    important = any(
        item["severity"] in distillation["clean_blocking_severities"]
        for item in stable
    )
    stable_omitted = len(stable_omitted_groups)
    contested_omitted = len(contested_omitted_groups)
    sections = []
    if not important:
        sections.append(distillation["clean_line"])
    stable_omitted_text = (
        distillation["stable_omitted_line"].format(count=stable_omitted)
        if stable_omitted
        else None
    )
    stable_omitted_index_text = _omitted_index_line(
        distillation,
        _omitted_finding_titles(
            stable_omitted_groups, len(checked), severity_rank, title_max_chars
        ),
    )
    contested_omitted_text = (
        distillation["contested_omitted_line"].format(count=contested_omitted)
        if contested_omitted
        else None
    )
    contested_omitted_index_text = _omitted_index_line(
        distillation,
        _omitted_finding_titles(
            contested_omitted_groups, len(checked), severity_rank, title_max_chars
        ),
    )
    unchecked_omitted_text = (
        distillation["unchecked_omitted_line"].format(count=unchecked_omitted)
        if unchecked_omitted
        else None
    )
    unchecked_omitted_index_text = _omitted_index_line(
        distillation,
        [_clip_headline(text, title_max_chars) for text in unchecked_omitted_items],
    )
    verdict_enum = contract["reviewer_schema"]["properties"]["verdict"]["enum"]
    verdict_items = [
        distillation["verdict_line_template"].format(
            index=index,
            verdict=review["verdict"],
        )
        for index, review in enumerate(checked, start=1)
    ]
    unchecked_lines = [
        distillation["heading_template"].format(
            heading=distillation["unchecked_heading"]
        ),
        *(
            [
                distillation["unchecked_item_template"].format(item=item)
                for item in unchecked
            ]
            or [distillation["empty_unchecked_line"]]
        ),
    ]
    if unchecked_omitted_text:
        unchecked_lines.extend(["", unchecked_omitted_text])
        if unchecked_omitted_index_text:
            unchecked_lines.append(unchecked_omitted_index_text)
    stable_heading = (
        distillation["stable_heading"]
        if (important or not stable)
        else distillation["stable_non_blocking_heading"]
    )
    invocation = packet["canonical"]["input"]
    models_info = {
        "reviewer": invocation["reviewer_model"],
        "distiller": invocation["distiller_model"],
    }
    if invocation["reasoning_effort"]:
        models_info["reasoning_effort"] = invocation["reasoning_effort"]
    section_lines = {
        "summary": _render_summary(
            distillation,
            checked,
            stable_groups,
            contested_groups,
            verdict_enum,
            models_info,
        ),
        "stable": _render_findings(
            distillation,
            stable_heading,
            stable,
            omitted_line=stable_omitted_text,
            omitted_index_line=stable_omitted_index_text,
        ),
        "contested": _render_findings(
            distillation,
            distillation["contested_heading"],
            contested,
            omitted_line=contested_omitted_text,
            omitted_index_line=contested_omitted_index_text,
        ),
        "unchecked": unchecked_lines,
        "verdicts": [
            distillation["heading_template"].format(
                heading=distillation["reviewer_verdicts_heading"]
            ),
            distillation["verdict_separator"].join(verdict_items),
        ],
    }
    filtered_lines = (
        [
            distillation["heading_template"].format(
                heading=distillation["filtered_heading"]
            ),
            *[
                distillation["filtered_item_template"].format(
                    index=idx,
                    disposition=item["disposition"],
                    title=item["title"],
                    agreement=item["agreement"],
                    reason=item["reason"],
                )
                for idx, item in enumerate(filtered, start=1)
            ],
        ]
        if filtered
        else []
    )
    for index, section in enumerate(distillation["section_order"]):
        if index or sections:
            sections.append("")
        sections.extend(section_lines[section])
        if section == "contested" and filtered_lines:
            sections.append("")
            sections.extend(filtered_lines)
    result = {
        "stable": stable,
        "stable_omitted": stable_omitted,
        "contested": contested,
        "contested_omitted": contested_omitted,
        "unchecked": unchecked,
        "reviewer_verdicts": [review["verdict"] for review in checked],
        "raw_finding_counts": [len(review["findings"]) for review in checked],
        "models": models_info,
        "distilled": "\n".join(sections),
    }
    if filtered:
        result["filtered"] = filtered
    return result


def run_fixture(harness, invocation, reviews, clusters, unchecked):
    packet = build_packet(harness, **invocation)
    reviews = copy.deepcopy(reviews)
    for review, request in zip(reviews, packet["canonical"]["review_requests"]):
        review["request_id"] = request["request_id"]
    distiller_request = build_distiller_request(reviews, packet)
    clusters = copy.deepcopy(clusters)
    clusters["reviews_sha256"] = distiller_request["reviews_sha256"]
    return distill_reviews(reviews, clusters, unchecked, packet)


def _write_json(value):
    json.dump(value, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    packet = subparsers.add_parser("packet")
    packet.add_argument("--harness", choices=sorted(ADAPTERS), required=True)
    packet.add_argument("--target", required=True)
    packet.add_argument("--spec", default="")
    packet.add_argument("--repo", default="")
    packet.add_argument("--exclude", dest="exclusions", action="append", default=[])
    packet.add_argument("-k", "--reviewers", type=int)
    packet.add_argument("--reviewer-model", required=True)
    packet.add_argument("--distiller-model", required=True)
    packet.add_argument("--reasoning-effort", default="")
    distiller_packet = subparsers.add_parser("distiller-packet")
    distiller_packet.add_argument("--reviews-file", type=Path, required=True)
    distiller_packet.add_argument("--packet-file", type=Path, required=True)
    distill = subparsers.add_parser("distill")
    distill.add_argument("--reviews-file", type=Path, required=True)
    distill.add_argument("--clusters-file", type=Path, required=True)
    distill.add_argument("--packet-file", type=Path, required=True)
    distill.add_argument("--unchecked", action="append", default=[])
    fixture = subparsers.add_parser("fixture")
    fixture.add_argument("--harness", choices=sorted(ADAPTERS), required=True)
    fixture.add_argument("--fixture", type=Path, required=True)
    subparsers.add_parser("self-check")
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        if args.command == "packet":
            result = build_packet(
                args.harness,
                args.target,
                spec=args.spec,
                repo=args.repo,
                reviewers=args.reviewers,
                exclusions=args.exclusions,
                reviewer_model=args.reviewer_model,
                distiller_model=args.distiller_model,
                reasoning_effort=args.reasoning_effort,
            )
        elif args.command == "distiller-packet":
            reviews = json.loads(args.reviews_file.read_text(encoding="utf-8"))
            packet = json.loads(args.packet_file.read_text(encoding="utf-8"))
            result = build_distiller_request(reviews, packet)
        elif args.command == "distill":
            reviews = json.loads(args.reviews_file.read_text(encoding="utf-8"))
            clusters = json.loads(args.clusters_file.read_text(encoding="utf-8"))
            packet = json.loads(args.packet_file.read_text(encoding="utf-8"))
            result = distill_reviews(reviews, clusters, args.unchecked, packet)
        elif args.command == "fixture":
            value = json.loads(args.fixture.read_text(encoding="utf-8"))
            result = run_fixture(
                args.harness,
                value["invocation"],
                value["reviews"],
                value["clusters"],
                value["unchecked"],
            )
        else:
            contract = load_contract()
            for harness in ADAPTERS:
                build_packet(
                    harness,
                    "main...HEAD",
                    reviewer_model="claude-sonnet-4-6",
                    distiller_model="claude-sonnet-4-6",
                )
            sample_packet = build_packet(
                "codex",
                "main...HEAD",
                reviewers=1,
                reviewer_model="claude-sonnet-4-6",
                distiller_model="claude-sonnet-4-6",
            )
            sample_reviews = [
                {
                    "request_id": sample_packet["canonical"]["review_requests"][0][
                        "request_id"
                    ],
                    "verdict": "good",
                    "findings": [],
                    "unchecked": [],
                }
            ]
            sample_distiller = build_distiller_request(sample_reviews, sample_packet)
            distill_reviews(
                sample_reviews,
                {
                    "clusters": [],
                    "reviews_sha256": sample_distiller["reviews_sha256"],
                },
                packet=sample_packet,
            )
            result = {
                "contract_version": contract["contract_version"],
                "contract_sha256": contract_sha256(),
                "harnesses": sorted(ADAPTERS),
            }
    except (ContractError, OSError, UnicodeError, json.JSONDecodeError) as exc:
        print("error: " + str(exc), file=sys.stderr)
        return 2
    _write_json(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
