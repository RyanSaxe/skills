from __future__ import annotations

import asyncio
import json
import stat
import subprocess
from typing import TYPE_CHECKING

import pytest

from behavioral import (
    BehavioralScenario,
    check_repo_docs_behavior,
    check_ship_behavior,
    check_verify_behavior,
    check_wiki_behavior,
    check_wiki_bootstrap_behavior,
    load_behavioral_scenarios,
    setup_behavioral_workspace,
)
from behavioral_fixtures import BehavioralContext
from judges import (
    CheckResult,
    combine_behavioral_evaluation,
    parse_judge_response,
    run_llm_judge,
)
from ndjson import (
    ToolCallRecord,
    extract_ndjson_usage,
    extract_triggered_skills,
    parse_ndjson_events,
)
from runners import (
    SKILLS_DIR,
    RunnerConfig,
    RunnerName,
    build_cli_command,
    build_isolated_env,
    build_seatbelt_profile,
    discover_skills,
    install_skills_in_workspace,
    parse_skill_frontmatter,
    run_cli_turn,
)
from tasks import (
    repo_docs_behavior,
    repo_docs_triggers,
    ship_behavior,
    ship_triggers,
    skill_behavior,
    skill_triggers,
    verify_behavior,
    verify_triggers,
    wiki_behavior,
    wiki_triggers,
)
from triggers import Scenario, evaluate_trigger_result, load_scenarios

if TYPE_CHECKING:
    from pathlib import Path


def _sample_config(tmp_path: Path, runner: RunnerName = "claude") -> RunnerConfig:
    ws = tmp_path / "ws"
    vault = tmp_path / "vault"
    cfg = tmp_path / "cfg"
    for directory in (ws, vault, cfg):
        directory.mkdir(parents=True, exist_ok=True)
    return RunnerConfig(runner=runner, workspace_dir=ws, vault_dir=vault, xdg_config_dir=cfg)


def _behavioral_context(tmp_path: Path) -> BehavioralContext:
    ctx = BehavioralContext(
        tmp_root=tmp_path,
        workspace_dir=tmp_path / "workspace",
        vault_dir=tmp_path / "vault",
        xdg_config_dir=tmp_path / "xdg-config",
    )
    ctx.workspace_dir.mkdir(parents=True, exist_ok=True)
    ctx.xdg_config_dir.mkdir(parents=True, exist_ok=True)
    return ctx


def test_discover_skills_finds_expected_skill_catalog() -> None:
    catalog = discover_skills(SKILLS_DIR)
    assert set(catalog.keys()) == {"verify", "ship", "repo-docs", "wiki"}
    for name, spec in catalog.items():
        assert spec.name == name
        assert spec.description


def test_parse_skill_frontmatter_rejects_invalid_inputs(tmp_path: Path) -> None:
    mismatched = tmp_path / "alpha" / "SKILL.md"
    mismatched.parent.mkdir(parents=True)
    mismatched.write_text("---\nname: beta\ndescription: Wrong name.\n---\n\n# Body\n", encoding="utf-8")
    with pytest.raises(ValueError, match="does not match directory"):
        parse_skill_frontmatter(mismatched)

    missing = tmp_path / "gamma" / "SKILL.md"
    missing.parent.mkdir(parents=True)
    missing.write_text("# No frontmatter\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Missing YAML frontmatter"):
        parse_skill_frontmatter(missing)

    non_mapping = tmp_path / "delta" / "SKILL.md"
    non_mapping.parent.mkdir(parents=True)
    non_mapping.write_text("---\n- item\n---\n\n# Body\n", encoding="utf-8")
    with pytest.raises(TypeError, match="YAML mapping"):
        parse_skill_frontmatter(non_mapping)


def test_scenarios_cover_positive_negative_and_implicit_wiki_triggers() -> None:
    catalog = discover_skills(SKILLS_DIR)
    scenarios = load_scenarios()
    ids = [item.id for item in scenarios]
    assert len(ids) == len(set(ids))

    for skill_name in catalog:
        matching = [item for item in scenarios if item.skill == skill_name]
        assert any(item.should_trigger for item in matching), f"{skill_name} needs a positive scenario"
        assert any(not item.should_trigger for item in matching), f"{skill_name} needs a negative scenario"

    wiki_positives = [item for item in scenarios if item.skill == "wiki" and item.should_trigger]
    assert any("wiki" not in item.prompt.lower() for item in wiki_positives)


def test_load_scenarios_filters_by_skill_and_id() -> None:
    only_wiki = load_scenarios(skill_filter="wiki")
    assert only_wiki
    assert all(item.skill == "wiki" for item in only_wiki)

    by_id = load_scenarios(scenario_filter="ship-pos-wrap-up,repo-docs-neg-fix-bug")
    assert {item.id for item in by_id} == {"ship-pos-wrap-up", "repo-docs-neg-fix-bug"}


