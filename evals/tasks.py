"""Inspect AI tasks, solvers, and scorers for cross-harness trigger and behavioral skill evals."""

from __future__ import annotations

import tempfile
from pathlib import Path

from inspect_ai import Task, task
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.model import ModelOutput
from inspect_ai.scorer import CORRECT, INCORRECT, Score, Scorer, Target, accuracy, mean, scorer, stderr
from inspect_ai.solver import Generate, Solver, TaskState, solver

from behavioral import (
    BehavioralScenario,
    evaluate_behavioral_workspace,
    load_behavioral_scenarios,
    setup_behavioral_workspace,
)
from behavioral_fixtures import BehavioralContext
from judges import CheckResult, build_judge_prompt, combine_behavioral_evaluation, run_llm_judge
from runners import (
    SKILLS_DIR,
    RunnerConfig,
    RunnerName,
    SandboxMode,
    discover_skills,
    init_git_repo,
    install_skills_in_workspace,
    run_cli_turn,
    turn_to_inspect_messages,
)
from triggers import Scenario, evaluate_trigger_result, load_scenarios


def _write_workspace_files(workspace_dir: Path, files: dict[str, str]) -> None:
    for rel_path, content in files.items():
        dest = workspace_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")


def _seed_isolated_vault(vault_dir: Path) -> None:
    wiki_dir = vault_dir / "wiki"
    wiki_dir.mkdir(parents=True, exist_ok=True)
    (wiki_dir / "index.md").write_text("# Wiki index\n", encoding="utf-8")
    (wiki_dir / "log.md").write_text("# Wiki log\n", encoding="utf-8")


@solver
def skill_trigger_solver(
    *,
    runner: RunnerName = "claude",
    sandbox: SandboxMode = "seatbelt",
    turn_timeout_s: int = 90,
    max_turns: int = 4,
    cli_model: str = "",
    cli_effort: str = "",
    skills_dir: Path = SKILLS_DIR,
) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        _ = generate
        scenario = Scenario.model_validate(state.metadata["scenario"])
        catalog = discover_skills(skills_dir)

        with tempfile.TemporaryDirectory(prefix="skills-eval-") as raw_tmp:
            tmp_root = Path(raw_tmp)
            workspace_dir = tmp_root / "workspace"
            vault_dir = tmp_root / "vault"
            xdg_config_dir = tmp_root / "xdg-config"
            workspace_dir.mkdir(parents=True, exist_ok=True)
            xdg_config_dir.mkdir(parents=True, exist_ok=True)

            init_git_repo(workspace_dir)
            install_skills_in_workspace(workspace_dir, catalog)
            _write_workspace_files(workspace_dir, scenario.workspace_files)
            _seed_isolated_vault(vault_dir)

            config = RunnerConfig(
                runner=runner,
                cli_model=cli_model,
                cli_effort=cli_effort,
                sandbox=sandbox,
                turn_timeout_s=turn_timeout_s,
                max_turns=max_turns,
                workspace_dir=workspace_dir,
                vault_dir=vault_dir,
                xdg_config_dir=xdg_config_dir,
            )
            turn = await run_cli_turn(config, scenario.prompt, known_skills=catalog.keys())

        state.messages.extend(turn_to_inspect_messages(turn))
        state.output = ModelOutput.from_content(model=f"cli/{runner}", content=turn.text)
        state.metadata["trigger_run"] = {
            "runner": runner,
            "triggered_skills": turn.triggered_skills,
            "tool_calls": [call.model_dump() for call in turn.tool_calls],
            "duration_s": turn.duration_s,
            "exit_code": turn.exit_code,
            "timed_out": turn.timed_out,
            "stderr": turn.stderr,
            "usage": turn.usage.model_dump(),
        }
        return state

    return solve


@scorer(metrics=[accuracy(), stderr()])
def trigger_scorer() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        _ = target
        scenario = Scenario.model_validate(state.metadata["scenario"])
        run_info = state.metadata.get("trigger_run") or {}
        triggered = list(run_info.get("triggered_skills") or [])
        evaluation = evaluate_trigger_result(scenario, triggered)
        return Score(
            value=CORRECT if evaluation.passed else INCORRECT,
            answer=", ".join(triggered) or "none",
            explanation=evaluation.reason,
            metadata=evaluation.model_dump(),
        )

    return score


