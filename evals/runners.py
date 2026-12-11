"""Local CLI runners, skill discovery, macOS Seatbelt jail, and NDJSON skill-trigger parsing."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml
from inspect_ai.model import ChatMessageAssistant, ChatMessageTool
from inspect_ai.tool import ToolCall
from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

RunnerName = Literal["claude", "codex", "agy"]
SandboxMode = Literal["seatbelt", "none"]

EVALS_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVALS_DIR.parent
SKILLS_DIR = REPO_ROOT / "skills"
SCENARIOS_PATH = EVALS_DIR / "scenarios.json"

SKILL_TOOL_NAMES: frozenset[str] = frozenset({"skill", "use_skill", "load_skill", "invoke_skill"})
SKILL_PATH_RE = re.compile(r"(?:^|[/\s\"'=])skills/([a-z0-9][a-z0-9-]*)/SKILL\.md\b")
FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.DOTALL)


class SkillSpec(BaseModel):
    name: str
    description: str
    path: Path
    body: str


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


class RunnerConfig(BaseModel):
    runner: RunnerName = "claude"
    cli_model: str = ""
    cli_effort: str = ""
    sandbox: SandboxMode = "seatbelt"
    turn_timeout_s: int = 90
    max_turns: int = 4
    workspace_dir: Path
    vault_dir: Path
    xdg_config_dir: Path


def parse_skill_frontmatter(skill_path: Path) -> SkillSpec:
    text = skill_path.read_text(encoding="utf-8")
    match = FRONTMATTER_RE.match(text)
    if match is None:
        msg = f"Missing YAML frontmatter in {skill_path}"
        raise ValueError(msg)
    raw_meta = yaml.safe_load(match.group(1))
    if not isinstance(raw_meta, dict):
        msg = f"Frontmatter in {skill_path} must be a YAML mapping"
        raise TypeError(msg)
    name = str(raw_meta.get("name") or "").strip()
    description = str(raw_meta.get("description") or "").strip()
    body = match.group(2).strip()
    if not name or not description or not body:
        msg = f"Skill {skill_path} must define non-empty name, description, and body"
        raise ValueError(msg)
    if name != skill_path.parent.name:
        msg = f"Skill name {name!r} does not match directory {skill_path.parent.name!r}"
        raise ValueError(msg)
    return SkillSpec(name=name, description=description, path=skill_path, body=body)


def discover_skills(skills_dir: Path = SKILLS_DIR) -> dict[str, SkillSpec]:
    if not skills_dir.is_dir():
        msg = f"Skills directory not found: {skills_dir}"
        raise FileNotFoundError(msg)
    catalog: dict[str, SkillSpec] = {}
    for entry in sorted(skills_dir.iterdir()):
        skill_file = entry / "SKILL.md"
        if entry.is_dir() and skill_file.is_file():
            spec = parse_skill_frontmatter(skill_file)
            catalog[spec.name] = spec
    return catalog


def install_skills_in_workspace(workspace_dir: Path, skills: Mapping[str, SkillSpec]) -> list[Path]:
    installed: list[Path] = []
    roots = (
        workspace_dir / ".claude" / "skills",
        workspace_dir / ".agents" / "skills",
        workspace_dir / ".github" / "skills",
    )
    for spec in skills.values():
        src_dir = spec.path.parent
        for root in roots:
            dest_dir = root / spec.name
            shutil.copytree(src_dir, dest_dir, dirs_exist_ok=True)
            installed.append(dest_dir / "SKILL.md")
    return installed


def build_seatbelt_profile(allowed_write_dirs: Sequence[Path]) -> str:
    # macOS tools expect writes inside /tmp and /private/tmp even when jailed.
    rules: list[str] = [
        '  (subpath "/tmp")',
        '  (subpath "/private/tmp")',
    ]
    seen: set[str] = {"/tmp", "/private/tmp"}  # noqa: S108 — Seatbelt profile explicitly permits macOS /tmp writes
    for path in allowed_write_dirs:
        resolved = str(path.resolve())
        if resolved in seen:
            continue
        seen.add(resolved)
        directive = "literal" if path.is_file() else "subpath"
        rules.append(f'  ({directive} "{resolved}")')

    subpath_lines = "\n".join(rules)
    return (
        "(version 1)\n"
        "(allow default)\n"
        "(deny file-write*)\n"
        "(allow file-write*\n"
        '  (literal "/dev/null")\n'
        '  (literal "/dev/tty")\n'
        '  (literal "/dev/dtracehelper")\n'
        f"{subpath_lines}\n"
        ")\n"
    )


def should_wrap_seatbelt(*, sandbox: SandboxMode) -> bool:
    return sandbox == "seatbelt" and platform.system() == "Darwin"


def _cli_state_write_dirs(runner: RunnerName) -> list[Path]:
    home = Path.home()
    mapping: dict[RunnerName, list[Path]] = {
        "claude": [home / ".claude", home / ".claude.json"],
        "codex": [home / ".codex"],
        "agy": [home / ".gemini"],
    }
    return [path for path in mapping[runner] if path.exists()]


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _build_claude_cmd(config: RunnerConfig, prompt: str) -> list[str]:
    mcp_file = _write_json(config.xdg_config_dir / "claude-mcp.json", {"mcpServers": {}})
    cmd = [
        "claude",
        "--print",
        "--verbose",
        "--output-format",
        "stream-json",
        "--setting-sources",
        "project",
        "--mcp-config",
        str(mcp_file),
        "--strict-mcp-config",
        "--dangerously-skip-permissions",
        "--max-turns",
        str(config.max_turns),
    ]
    if config.cli_model:
        cmd.extend(["--model", config.cli_model])
    if config.cli_effort:
        cmd.extend(["--effort", config.cli_effort])
    cmd.append(prompt)
    return cmd


def _build_codex_cmd(config: RunnerConfig, prompt: str) -> list[str]:
    cmd = [
        "codex",
        "exec",
        "--json",
        "--ignore-user-config",
        "--skip-git-repo-check",
        "--dangerously-bypass-approvals-and-sandbox",
    ]
    if config.cli_model:
        cmd.extend(["-m", config.cli_model])
    if config.cli_effort:
        cmd.extend(["-c", f"model_reasoning_effort={json.dumps(config.cli_effort)}"])
    cmd.extend(["-C", str(config.workspace_dir), prompt])
    return cmd


def _build_agy_cmd(config: RunnerConfig, prompt: str) -> list[str]:
    cmd = [
        "agy",
        "--output-format",
        "stream-json",
        "--dangerously-skip-permissions",
    ]
    if config.cli_model:
        cmd.extend(["--model", config.cli_model])
    if config.cli_effort:
        cmd.extend(["--effort", config.cli_effort])
    cmd.extend(["-p", prompt])
    return cmd


def build_cli_command(config: RunnerConfig, prompt: str) -> list[str]:
    builders = {
        "claude": _build_claude_cmd,
        "codex": _build_codex_cmd,
        "agy": _build_agy_cmd,
    }
    return builders[config.runner](config, prompt)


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


async def _read_stream_with_timestamps(
    stream: asyncio.StreamReader | None,
    start_monotonic: float,
) -> list[tuple[float, str]]:
    lines: list[tuple[float, str]] = []
    if stream is None:
        return lines
    while True:
        raw = await stream.readline()
        if not raw:
            break
        lines.append((round(time.monotonic() - start_monotonic, 3), raw.decode("utf-8", errors="replace")))
    return lines


def _isolated_env(config: RunnerConfig) -> dict[str, str]:
    env = {
        key: val
        for key, val in os.environ.items()
        if key not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "CLAUDECODE"}
    }
    env["VAULT_DIR"] = str(config.vault_dir)
    return env


def _maybe_wrap_seatbelt(config: RunnerConfig, cmd: list[str]) -> tuple[list[str], Path | None]:
    if not should_wrap_seatbelt(sandbox=config.sandbox):
        return (cmd, None)
    write_dirs = [
        config.workspace_dir,
        config.vault_dir,
        config.xdg_config_dir,
        *_cli_state_write_dirs(config.runner),
    ]
    profile_text = build_seatbelt_profile(write_dirs)
    with tempfile.NamedTemporaryFile(mode="w", suffix=".sb", delete=False, encoding="utf-8") as handle:
        handle.write(profile_text)
        profile_path = Path(handle.name)
    return (["sandbox-exec", "-f", str(profile_path), *cmd], profile_path)


async def run_cli_turn(
    config: RunnerConfig,
    prompt: str,
    *,
    known_skills: Collection[str],
) -> TurnResult:
    cmd, profile_path = _maybe_wrap_seatbelt(config, build_cli_command(config, prompt))
    start = time.monotonic()
    timed_out = False
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(config.workspace_dir),
            env=_isolated_env(config),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=10 * 1024 * 1024,
        )
        try:
            stdout_task = asyncio.create_task(_read_stream_with_timestamps(proc.stdout, start))
            stderr_task = asyncio.create_task(_read_stream_with_timestamps(proc.stderr, start))
            await asyncio.wait_for(proc.wait(), timeout=config.turn_timeout_s)
            stdout_lines = await stdout_task
            stderr_lines = await stderr_task
        except TimeoutError:
            timed_out = True
            proc.kill()
            await proc.wait()
            stdout_lines = []
            stderr_lines = [(round(time.monotonic() - start, 3), f"Timed out after {config.turn_timeout_s}s")]
        exit_code = proc.returncode if proc.returncode is not None else -1
    finally:
        if profile_path is not None:
            profile_path.unlink(missing_ok=True)

    text, session_id, calls, raw_count = parse_ndjson_events(stdout_lines)
    usage = extract_ndjson_usage(stdout_lines)
    triggered = extract_triggered_skills(calls, known_skills=known_skills, raw_lines=stdout_lines)
    if not text and raw_count == 0 and stdout_lines:
        text = "".join(line for _, line in stdout_lines).strip()
    stderr_text = "".join(line for _, line in stderr_lines).strip()
    return TurnResult(
        text=text,
        session_id=session_id,
        tool_calls=calls,
        triggered_skills=triggered,
        exit_code=exit_code,
        stderr=stderr_text[:4000],
        duration_s=round(time.monotonic() - start, 3),
        timed_out=timed_out,
        raw_event_count=raw_count,
        usage=usage,
    )