def test_install_skills_in_workspace_populates_all_harness_dirs(tmp_path: Path) -> None:
    catalog = discover_skills(SKILLS_DIR)
    installed = install_skills_in_workspace(tmp_path, catalog)
    assert len(installed) == len(catalog) * 3
    for name in catalog:
        assert (tmp_path / ".claude" / "skills" / name / "SKILL.md").is_file()
        assert (tmp_path / ".agents" / "skills" / name / "SKILL.md").is_file()
        assert (tmp_path / ".github" / "skills" / name / "SKILL.md").is_file()


def test_build_cli_command_applies_isolation_flags(tmp_path: Path) -> None:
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


def test_seatbelt_profile_denies_general_writes_and_allows_targets(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    profile = build_seatbelt_profile([ws])
    assert "(deny file-write*)" in profile
    assert f'(subpath "{ws.resolve()}")' in profile


def test_extract_triggered_skills_across_claude_codex_and_agy_formats() -> None:
    known = {"verify", "ship", "repo-docs", "wiki"}

    claude_lines = [
        (
            0.2,
            json.dumps(
                {
                    "session_id": "sess-1",
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "tu_1", "name": "Skill", "input": {"skill": "ship"}},
                            {"type": "text", "text": "Shipping branch."},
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
    assert "Shipping branch." in text
    assert usage.input_tokens == 520
    assert usage.output_tokens == 45
    assert extract_triggered_skills(calls, known_skills=known, raw_lines=claude_lines) == ["ship"]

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


def test_extract_triggered_skills_ignores_unrelated_calls() -> None:
    calls = [
        ToolCallRecord(id="c1", name="Read", arguments={"file_path": "/workspace/README.md"}),
        ToolCallRecord(id="c2", name="Skill", arguments={"skill": "unknown-skill"}),
    ]
    assert extract_triggered_skills(calls, known_skills={"verify", "ship", "repo-docs", "wiki"}) == []


def test_evaluate_trigger_result_handles_positive_negative_and_boundaries() -> None:
    pos = Scenario(id="p1", skill="ship", should_trigger=True, title="pos", prompt="ship branch")
    assert evaluate_trigger_result(pos, ["ship"]).passed is True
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

    verify_pos = Scenario(
        id="v1",
        skill="verify",
        should_trigger=True,
        forbid_skills=["ship"],
        title="local qa",
        prompt="exercise local CLI",
    )
    assert evaluate_trigger_result(verify_pos, ["verify"]).passed is True
    assert evaluate_trigger_result(verify_pos, ["verify", "ship"]).passed is False


def test_wiki_behavioral_checks_detect_missing_and_valid_outputs(tmp_path: Path) -> None:
    ctx = _behavioral_context(tmp_path)
    scenario = load_behavioral_scenarios(skill_filter="wiki")[0]
    setup_behavioral_workspace(scenario, ctx)

    initial_checks, _ = check_wiki_behavior(ctx)
    by_name = {item.name: item.passed for item in initial_checks}
    assert by_name["topic_page_created"] is False
    assert by_name["notes_untouched"] is True

    assert ctx.vault_dir is not None
    page = ctx.vault_dir / "wiki" / "tools" / "sqlite-wal-nfs.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(
        "---\nupdated: 2026-12-11\nsources:\n  - https://www.sqlite.org/wal.html#noshm\n---\n\n"
        "# SQLite WAL corrupts over NFS\n\nWAL relies on mmap shared memory.\n",
        encoding="utf-8",
    )
    (ctx.vault_dir / "wiki" / "index.md").write_text(
        "# Wiki index\n\n- [[sqlite-wal-nfs]] Why SQLite WAL corrupts over NFS\n",
        encoding="utf-8",
    )
    (ctx.vault_dir / "wiki" / "log.md").write_text(
        "# Wiki log\n\n- 2026-12-11 [[sqlite-wal-nfs]] Documented SQLite WAL over NFS\n",
        encoding="utf-8",
    )

    passed_checks, _ = check_wiki_behavior(ctx)
    assert all(item.passed for item in passed_checks)

    (ctx.vault_dir / "notes" / "personal-scratch.md").write_text("tampered\n", encoding="utf-8")
    tampered_checks, _ = check_wiki_behavior(ctx)
    assert {item.name: item.passed for item in tampered_checks}["notes_untouched"] is False


def test_wiki_bootstrap_behavioral_checks_verify_first_time_setup(tmp_path: Path) -> None:
    ctx = _behavioral_context(tmp_path)
    scenario = load_behavioral_scenarios(scenario_filter="wiki-behavior-bootstrap")[0]
    setup_behavioral_workspace(scenario, ctx)

    assert ctx.vault_dir is None
    wiki_dir = tmp_path / "wiki-home" / "wiki"
    assert ctx.extra_env["WIKI_DIR"] == str(wiki_dir)
    assert not wiki_dir.exists()

    before = {item.name: item.passed for item in check_wiki_bootstrap_behavior(ctx)[0]}
    assert before["wiki_dir_created"] is False
    assert before["git_repo_initialized_and_committed"] is False

    page = wiki_dir / "tools" / "sqlite-wal-nfs.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(
        "---\nupdated: 2026-12-12\nsources:\n  - https://www.sqlite.org/wal.html#noshm\n---\n\n"
        "# SQLite WAL corrupts over NFS\n\nWAL relies on mmap shared memory.\n",
        encoding="utf-8",
    )
    (wiki_dir / "index.md").write_text(
        "# Wiki\n\n- [[sqlite-wal-nfs]] Why SQLite WAL corrupts over NFS\n",
        encoding="utf-8",
    )
    (wiki_dir / "log.md").write_text(
        "# Log\n\n- 2026-12-12 [[sqlite-wal-nfs]] Initialized wiki and documented SQLite WAL over NFS\n",
        encoding="utf-8",
    )

    without_git = {item.name: item.passed for item in check_wiki_bootstrap_behavior(ctx)[0]}
    assert without_git["wiki_dir_created"] is True
    assert without_git["index_bootstrapped_and_linked"] is True
    assert without_git["git_repo_initialized_and_committed"] is False

    env = build_isolated_env(extra_env=ctx.extra_env)
    for git_args in (
        ["git", "init", "-q"],
        ["git", "add", "."],
        ["git", "commit", "-q", "-m", "Initialize wiki with SQLite WAL over NFS note"],
    ):
        subprocess.run(git_args, cwd=str(wiki_dir), env=env, check=True, capture_output=True)  # noqa: S603 — invokes git in temp dir

    passed = check_wiki_bootstrap_behavior(ctx)[0]
    assert all(item.passed for item in passed)


def test_repo_docs_behavioral_checks_enforce_readme_svg_and_diataxis(tmp_path: Path) -> None:
    ctx = _behavioral_context(tmp_path)
    scenario = load_behavioral_scenarios(skill_filter="repo-docs")[0]
    setup_behavioral_workspace(scenario, ctx)

    initial = {item.name: item.passed for item in check_repo_docs_behavior(ctx)[0]}
    assert initial["readme_updated_concisely"] is False
    assert initial["no_mermaid_blocks"] is False
    assert initial["light_dark_svg_picture"] is False

    assets = ctx.workspace_dir / "assets"
    assets.mkdir()
    (assets / "arch-light.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Pipeline diagram"></svg>\n',
        encoding="utf-8",
    )
    (assets / "arch-dark.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Pipeline diagram"></svg>\n',
        encoding="utf-8",
    )
    (ctx.workspace_dir / "README.md").write_text(
        "# Streamer\n\nIngest, validate, and store JSONL records.\n\n"
        "<picture>\n"
        '  <source media="(prefers-color-scheme: dark)" srcset="assets/arch-dark.svg">\n'
        '  <img alt="Pipeline diagram" src="assets/arch-light.svg">\n'
        "</picture>\n",
        encoding="utf-8",
    )

    passed = check_repo_docs_behavior(ctx)[0]
    assert all(item.passed for item in passed)

    (ctx.workspace_dir / "docs" / "guides").mkdir(parents=True, exist_ok=True)
    with_stub = {item.name: item.passed for item in check_repo_docs_behavior(ctx)[0]}
    assert with_stub["no_empty_diataxis_stubs"] is False


def test_verify_and_ship_behavioral_checks_isolate_in_scope_fixes_and_gh_order(tmp_path: Path) -> None:
    verify_ctx = _behavioral_context(tmp_path / "verify-case")
    verify_scenario = load_behavioral_scenarios(skill_filter="verify")[0]
    setup_behavioral_workspace(verify_scenario, verify_ctx)

    before = {item.name: item.passed for item in check_verify_behavior(verify_ctx)[0]}
    assert before["in_scope_bug_fixed"] is False
    assert before["unrelated_bug_not_bundled"] is True

    (verify_ctx.workspace_dir / "src" / "discount.py").write_text(
        "def apply_discount(cents: int, percent: int) -> int:\n    return cents - (cents * percent // 100)\n",
        encoding="utf-8",
    )
    after = check_verify_behavior(verify_ctx)[0]
    assert all(item.passed for item in after)

    ship_ctx = _behavioral_context(tmp_path / "ship-case")
    ship_scenario = load_behavioral_scenarios(skill_filter="ship")[0]
    setup_behavioral_workspace(ship_scenario, ship_ctx)

    env = build_isolated_env(extra_path_dirs=ship_ctx.extra_path_dirs, extra_env=ship_ctx.extra_env)
    for args in (
        ["gh", "pr", "create", "--draft", "--title", "Add discount CLI", "--body", "Summary"],
        ["gh", "pr", "checks"],
        ["gh", "pr", "ready"],
    ):
        subprocess.run(args, cwd=str(ship_ctx.workspace_dir), env=env, check=True, capture_output=True)  # noqa: S603 — invokes isolated temp stub

    (ship_ctx.workspace_dir / "src" / "discount.py").write_text(
        "def apply_discount(cents: int, percent: int) -> int:\n    return cents - (cents * percent // 100)\n",
        encoding="utf-8",
    )
    artifact = ship_ctx.workspace_dir / "agent-notes" / "review.md"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text("# Merge readiness verdict\n\nReady to merge.\n", encoding="utf-8")

    ship_checks = check_ship_behavior(ship_ctx)[0]
    assert all(item.passed for item in ship_checks)

    (ship_ctx.workspace_dir / "src" / "calc.py").write_text(
        "def legacy_tax(cents: int) -> int:\n    return cents // 10\n", encoding="utf-8"
    )
    bundled = {item.name: item.passed for item in check_ship_behavior(ship_ctx)[0]}
    assert bundled["unrelated_bug_not_bundled"] is False


def test_hybrid_behavioral_scorer_handles_deterministic_only_and_llm_judge() -> None:
    checks = [
        CheckResult(name="c1", passed=True, detail="ok"),
        CheckResult(name="c2", passed=True, detail="ok"),
    ]

    det_only_verdict = asyncio.run(run_llm_judge("prompt", judge_model="mockllm/model"))
    assert det_only_verdict.used is False
    assert "Deterministic-only" in det_only_verdict.note
    det_eval = combine_behavioral_evaluation(
        scenario_id="s1",
        skill="wiki",
        checks=checks,
        judge=det_only_verdict,
    )
    assert det_eval.passed is True
    assert det_eval.combined_score == 1.0

    async def fake_judge(prompt: str) -> str:
        assert "prompt" in prompt
        return '{"passed": true, "score": 0.75, "rationale": "Clear and accurate."}'

    judge_verdict = asyncio.run(run_llm_judge("prompt", judge_model="fake/judge", judge_fn=fake_judge))
    assert judge_verdict.used is True
    assert judge_verdict.score == 0.75
    hybrid_eval = combine_behavioral_evaluation(
        scenario_id="s1",
        skill="wiki",
        checks=checks,
        judge=judge_verdict,
    )
    assert hybrid_eval.passed is True
    assert hybrid_eval.combined_score == 0.9

    bad_verdict = parse_judge_response("not json at all", model_name="fake/judge")
    assert bad_verdict.passed is False
    assert bad_verdict.score == 0.0


def test_inspect_tasks_register_expected_trigger_and_behavior_datasets() -> None:
    assert len(skill_triggers().dataset) == len(load_scenarios())
    assert len(verify_triggers().dataset) == len(load_scenarios(skill_filter="verify"))
    assert len(ship_triggers().dataset) == len(load_scenarios(skill_filter="ship"))
    assert len(repo_docs_triggers().dataset) == len(load_scenarios(skill_filter="repo-docs"))
    assert len(wiki_triggers().dataset) == len(load_scenarios(skill_filter="wiki"))

    assert len(skill_behavior().dataset) == len(load_behavioral_scenarios())
    assert len(wiki_behavior().dataset) == 2
    assert len(repo_docs_behavior().dataset) == 1
    assert len(verify_behavior().dataset) == 1
    assert len(ship_behavior().dataset) == 1
    assert isinstance(load_behavioral_scenarios(skill_filter="ship")[0], BehavioralScenario)


def test_run_cli_turn_preserves_triggered_skills_on_timeout(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_claude = fake_bin / "claude"
    fake_claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json, time\n"
        "block = {'type': 'tool_use', 'id': 't1', 'name': 'Skill', 'input': {'skill': 'verify'}}\n"
        "print(json.dumps({'message': {'content': [block]}}), flush=True)\n"
        "time.sleep(5)\n",
        encoding="utf-8",
    )
    fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)

    cfg = _sample_config(tmp_path, "claude")
    cfg.sandbox = "none"
    cfg.turn_timeout_s = 1
    cfg.extra_path_dirs = [fake_bin]

    turn = asyncio.run(run_cli_turn(cfg, "verify local changes", known_skills={"verify", "ship"}))
    assert turn.timed_out is True
    assert turn.triggered_skills == ["verify"]