@solver
def skill_behavior_solver(
    *,
    runner: RunnerName = "claude",
    sandbox: SandboxMode = "seatbelt",
    turn_timeout_s: int = 240,
    max_turns: int = 16,
    cli_model: str = "",
    cli_effort: str = "",
    skills_dir: Path = SKILLS_DIR,
) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        _ = generate
        scenario = BehavioralScenario.model_validate(state.metadata["behavioral_scenario"])
        catalog = discover_skills(skills_dir)

        with tempfile.TemporaryDirectory(prefix="skills-behavior-") as raw_tmp:
            tmp_root = Path(raw_tmp)
            ctx = BehavioralContext(
                tmp_root=tmp_root,
                workspace_dir=tmp_root / "workspace",
                vault_dir=tmp_root / "vault",
                xdg_config_dir=tmp_root / "xdg-config",
            )
            ctx.workspace_dir.mkdir(parents=True, exist_ok=True)
            ctx.xdg_config_dir.mkdir(parents=True, exist_ok=True)

            setup_behavioral_workspace(scenario, ctx)
            install_skills_in_workspace(ctx.workspace_dir, catalog)

            config = RunnerConfig(
                runner=runner,
                cli_model=cli_model,
                cli_effort=cli_effort,
                sandbox=sandbox,
                turn_timeout_s=turn_timeout_s or scenario.turn_timeout_s,
                max_turns=max_turns or scenario.max_turns,
                workspace_dir=ctx.workspace_dir,
                vault_dir=ctx.vault_dir,
                xdg_config_dir=ctx.xdg_config_dir,
                extra_write_dirs=ctx.extra_write_dirs,
                extra_path_dirs=ctx.extra_path_dirs,
                extra_env=ctx.extra_env,
            )
            turn = await run_cli_turn(config, scenario.prompt, known_skills=catalog.keys())
            checks, evidence = evaluate_behavioral_workspace(scenario, ctx)

        state.messages.extend(turn_to_inspect_messages(turn))
        state.output = ModelOutput.from_content(model=f"cli/{runner}", content=turn.text)
        state.metadata["behavior_run"] = {
            "runner": runner,
            "triggered_skills": turn.triggered_skills,
            "checks": [item.model_dump() for item in checks],
            "evidence": {
                **evidence,
                "triggered_skills": turn.triggered_skills,
                "assistant_text": turn.text[:4000],
            },
            "duration_s": turn.duration_s,
            "exit_code": turn.exit_code,
            "timed_out": turn.timed_out,
            "stderr": turn.stderr,
            "usage": turn.usage.model_dump(),
        }
        return state

    return solve


@scorer(metrics=[mean(), stderr()])
def behavioral_scorer(*, judge_model: str = "") -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        _ = target
        scenario = BehavioralScenario.model_validate(state.metadata["behavioral_scenario"])
        run_info = state.metadata.get("behavior_run") or {}
        checks = [CheckResult.model_validate(item) for item in run_info.get("checks") or []]
        evidence = dict(run_info.get("evidence") or {})

        judge_prompt = build_judge_prompt(
            scenario_prompt=scenario.prompt,
            rubric=scenario.rubric,
            checks=checks,
            evidence=evidence,
        )
        verdict = await run_llm_judge(judge_prompt, judge_model=judge_model)
        evaluation = combine_behavioral_evaluation(
            scenario_id=scenario.id,
            skill=scenario.skill,
            checks=checks,
            judge=verdict,
        )
        return Score(
            value=evaluation.combined_score,
            answer="pass" if evaluation.passed else "fail",
            explanation=evaluation.summary,
            metadata=evaluation.model_dump(),
        )

    return score


