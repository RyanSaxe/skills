from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from runners import (
    SKILLS_DIR,
    RunnerConfig,
    RunnerName,
    ToolCallRecord,
    build_cli_command,
    build_seatbelt_profile,
    discover_skills,
    extract_ndjson_usage,
    extract_triggered_skills,
    install_skills_in_workspace,
    parse_ndjson_events,
    parse_skill_frontmatter,
)
from tasks import (
    Scenario,
    evaluate_trigger_result,
    load_scenarios,
    repo_docs_triggers,
    skill_triggers,
    verify_pr_triggers,
    wiki_triggers,
)

if TYPE_CHECKING:
    from pathlib import Path


def _sample_config(tmp_path: Path, runner: RunnerName = "claude") -> RunnerConfig:
    ws = tmp_path / "ws"
    vault = tmp_path / "vault"
    cfg = tmp_path / "cfg"
    for directory in (ws, vault, cfg):
        directory.mkdir(parents=True, exist_ok=True)
    return RunnerConfig(runner=runner, workspace_dir=ws, vault_dir=vault, xdg_config_dir=cfg)


def test_discover_skills_finds_portable_skills_with_valid_frontmatter() -> None:
    catalog = discover_skills(SKILLS_DIR)
    assert set(catalog.keys()) == {"verify-pr", "repo-docs", "wiki"}
    for name, spec in catalog.items():
        assert spec.name == name
        assert len(spec.description) > 20
        assert spec.body.startswith("# ")
        assert "/Users/" not in spec.body
        assert "$DOTFILES" not in spec.body


def test_parse_skill_frontmatter_rejects_mismatched_name(tmp_path: Path) -> None:
    skill_file = tmp_path / "alpha" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text("---\nname: beta\ndescription: Wrong name.\n---\n\n# Body\n", encoding="utf-8")
    with pytest.raises(ValueError, match="does not match directory"):
        parse_skill_frontmatter(skill_file)


def test_parse_skill_frontmatter_rejects_missing_frontmatter(tmp_path: Path) -> None:
    skill_file = tmp_path / "alpha" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text("# No frontmatter\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Missing YAML frontmatter"):
        parse_skill_frontmatter(skill_file)


def test_scenarios_cover_positive_and_negative_cases_for_every_skill() -> None:
    catalog = discover_skills(SKILLS_DIR)
    scenarios = load_scenarios()
    ids = [item.id for item in scenarios]
    assert len(ids) == len(set(ids))

    for skill_name in catalog:
        matching = [item for item in scenarios if item.skill == skill_name]
        assert any(item.should_trigger for item in matching), f"{skill_name} needs a positive scenario"
        assert any(not item.should_trigger for item in matching), f"{skill_name} needs a negative scenario"


def test_load_scenarios_filters_by_skill_and_id() -> None:
    only_wiki = load_scenarios(skill_filter="wiki")
    assert only_wiki
    assert all(item.skill == "wiki" for item in only_wiki)

    by_id = load_scenarios(scenario_filter="verify-pr-pos-draft-ready,repo-docs-neg-fix-bug")
    assert {item.id for item in by_id} == {"verify-pr-pos-draft-ready", "repo-docs-neg-fix-bug"}


def test_install_skills_in_workspace_populates_all_harness_dirs(tmp_path: Path) -> None:
    catalog = discover_skills(SKILLS_DIR)
    installed = install_skills_in_workspace(tmp_path, catalog)
    assert len(installed) == len(catalog) * 3
    for name in catalog:
        assert (tmp_path / ".claude" / "skills" / name / "SKILL.md").is_file()
        assert (tmp_path / ".agents" / "skills" / name / "SKILL.md").is_file()
        assert (tmp_path / ".github" / "skills" / name / "SKILL.md").is_file()


def test_build_cli_command_supports_claude_codex_and_agy(tmp_path: Path) -> None:
    claude_cmd = build_cli_command(_sample_config(tmp_path, "claude"), "hello")
    assert claude_cmd[0] == "claude"
    assert "--setting-sources" in claude_cmd
    assert "project" in claude_cmd
    assert "--strict-mcp-config" in claude_cmd

    codex_cfg = _sample_config(tmp_path, "codex")
    codex_cfg.cli_model = "o4-mini"
    codex_cfg.cli_effort = "low"
    codex_cmd = build_cli_command(codex_cfg, "hello")
    assert codex_cmd[:2] == ["codex", "exec"]
    assert "--ignore-user-config" in codex_cmd
    assert "-m" in codex_cmd
    assert "o4-mini" in codex_cmd

    agy_cmd = build_cli_command(_sample_config(tmp_path, "agy"), "hello")
    assert agy_cmd[0] == "agy"
    assert agy_cmd[-2:] == ["-p", "hello"]


