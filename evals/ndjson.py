"""NDJSON event parsing, skill-trigger detection, and token usage extraction."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from inspect_ai.model import ChatMessageAssistant, ChatMessageTool
from inspect_ai.tool import ToolCall
from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

SKILL_TOOL_NAMES: frozenset[str] = frozenset({"skill", "use_skill", "load_skill", "invoke_skill"})
SKILL_PATH_RE = re.compile(r"(?:^|[/\s\"'=])skills/([a-z0-9][a-z0-9-]*)/SKILL\.md\b")


class ToolCallRecord(BaseModel):
    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    result: str = ""
    timestamp_s: float = 0.0


class TurnUsage(BaseModel):
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None


class TurnResult(BaseModel):
    text: str = ""
    session_id: str | None = None
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    triggered_skills: list[str] = Field(default_factory=list)
    exit_code: int = 0
    stderr: str = ""
    duration_s: float = 0.0
    timed_out: bool = False
    raw_event_count: int = 0
    usage: TurnUsage = Field(default_factory=TurnUsage)


def _extract_session_id(event: dict[str, Any]) -> str | None:
    for key in ("session_id", "sessionId", "thread_id", "conversation_id", "conversationId"):
        val = event.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _coerce_arguments(raw_args: object) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
        except json.JSONDecodeError:
            return {"raw": raw_args}
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    return {}


def _attach_tool_result(calls: list[ToolCallRecord], *, call_id: str, raw_content: object) -> None:
    text = raw_content if isinstance(raw_content, str) else json.dumps(raw_content)
    for call in reversed(calls):
        if call.id == call_id:
            call.result = text[:4000]
            return


def _extract_claude_blocks(
    event: dict[str, Any],
    *,
    calls: list[ToolCallRecord],
    text_parts: list[str],
    elapsed_s: float,
) -> None:
    message = event.get("message")
    if not isinstance(message, dict):
        return
    content = message.get("content")
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif btype == "tool_use":
            calls.append(
                ToolCallRecord(
                    id=str(block.get("id") or f"call-{len(calls) + 1}"),
                    name=str(block.get("name") or ""),
                    arguments=_coerce_arguments(block.get("input")),
                    timestamp_s=elapsed_s,
                )
            )
        elif btype == "tool_result":
            _attach_tool_result(calls, call_id=str(block.get("tool_use_id") or ""), raw_content=block.get("content"))


def _extract_codex_item(
    item: dict[str, Any],
    *,
    calls: list[ToolCallRecord],
    text_parts: list[str],
    elapsed_s: float,
) -> None:
    item_type = str(item.get("type") or "")
    if item_type == "agent_message" and isinstance(item.get("text"), str):
        text_parts.append(item["text"])
        return
    if item_type not in {"mcp_tool_call", "command_execution", "tool_call", "file_read"}:
        return
    call_id = str(item.get("id") or f"call-{len(calls) + 1}")
    name = str(item.get("tool") or item.get("name") or item_type)
    result_obj = item.get("result") or item.get("aggregated_output") or ""
    result_text = result_obj if isinstance(result_obj, str) else json.dumps(result_obj)
    for existing in reversed(calls):
        if existing.id == call_id:
            if result_text:
                existing.result = result_text[:4000]
            return
    calls.append(
        ToolCallRecord(
            id=call_id,
            name=name,
            arguments=_coerce_arguments(item.get("arguments") or item.get("command") or item.get("path")),
            result=result_text[:4000],
            timestamp_s=elapsed_s,
        )
    )


def _extract_agy_event(
    event: dict[str, Any],
    *,
    calls: list[ToolCallRecord],
    text_parts: list[str],
    elapsed_s: float,
) -> None:
    kind = str(event.get("event") or "")
    if kind == "result":
        res = event.get("result")
        if isinstance(res, dict) and isinstance(res.get("response"), str) and res["response"].strip():
            text_parts.append(res["response"])
        return
    if kind != "step_update":
        return
    step = event.get("step_update")
    if not isinstance(step, dict) or step.get("state") != "DONE" or step.get("step_type") != "tool":
        return
    raw_info = step.get("tool_info")
    tool_info: dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
    raw_params = tool_info.get("parameters")
    params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
    name = str(step.get("tool_name") or tool_info.get("name") or "")
    if not name:
        return
    raw_out = tool_info.get("output") or ""
    result_text = raw_out if isinstance(raw_out, str) else json.dumps(raw_out)
    calls.append(
        ToolCallRecord(
            id=f"agy-step-{step.get('step_index', len(calls) + 1)}",
            name=name,
            arguments=params,
            result=result_text[:4000],
            timestamp_s=elapsed_s,
        )
    )


def _extract_generic_event(
    event: dict[str, Any],
    *,
    calls: list[ToolCallRecord],
    text_parts: list[str],
    elapsed_s: float,
) -> None:
    etype = str(event.get("type") or "")
    if etype == "result" and isinstance(event.get("result"), str) and not text_parts:
        text_parts.append(event["result"])
        return
    if etype in {"tool_call", "tool_use"}:
        name = str(event.get("name") or event.get("tool") or "")
        if name:
            calls.append(
                ToolCallRecord(
                    id=str(event.get("id") or event.get("call_id") or f"call-{len(calls) + 1}"),
                    name=name,
                    arguments=_coerce_arguments(event.get("arguments") or event.get("input")),
                    timestamp_s=elapsed_s,
                )
            )
        return
    if etype in {"text", "assistant_message", "message"} and isinstance(event.get("text"), str):
        text_parts.append(event["text"])


def _iter_json_events(raw_lines: Sequence[tuple[float, str]]) -> list[tuple[float, dict[str, Any]]]:
    events: list[tuple[float, dict[str, Any]]] = []
    for elapsed_s, line in raw_lines:
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            events.append((elapsed_s, parsed))
    return events


def parse_ndjson_events(
    raw_lines: Sequence[tuple[float, str]],
) -> tuple[str, str | None, list[ToolCallRecord], int]:
    session_id: str | None = None
    calls: list[ToolCallRecord] = []
    text_parts: list[str] = []
    events = _iter_json_events(raw_lines)

    for elapsed_s, event in events:
        found_sid = _extract_session_id(event)
        if found_sid and session_id is None:
            session_id = found_sid
        if isinstance(event.get("message"), dict):
            _extract_claude_blocks(event, calls=calls, text_parts=text_parts, elapsed_s=elapsed_s)
        elif isinstance(event.get("item"), dict):
            _extract_codex_item(event["item"], calls=calls, text_parts=text_parts, elapsed_s=elapsed_s)
        elif isinstance(event.get("event"), str):
            _extract_agy_event(event, calls=calls, text_parts=text_parts, elapsed_s=elapsed_s)
        else:
            _extract_generic_event(event, calls=calls, text_parts=text_parts, elapsed_s=elapsed_s)

    return ("\n".join(part for part in text_parts if part).strip(), session_id, calls, len(events))


def _iter_nested_strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        out: list[str] = []
        for nested in value.values():
            out.extend(_iter_nested_strings(nested))
        return out
    if isinstance(value, list):
        out = []
        for nested in value:
            out.extend(_iter_nested_strings(nested))
        return out
    return []


def _normalize_skill_token(raw: str) -> str:
    cleaned = raw.strip().lstrip("/")
    if ":" in cleaned:
        cleaned = cleaned.rsplit(":", maxsplit=1)[-1]
    return cleaned


def _record_skill(name: str, *, known: set[str], found: list[str]) -> None:
    normalized = _normalize_skill_token(name)
    if normalized in known and normalized not in found:
        found.append(normalized)


def _record_skills_from_call(call: ToolCallRecord, *, known: set[str], found: list[str]) -> None:
    if call.name.lower() in SKILL_TOOL_NAMES:
        for key in ("skill", "name"):
            raw_val = call.arguments.get(key)
            if isinstance(raw_val, str):
                _record_skill(raw_val, known=known, found=found)
    for text in _iter_nested_strings(call.arguments):
        for match in SKILL_PATH_RE.finditer(text):
            _record_skill(match.group(1), known=known, found=found)


def _record_skills_from_events(
    raw_lines: Sequence[tuple[float, str]],
    *,
    known: set[str],
    found: list[str],
) -> None:
    for _, event in _iter_json_events(raw_lines):
        item = event.get("item")
        target = item if isinstance(item, dict) else event
        if str(target.get("type") or "") not in {"skill", "skill_invocation"}:
            continue
        raw_name = target.get("skill") or target.get("name")
        if isinstance(raw_name, str):
            _record_skill(raw_name, known=known, found=found)


def extract_triggered_skills(
    tool_calls: Sequence[ToolCallRecord],
    *,
    known_skills: Collection[str],
    raw_lines: Sequence[tuple[float, str]] = (),
) -> list[str]:
    known = set(known_skills)
    found: list[str] = []
    for call in tool_calls:
        _record_skills_from_call(call, known=known, found=found)
    _record_skills_from_events(raw_lines, known=known, found=found)
    return found


def _coerce_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value))
    return 0


def _coerce_cost(event: dict[str, Any]) -> float | None:
    for key in ("total_cost_usd", "cost_usd", "costUsd"):
        raw = event.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
    return None


def _accumulate_usage_block(usage: dict[str, Any], totals: dict[str, int]) -> None:
    raw_in = _coerce_int(usage.get("input_tokens") or usage.get("prompt_tokens"))
    if "cached_input_tokens" in usage:
        cached = _coerce_int(usage.get("cached_input_tokens"))
        total_in = max(raw_in, cached)
    else:
        cache_read = _coerce_int(usage.get("cache_read_input_tokens") or usage.get("cache_read_tokens"))
        cache_create = _coerce_int(usage.get("cache_creation_input_tokens"))
        cached = cache_read
        total_in = raw_in + cache_read + cache_create
    totals["input"] += total_in
    totals["cached"] += cached
    totals["output"] += _coerce_int(usage.get("output_tokens") or usage.get("completion_tokens"))


def _extract_usage_from_event(event: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    if event.get("event") == "result" and isinstance(event.get("result"), dict):
        nested = event["result"].get("usage")
        if isinstance(nested, dict):
            return ("result", nested)
    etype = str(event.get("type") or "").lower()
    usage = event.get("usage")
    if isinstance(usage, dict):
        return (etype, usage)
    return None


def extract_ndjson_usage(raw_lines: Sequence[tuple[float, str]]) -> TurnUsage:
    totals = {"input": 0, "cached": 0, "output": 0}
    result_totals: dict[str, int] | None = None
    total_cost: float | None = None

    for _, event in _iter_json_events(raw_lines):
        cost = _coerce_cost(event)
        if cost is not None:
            total_cost = cost if event.get("type") == "result" else (total_cost or 0.0) + cost

        extracted = _extract_usage_from_event(event)
        if extracted is None:
            continue
        etype, usage = extracted
        if etype == "result":
            snap = {"input": 0, "cached": 0, "output": 0}
            _accumulate_usage_block(usage, snap)
            result_totals = snap
        elif etype in {"turn.completed", "response.completed", "usage"}:
            _accumulate_usage_block(usage, totals)

    chosen = result_totals if result_totals is not None else totals
    return TurnUsage(
        input_tokens=chosen["input"],
        cached_input_tokens=chosen["cached"],
        output_tokens=chosen["output"],
        cost_usd=round(total_cost, 6) if total_cost is not None else None,
    )


def turn_to_inspect_messages(turn: TurnResult) -> list[ChatMessageAssistant | ChatMessageTool]:
    messages: list[ChatMessageAssistant | ChatMessageTool] = []
    if turn.tool_calls:
        inspect_calls = [ToolCall(id=call.id, function=call.name, arguments=call.arguments) for call in turn.tool_calls]
        messages.append(ChatMessageAssistant(content=turn.text, tool_calls=inspect_calls))
        messages.extend(
            ChatMessageTool(
                content=call.result or "(no output captured)",
                tool_call_id=call.id,
                function=call.name,
            )
            for call in turn.tool_calls
        )
    elif turn.text:
        messages.append(ChatMessageAssistant(content=turn.text))
    return messages
