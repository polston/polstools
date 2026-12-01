"""Claude Code JSONL adapter."""

from __future__ import annotations

import json
from pathlib import Path

from .base import (AdapterBase, AdapterResult, iter_jsonl, parse_timestamp,
                   prompt_evidence)
from ..schema import SCHEMA_VERSION, SpanKind, TraceRecord
from ..claude_usage import ClaudeMessageUsage
from ..taxonomies import classify_failure_evidence
from ..text_rules import content_text, prose_of, text_of, evidence_excerpt


def _direct_human(record, message, direct_prompt_sources) -> bool:
    origin = record.get("origin")
    origin_kind = origin.get("kind") if isinstance(origin, dict) else None
    return bool(
        record.get("type") == "user"
        and message.get("role") == "user"
        and record.get("isMeta") is not True
        and record.get("promptSource") != "system"
        and record.get("sourceToolAssistantUUID") is None
        and record.get("toolUseResult") is None
        and (record.get("promptSource") in direct_prompt_sources
             or origin_kind == "human")
    )


def _skill_outcome(record):
    value = str(record.get("attributionSkillOutcome") or "")
    return value if value in {"success", "failure", "cancelled"} else ""


def _integer_or_zero(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class ClaudeAdapter(AdapterBase):
    source = "claude"
    adapter_version = 11

    def __init__(self, id_salt: bytes, direct_prompt_sources=None, capabilities=None,
                 excluded_session_ids=None):
        super().__init__(id_salt)
        self.excluded_session_ids = {
            str(value).lower() for value in (excluded_session_ids or ())
        }
        if direct_prompt_sources is None or capabilities is None:
            from .registry import default_options_for
            defaults = default_options_for(self.source)
            direct_prompt_sources = (
                defaults["direct_prompt_sources"] if direct_prompt_sources is None
                else direct_prompt_sources
            )
            capabilities = defaults["capabilities"] if capabilities is None else capabilities
        self.direct_prompt_sources = frozenset(direct_prompt_sources)
        self.capabilities = self.parse_capabilities(capabilities)

    def _session_info(self, path: Path, root: Path):
        relative = path.resolve().relative_to(root.resolve())
        is_subagent = "subagents" in {part.lower() for part in relative.parts}
        # A main transcript is <project>/<session>.jsonl; its subagents live
        # under <project>/<session>/subagents/.
        session = relative.parts[1] if len(relative.parts) > 2 else path.stem
        return relative, is_subagent, session

    def read(self, path: Path, root: Path) -> AdapterResult:
        trace_id = self.trace_id(path, root)
        relative, is_subagent, session = self._session_info(path, root)
        if session.lower() in self.excluded_session_ids:
            return AdapterResult(
                source=self.source, included=False,
                exclusion_reason="active_or_explicitly_excluded",
                is_subagent=is_subagent, records=())
        mode = "subagent" if is_subagent else "main"
        records = []
        human_prompts = tool_calls = tool_results = 0
        skills = []
        source_version = ""
        conversation = 0
        usage_snapshots = ClaudeMessageUsage()
        first_at = last_at = None
        answered = False
        tool_names = {}
        tool_inputs = {}
        tool_sequence = result_sequence = -1
        active_skill = ""
        active_invocation = ""
        active_skill_id = ""
        active_outcome = ""

        for sequence, (_, record) in enumerate(iter_jsonl(path)):
            stamp = parse_timestamp(record.get("timestamp"))
            first_at = first_at or stamp
            last_at = stamp or last_at
            source_version = source_version or str(record.get("version") or "")
            message = record.get("message")
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            record_type = record.get("type")
            attributed_skill = str(record.get("attributionSkill") or "")
            if record_type == "assistant" and active_skill != attributed_skill:
                if active_skill:
                    records.append(self._span(
                        trace_id, sequence, "retro.skill.end", record,
                        source_version, mode, "skill", status="observed",
                        attributes={
                            "skill_id": active_skill_id,
                            "invocation_id": active_invocation,
                            "end_basis": "attribution_boundary",
                            "outcome": active_outcome or "not_observable",
                        }))
                    active_skill = active_invocation = active_skill_id = ""
                    active_outcome = ""
                if attributed_skill:
                    active_skill = attributed_skill
                    active_outcome = _skill_outcome(record)
                    active_skill_id = self.ids.make("skill", attributed_skill)
                    active_invocation = self.ids.make(
                        trace_id, "skill-invocation", sequence, attributed_skill)
                    attributes = {
                        "skill_id": active_skill_id,
                        "invocation_id": active_invocation,
                        "start_basis": "explicit_attribution",
                    }
                    chain_id = str(record.get("attributionSkillChainId") or "")
                    if chain_id:
                        attributes["chain_id"] = self.ids.make("skill-chain", chain_id)
                        attributes["chain_position"] = _integer_or_zero(
                            record.get("attributionSkillChainPosition"))
                    records.append(self._span(
                        trace_id, sequence, "retro.skill.start", record,
                        source_version, mode, "skill", status="observed",
                        attributes=attributes))
                    if chain_id:
                        records.append(self._span(
                            trace_id, sequence, "retro.skill.chain_step", record,
                            source_version, mode, "skill", status="observed",
                            attributes=attributes))
            elif record_type == "assistant" and active_skill:
                active_outcome = _skill_outcome(record) or active_outcome
            if record_type in {"user", "assistant"}:
                conversation += 1
            skill = record.get("attributionSkill")
            if skill and str(skill) not in skills:
                skills.append(str(skill))
            if _direct_human(record, message, self.direct_prompt_sources):
                human_prompts += 1
                answered = False
                records.append(self._span(trace_id, sequence, SpanKind.PROMPT,
                                          record, source_version, mode, "human"))
            if record_type == "assistant":
                usage_snapshots.add(message)
                content = message.get("content")
                answered = answered or bool(prose_of(message).strip())
                records.append(self._span(trace_id, sequence, SpanKind.LLM,
                                          record, source_version, mode, "agent"))
                if isinstance(content, list):
                    for index, block in enumerate(content):
                        if not isinstance(block, dict) or block.get("type") != "tool_use":
                            continue
                        tool_calls += 1
                        tool = str(block.get("name") or "")
                        if block.get("id"):
                            tool_names[str(block["id"])] = tool
                            tool_inputs[str(block["id"])] = json.dumps(
                                block.get("input"), sort_keys=True, default=str)
                        signature = (self.ids.make(
                            tool, json.dumps(block["input"], sort_keys=True, default=str))
                            if tool.strip() and block.get("input") is not None else "")
                        tool_sequence = self.indexed_sequence(tool_sequence, sequence, index)
                        records.append(self._span(
                            trace_id, tool_sequence, SpanKind.TOOL,
                            record, source_version, mode, "agent", tool, signature,
                            span_id=self.indexed_span_id(trace_id, sequence, index, SpanKind.TOOL)))
            if record_type == "user":
                content = message.get("content")
                if isinstance(content, list):
                    for index, block in enumerate(content):
                        if not isinstance(block, dict) or block.get("type") != "tool_result":
                            continue
                        tool_results += 1
                        tool_id = str(block.get("tool_use_id") or "")
                        tool = tool_names.get(tool_id, "")
                        attributes = {"event": "result"}
                        if block.get("is_error"):
                            diagnosis = classify_failure_evidence(
                                tool_inputs.get(tool_id, ""),
                                json.dumps(block.get("content"), sort_keys=True,
                                           default=str))
                            attributes.update({
                                "error_kind": diagnosis.kind,
                                "error_reason": diagnosis.reason_code,
                                "failure_taxonomy_version": 4,
                            })
                        result_sequence = self.indexed_sequence(result_sequence, sequence, index)
                        records.append(self._span(
                            trace_id, result_sequence, "retro.tool_result",
                            record, source_version, mode, "tool", tool,
                            status="error" if block.get("is_error") else "ok",
                            attributes=attributes,
                            span_id=self.indexed_span_id(trace_id, sequence, index, "retro.tool_result"),
                        ))

        included = bool(conversation and (human_prompts or is_subagent))
        reason = "" if included else "no direct-human prompt"
        if included:
            usages = usage_snapshots.usages
            totals, complete = {}, {}
            for field in ('input_tokens', 'cache_read_input_tokens', 'output_tokens'):
                valid = [u[field] for u in usages if isinstance(u, dict)
                         and type(u.get(field)) is int and u[field] >= 0]
                totals[field] = sum(valid)
                complete[field] = bool(usages) and len(valid) == len(usages)
            root_id = self.ids.make(trace_id, "root")
            records.insert(0, TraceRecord(
                schema_version=SCHEMA_VERSION,
                trace_id=trace_id,
                span_id=root_id,
                parent_span_id=None,
                source=self.source,
                adapter_version=self.adapter_version,
                source_version=source_version,
                span_kind=SpanKind.TRACE,
                started_at=first_at,
                ended_at=last_at,
                sequence=0,
                status="complete" if answered else "open",
                main_or_subagent=mode,
                input_tokens=totals['input_tokens'],
                cached_input_tokens=totals['cache_read_input_tokens'],
                output_tokens=totals['output_tokens'],
                duration_ms=(int((last_at - first_at).total_seconds() * 1000)
                             if first_at and last_at else 0),
                attributes={"skill_count": len(skills),
                    "usage_method": "claude.final_message_usage",
                    "usage_scope": "captured_transcript_message_ids",
                    "usage_complete": complete,
                    "usage_anonymous_messages": usage_snapshots.anonymous_count},
            ))
        return AdapterResult(
            source=self.source,
            included=included,
            exclusion_reason=reason,
            is_subagent=is_subagent,
            records=tuple(records) if included else (),
            human_prompt_count=human_prompts,
            tool_call_count=tool_calls,
            tool_result_count=tool_results,
            skills=tuple(skills),
        )

    def private_prompt_evidence(self, path: Path, root: Path, redactor):
        """Redacted direct-human prompts keyed by their PROMPT span id.

        Uses the same record walk and direct-human predicate as read(), so
        every key matches a normalized span. External annotation use only.
        """
        _, _, session = self._session_info(path, root)
        if session.lower() in self.excluded_session_ids:
            return {}
        trace_id = self.trace_id(path, root)
        evidence = {}
        context = []
        for sequence, (_, record) in enumerate(iter_jsonl(path)):
            message = record.get("message")
            if not isinstance(message, dict):
                continue
            if record.get("type") == "assistant":
                text = text_of(message)
                if text:
                    context.append(text)
            elif (_direct_human(record, message, self.direct_prompt_sources)
                  and text_of(message).strip()):
                span_id = self.ids.make(trace_id, sequence, SpanKind.PROMPT.value)
                evidence[span_id] = prompt_evidence(
                    redactor, text_of(message), context)
                context = []
        return evidence

    def private_tool_evidence(self, path: Path, root: Path, redactor):
        """Return redacted tool evidence for external annotation only."""
        _, _, session = self._session_info(path, root)
        if session.lower() in self.excluded_session_ids:
            return {}
        trace_id = self.trace_id(path, root)
        tool_details = {}
        evidence = {}
        last_assistant_context = ""
        for sequence, (_, record) in enumerate(iter_jsonl(path)):
            message = record.get("message")
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if not isinstance(content, list):
                continue
            message_context = "\n".join(
                piece.strip() for piece in content_text(content, ("text",))
                if piece.strip())
            shown_context = (evidence_excerpt(redactor(message_context), 1200, tail_only=True)
                             if message_context else last_assistant_context)
            for index, block in enumerate(content):
                if not isinstance(block, dict):
                    continue
                if (record.get("type") == "assistant"
                        and block.get("type") == "tool_use"):
                    tool_id = str(block.get("id") or "")
                    details = {"tool_kind": str(block.get("name") or "")}
                    if block.get("input") is not None:
                        details["tool_input"] = evidence_excerpt(redactor(json.dumps(
                            block["input"], sort_keys=True, default=str)), 800)
                    if shown_context:
                        details["intent_context"] = shown_context
                    if tool_id:
                        tool_details[tool_id] = details
                    span_id = self.indexed_span_id(
                        trace_id, sequence, index, SpanKind.TOOL)
                    evidence[span_id] = details
                elif (record.get("type") == "user"
                      and block.get("type") == "tool_result"):
                    tool_id = str(block.get("tool_use_id") or "")
                    call_details = tool_details.get(tool_id)
                    shown_result = evidence_excerpt(redactor(json.dumps(
                        block.get("content"), sort_keys=True,
                        default=str)), 1200)
                    if call_details is not None:
                        call_details["tool_result"] = shown_result
                    details = dict(call_details or {})
                    details["tool_result"] = shown_result
                    span_id = self.indexed_span_id(
                        trace_id, sequence, index, "retro.tool_result")
                    evidence[span_id] = details
            if record.get("type") == "assistant" and message_context:
                last_assistant_context = evidence_excerpt(redactor(message_context), 1200, tail_only=True)
        return evidence

    def _span(self, trace_id, sequence, kind, record, source_version, mode,
              actor, tool="", signature="", status="ok", attributes=None, span_id=None):
        kind_value = kind.value if isinstance(kind, SpanKind) else str(kind)
        return TraceRecord(
            schema_version=SCHEMA_VERSION,
            trace_id=trace_id,
            span_id=span_id or self.ids.make(trace_id, sequence, kind_value),
            parent_span_id=self.ids.make(trace_id, "root"),
            source=self.source,
            adapter_version=self.adapter_version,
            source_version=source_version,
            span_kind=kind,
            started_at=parse_timestamp(record.get("timestamp")),
            sequence=sequence,
            status=status,
            actor_kind=actor,
            main_or_subagent=mode,
            tool_kind=tool,
            call_signature=signature,
            attributes=dict(attributes or {}),
        )