def _build_trigger_task(
    *,
    runner: RunnerName,
    skill: str | list[str],
    scenario: str | list[str],
    sandbox: SandboxMode,
    turn_timeout_s: int,
    max_turns: int,
    cli_model: str,
    cli_effort: str,
) -> Task:
    scenarios = load_scenarios(skill_filter=skill, scenario_filter=scenario)
    samples = [
        Sample(
            id=item.id,
            input=item.prompt,
            target=item.skill if item.should_trigger else "none",
            metadata={"scenario": item.model_dump(), "skill": item.skill, "should_trigger": item.should_trigger},
        )
        for item in scenarios
    ]
    return Task(
        dataset=MemoryDataset(samples=samples, name="skills-triggers"),
        solver=skill_trigger_solver(
            runner=runner,
            sandbox=sandbox,
            turn_timeout_s=turn_timeout_s,
            max_turns=max_turns,
            cli_model=cli_model,
            cli_effort=cli_effort,
        ),
        scorer=trigger_scorer(),
    )


def _build_behavior_task(
    *,
    runner: RunnerName,
    skill: str | list[str],
    scenario: str | list[str],
    sandbox: SandboxMode,
    turn_timeout_s: int,
    max_turns: int,
    cli_model: str,
    cli_effort: str,
    judge_model: str,
) -> Task:
    scenarios = load_behavioral_scenarios(skill_filter=skill, scenario_filter=scenario)
    samples = [
        Sample(
            id=item.id,
            input=item.prompt,
            target=item.skill,
            metadata={"behavioral_scenario": item.model_dump(), "skill": item.skill},
        )
        for item in scenarios
    ]
    return Task(
        dataset=MemoryDataset(samples=samples, name="skills-behavior"),
        solver=skill_behavior_solver(
            runner=runner,
            sandbox=sandbox,
            turn_timeout_s=turn_timeout_s,
            max_turns=max_turns,
            cli_model=cli_model,
            cli_effort=cli_effort,
        ),
        scorer=behavioral_scorer(judge_model=judge_model),
    )


@task
def skill_triggers(
    *,
    runner: RunnerName = "claude",
    skill: str | list[str] = "",
    scenario: str | list[str] = "",
    sandbox: SandboxMode = "seatbelt",
    turn_timeout_s: int = 90,
    max_turns: int = 4,
    cli_model: str = "",
    cli_effort: str = "",
) -> Task:
    return _build_trigger_task(
        runner=runner,
        skill=skill,
        scenario=scenario,
        sandbox=sandbox,
        turn_timeout_s=turn_timeout_s,
        max_turns=max_turns,
        cli_model=cli_model,
        cli_effort=cli_effort,
    )


@task
def verify_triggers(
    *,
    runner: RunnerName = "claude",
    scenario: str | list[str] = "",
    sandbox: SandboxMode = "seatbelt",
    turn_timeout_s: int = 90,
    max_turns: int = 4,
    cli_model: str = "",
    cli_effort: str = "",
) -> Task:
    return _build_trigger_task(
        runner=runner,
        skill="verify",
        scenario=scenario,
        sandbox=sandbox,
        turn_timeout_s=turn_timeout_s,
        max_turns=max_turns,
        cli_model=cli_model,
        cli_effort=cli_effort,
    )


@task
def ship_triggers(
    *,
    runner: RunnerName = "claude",
    scenario: str | list[str] = "",
    sandbox: SandboxMode = "seatbelt",
    turn_timeout_s: int = 90,
    max_turns: int = 4,
    cli_model: str = "",
    cli_effort: str = "",
) -> Task:
    return _build_trigger_task(
        runner=runner,
        skill="ship",
        scenario=scenario,
        sandbox=sandbox,
        turn_timeout_s=turn_timeout_s,
        max_turns=max_turns,
        cli_model=cli_model,
        cli_effort=cli_effort,
    )


@task
def repo_docs_triggers(
    *,
    runner: RunnerName = "claude",
    scenario: str | list[str] = "",
    sandbox: SandboxMode = "seatbelt",
    turn_timeout_s: int = 90,
    max_turns: int = 4,
    cli_model: str = "",
    cli_effort: str = "",
) -> Task:
    return _build_trigger_task(
        runner=runner,
        skill="repo-docs",
        scenario=scenario,
        sandbox=sandbox,
        turn_timeout_s=turn_timeout_s,
        max_turns=max_turns,
        cli_model=cli_model,
        cli_effort=cli_effort,
    )