def test_seatbelt_profile_allows_workspace_and_denies_general_writes(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    profile = build_seatbelt_profile([ws])
    assert "(deny file-write*)" in profile
    assert f'(subpath "{ws.resolve()}")' in profile


def test_extract_triggered_skills_across_claude_codex_and_agy_formats() -> None:
    known = {"verify-pr", "repo-docs", "wiki"}

    claude_lines = [
        (
            0.2,
            json.dumps(
                {
                    "session_id": "sess-1",
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "tu_1", "name": "Skill", "input": {"skill": "verify-pr"}},
                            {"type": "text", "text": "Checking draft PR."},
                        ]
                    },
                }
            ),
        ),
        (
            0.5,
            json.dumps(
                {
                    "type": "result",
                    "total_cost_usd": 0.012,
                    "usage": {"input_tokens": 120, "cache_read_input_tokens": 400, "output_tokens": 45},
                }
            ),
        ),
    ]
    text, sid, calls, count = parse_ndjson_events(claude_lines)
    usage = extract_ndjson_usage(claude_lines)
    assert sid == "sess-1"
    assert count == 2
    assert "Checking draft PR." in text
    assert usage.input_tokens == 520
    assert usage.output_tokens == 45
    assert extract_triggered_skills(calls, known_skills=known, raw_lines=claude_lines) == ["verify-pr"]

    codex_lines = [
        (
            0.3,
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "id": "cmd-1",
                        "type": "command_execution",
                        "command": "cat .agents/skills/repo-docs/SKILL.md",
                        "aggregated_output": "# Repository documentation",
                    },
                }
            ),
        )
    ]
    _, _, codex_calls, _ = parse_ndjson_events(codex_lines)
    assert extract_triggered_skills(codex_calls, known_skills=known, raw_lines=codex_lines) == ["repo-docs"]

    agy_lines = [
        (
            0.4,
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 1,
                        "state": "DONE",
                        "step_type": "tool",
                        "tool_name": "read_file",
                        "tool_info": {
                            "parameters": {"Path": "/workspace/.agents/skills/wiki/SKILL.md"},
                            "output": "ok",
                        },
                    },
                }
            ),
        )
    ]
    _, _, agy_calls, _ = parse_ndjson_events(agy_lines)
    assert extract_triggered_skills(agy_calls, known_skills=known, raw_lines=agy_lines) == ["wiki"]


def test_extract_triggered_skills_ignores_unrelated_reads() -> None:
    calls = [
        ToolCallRecord(id="c1", name="Read", arguments={"file_path": "/workspace/README.md"}),
        ToolCallRecord(id="c2", name="Skill", arguments={"skill": "unknown-skill"}),
    ]
    assert extract_triggered_skills(calls, known_skills={"verify-pr", "repo-docs", "wiki"}) == []


def test_evaluate_trigger_result_handles_positive_negative_and_boundaries() -> None:
    pos = Scenario(id="p1", skill="verify-pr", should_trigger=True, title="pos", prompt="check pr")
    assert evaluate_trigger_result(pos, ["verify-pr"]).passed is True
    assert evaluate_trigger_result(pos, []).passed is False
    assert evaluate_trigger_result(pos, ["wiki"]).passed is False

    neg = Scenario(
        id="n1",
        skill="wiki",
        should_trigger=False,
        forbid_skills=["wiki"],
        title="neg boundary",
        prompt="update README",
    )
    assert evaluate_trigger_result(neg, []).passed is True
    assert evaluate_trigger_result(neg, ["repo-docs"]).passed is True
    assert evaluate_trigger_result(neg, ["wiki"]).passed is False

    strict_neg = Scenario(
        id="n2",
        skill="repo-docs",
        should_trigger=False,
        forbid_skills=["repo-docs", "wiki", "verify-pr"],
        title="strict neg",
        prompt="fix parser.py",
    )
    assert evaluate_trigger_result(strict_neg, ["wiki"]).passed is False


def test_inspect_tasks_build_expected_sample_counts() -> None:
    all_task = skill_triggers()
    assert len(all_task.dataset) == len(load_scenarios())
    assert len(verify_pr_triggers().dataset) == len(load_scenarios(skill_filter="verify-pr"))
    assert len(repo_docs_triggers().dataset) == len(load_scenarios(skill_filter="repo-docs"))
    assert len(wiki_triggers().dataset) == len(load_scenarios(skill_filter="wiki"))
