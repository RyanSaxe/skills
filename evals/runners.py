"""Local CLI runners, skill discovery, workspace setup, and macOS Seatbelt jail."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml
from pydantic import BaseModel, Field

from ndjson import (
    ToolCallRecord,
    TurnResult,
    TurnUsage,
    extract_ndjson_usage,
    extract_triggered_skills,
    parse_ndjson_events,
    turn_to_inspect_messages,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

__all__ = [
    "EVALS_DIR",
    "REPO_ROOT",
    "SCENARIOS_PATH",
    "SKILLS_DIR",
    "RunnerConfig",
    "RunnerName",
    "SandboxMode",
    "SkillSpec",
    "ToolCallRecord",
    "TurnResult",
    "TurnUsage",
    "build_cli_command",
    "build_isolated_env",
    "build_seatbelt_profile",
    "discover_skills",
    "extract_ndjson_usage",
    "extract_triggered_skills",
    "init_git_repo",
    "install_skills_in_workspace",
    "parse_ndjson_events",
    "parse_skill_frontmatter",
    "run_cli_turn",
    "should_wrap_seatbelt",
    "turn_to_inspect_messages",
]

RunnerName = Literal["claude", "codex", "agy"]
SandboxMode = Literal["seatbelt", "none"]

EVALS_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVALS_DIR.parent
SKILLS_DIR = REPO_ROOT / "skills"
SCENARIOS_PATH = EVALS_DIR / "scenarios.json"

FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.DOTALL)


class SkillSpec(BaseModel):
    name: str
    description: str
    path: Path
    body: str


class RunnerConfig(BaseModel):
    runner: RunnerName = "claude"
    cli_model: str = ""
    cli_effort: str = ""
    sandbox: SandboxMode = "seatbelt"
    turn_timeout_s: int = 90
    max_turns: int = 4
    workspace_dir: Path
    vault_dir: Path | None = None
    xdg_config_dir: Path
    extra_write_dirs: list[Path] = Field(default_factory=list)
    extra_path_dirs: list[Path] = Field(default_factory=list)
    extra_env: dict[str, str] = Field(default_factory=dict)


def build_isolated_env(
    *,
    vault_dir: Path | None = None,
    extra_path_dirs: Sequence[Path] = (),
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    env = {
        key: val
        for key, val in os.environ.items()
        if key not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "CLAUDECODE", "VAULT_DIR", "WIKI_DIR"}
    }
    if vault_dir is not None:
        env["VAULT_DIR"] = str(vault_dir)
    if extra_path_dirs:
        prefix = os.pathsep.join(str(path) for path in extra_path_dirs)
        existing = env.get("PATH", "")
        env["PATH"] = f"{prefix}{os.pathsep}{existing}" if existing else prefix
    if extra_env:
        env.update(extra_env)
    return env


def init_git_repo(repo_dir: Path, *, branch: str = "main") -> None:
    # A local .git directory stops CLIs from walking up into parent directories for skills.
    env = build_isolated_env()
    subprocess.run(  # noqa: S603 — fixed git subcommand with controlled branch name
        ["git", "init", "-q", "-b", branch],  # noqa: S607 — git is resolved from PATH
        cwd=str(repo_dir),
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["git", "config", "user.name", "Eval Runner"],  # noqa: S607 — git is resolved from PATH
        cwd=str(repo_dir),
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["git", "config", "user.email", "eval@example.invalid"],  # noqa: S607 — git is resolved from PATH
        cwd=str(repo_dir),
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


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


async def _read_stream_with_timestamps(
    stream: asyncio.StreamReader | None,
    start_monotonic: float,
    *,
    sink: list[tuple[float, str]],
) -> None:
    if stream is None:
        return
    while True:
        raw = await stream.readline()
        if not raw:
            break
        sink.append((round(time.monotonic() - start_monotonic, 3), raw.decode("utf-8", errors="replace")))


def _maybe_wrap_seatbelt(config: RunnerConfig, cmd: list[str]) -> tuple[list[str], Path | None]:
    if not should_wrap_seatbelt(sandbox=config.sandbox):
        return (cmd, None)
    write_dirs = [
        config.workspace_dir,
        *([config.vault_dir] if config.vault_dir is not None else []),
        config.xdg_config_dir,
        *config.extra_write_dirs,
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
    env = build_isolated_env(
        vault_dir=config.vault_dir,
        extra_path_dirs=config.extra_path_dirs,
        extra_env=config.extra_env,
    )
    start = time.monotonic()
    timed_out = False
    stdout_lines: list[tuple[float, str]] = []
    stderr_lines: list[tuple[float, str]] = []
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(config.workspace_dir),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=10 * 1024 * 1024,
        )
        stdout_task = asyncio.create_task(_read_stream_with_timestamps(proc.stdout, start, sink=stdout_lines))
        stderr_task = asyncio.create_task(_read_stream_with_timestamps(proc.stderr, start, sink=stderr_lines))
        try:
            await asyncio.wait_for(proc.wait(), timeout=config.turn_timeout_s)
            await asyncio.gather(stdout_task, stderr_task)
        except TimeoutError:
            timed_out = True
            proc.kill()
            await proc.wait()
            stdout_task.cancel()
            stderr_task.cancel()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
            stderr_lines.append((round(time.monotonic() - start, 3), f"Timed out after {config.turn_timeout_s}s"))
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