@task
def wiki_triggers(
    *,
    runner: RunnerName = "claude",
    scenario: str | list[str] = "",
    sandbox: SandboxMode = "seatbelt",
    turn_timeout_s: int = 90,
    max_turns: int = 4,
    cli_model: str = "",
    cli_effort: str = "",
) -> Task:
    return _build_trigger_task(
        runner=runner,
        skill="wiki",
        scenario=scenario,
        sandbox=sandbox,
        turn_timeout_s=turn_timeout_s,
        max_turns=max_turns,
        cli_model=cli_model,
        cli_effort=cli_effort,
    )


@task
def skill_behavior(
    *,
    runner: RunnerName = "claude",
    skill: str | list[str] = "",
    scenario: str | list[str] = "",
    sandbox: SandboxMode = "seatbelt",
    turn_timeout_s: int = 240,
    max_turns: int = 16,
    cli_model: str = "",
    cli_effort: str = "",
    judge_model: str = "",
) -> Task:
    return _build_behavior_task(
        runner=runner,
        skill=skill,
        scenario=scenario,
        sandbox=sandbox,
        turn_timeout_s=turn_timeout_s,
        max_turns=max_turns,
        cli_model=cli_model,
        cli_effort=cli_effort,
        judge_model=judge_model,
    )


@task
def wiki_behavior(
    *,
    runner: RunnerName = "claude",
    scenario: str | list[str] = "",
    sandbox: SandboxMode = "seatbelt",
    turn_timeout_s: int = 240,
    max_turns: int = 16,
    cli_model: str = "",
    cli_effort: str = "",
    judge_model: str = "",
) -> Task:
    return _build_behavior_task(
        runner=runner,
        skill="wiki",
        scenario=scenario,
        sandbox=sandbox,
        turn_timeout_s=turn_timeout_s,
        max_turns=max_turns,
        cli_model=cli_model,
        cli_effort=cli_effort,
        judge_model=judge_model,
    )


@task
def repo_docs_behavior(
    *,
    runner: RunnerName = "claude",
    scenario: str | list[str] = "",
    sandbox: SandboxMode = "seatbelt",
    turn_timeout_s: int = 240,
    max_turns: int = 16,
    cli_model: str = "",
    cli_effort: str = "",
    judge_model: str = "",
) -> Task:
    return _build_behavior_task(
        runner=runner,
        skill="repo-docs",
        scenario=scenario,
        sandbox=sandbox,
        turn_timeout_s=turn_timeout_s,
        max_turns=max_turns,
        cli_model=cli_model,
        cli_effort=cli_effort,
        judge_model=judge_model,
    )


@task
def verify_behavior(
    *,
    runner: RunnerName = "claude",
    scenario: str | list[str] = "",
    sandbox: SandboxMode = "seatbelt",
    turn_timeout_s: int = 240,
    max_turns: int = 16,
    cli_model: str = "",
    cli_effort: str = "",
    judge_model: str = "",
) -> Task:
    return _build_behavior_task(
        runner=runner,
        skill="verify",
        scenario=scenario,
        sandbox=sandbox,
        turn_timeout_s=turn_timeout_s,
        max_turns=max_turns,
        cli_model=cli_model,
        cli_effort=cli_effort,
        judge_model=judge_model,
    )


@task
def ship_behavior(
    *,
    runner: RunnerName = "claude",
    scenario: str | list[str] = "",
    sandbox: SandboxMode = "seatbelt",
    turn_timeout_s: int = 240,
    max_turns: int = 16,
    cli_model: str = "",
    cli_effort: str = "",
    judge_model: str = "",
) -> Task:
    return _build_behavior_task(
        runner=runner,
        skill="ship",
        scenario=scenario,
        sandbox=sandbox,
        turn_timeout_s=turn_timeout_s,
        max_turns=max_turns,
        cli_model=cli_model,
        cli_effort=cli_effort,
        judge_model=judge_model,
    )
