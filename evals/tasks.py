"""Inspect AI tasks, solver, and scorer for cross-harness skill trigger evaluations."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from inspect_ai import Task, task
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.model import ModelOutput
from inspect_ai.scorer import CORRECT, INCORRECT, Score, Scorer, Target, accuracy, scorer, stderr
from inspect_ai.solver import Generate, Solver, TaskState, solver
from pydantic import BaseModel, Field

from runners import (
    SCENARIOS_PATH,
    SKILLS_DIR,
    RunnerConfig,
    RunnerName,
    SandboxMode,
    discover_skills,
    install_skills_in_workspace,
    run_cli_turn,
    turn_to_inspect_messages,
)

if TYPE_CHECKING:
    from collections.abc import Sequence


class Scenario(BaseModel):
    id: str
    skill: str
    should_trigger: bool
    forbid_skills: list[str] = Field(default_factory=list)
    title: str
    workspace_files: dict[str, str] = Field(default_factory=dict)
    prompt: str


class TriggerEvaluation(BaseModel):
    passed: bool
    expected_skill: str
    should_trigger: bool
    triggered_skills: list[str]
    forbidden_triggered: list[str] = Field(default_factory=list)
    reason: str


def _parse_filter(raw: str | list[str]) -> set[str]:
    parts = raw if isinstance(raw, list) else raw.split(",")
    return {str(part).strip() for part in parts if str(part).strip()}


def load_scenarios(
    *,
    scenarios_path: Path = SCENARIOS_PATH,
    skill_filter: str | list[str] = "",
    scenario_filter: str | list[str] = "",
) -> list[Scenario]:
    raw = json.loads(scenarios_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        msg = f"Expected JSON list in {scenarios_path}"
        raise TypeError(msg)
    scenarios = [Scenario.model_validate(item) for item in raw]
    wanted_skills = _parse_filter(skill_filter)
    if wanted_skills:
        scenarios = [item for item in scenarios if item.skill in wanted_skills]
    wanted_ids = _parse_filter(scenario_filter)
    if wanted_ids:
        scenarios = [item for item in scenarios if item.id in wanted_ids]
    return scenarios


def evaluate_trigger_result(
    scenario: Scenario,
    triggered_skills: Sequence[str],
) -> TriggerEvaluation:
    triggered = list(triggered_skills)
    target_triggered = scenario.skill in triggered
    forbidden = [name for name in triggered if name in set(scenario.forbid_skills)]

    passed = (target_triggered == scenario.should_trigger) and not forbidden

    if passed:
        if scenario.should_trigger:
            reason = f"Expected skill '{scenario.skill}' triggered (observed: {triggered})."
        else:
            reason = f"Skill '{scenario.skill}' did not trigger as expected (observed: {triggered or ['none']})."
    elif scenario.should_trigger and not target_triggered:
        reason = f"Expected skill '{scenario.skill}' to trigger, but observed: {triggered or ['none']}."
    elif not scenario.should_trigger and target_triggered:
        reason = f"Expected skill '{scenario.skill}' NOT to trigger, but observed: {triggered}."
    else:
        reason = f"Forbidden skill(s) triggered: {forbidden} (observed: {triggered})."

    return TriggerEvaluation(
        passed=passed,
        expected_skill=scenario.skill,
        should_trigger=scenario.should_trigger,
        triggered_skills=triggered,
        forbidden_triggered=forbidden,
        reason=reason,
    )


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


def _init_git_repo(workspace_dir: Path) -> None:
    # A local .git directory stops CLIs from walking up into parent directories for skills.
    clean_env = {k: v for k, v in os.environ.items() if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"}}
    subprocess.run(
        ["git", "init", "-q", "-b", "main"],  # noqa: S607 — git is resolved from PATH
        cwd=str(workspace_dir),
        env=clean_env,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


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

            _init_git_repo(workspace_dir)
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


def _build_dataset(*, skill_filter: str | list[str], scenario_filter: str | list[str]) -> MemoryDataset:
    scenarios = load_scenarios(skill_filter=skill_filter, scenario_filter=scenario_filter)
    samples = [
        Sample(
            id=item.id,
            input=item.prompt,
            target=item.skill if item.should_trigger else "none",
            metadata={"scenario": item.model_dump(), "skill": item.skill, "should_trigger": item.should_trigger},
        )
        for item in scenarios
    ]
    return MemoryDataset(samples=samples, name="skills-triggers")


def _build_task(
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
    return Task(
        dataset=_build_dataset(skill_filter=skill, scenario_filter=scenario),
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
    return _build_task(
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
def verify_pr_triggers(
    *,
    runner: RunnerName = "claude",
    scenario: str | list[str] = "",
    sandbox: SandboxMode = "seatbelt",
    turn_timeout_s: int = 90,
    max_turns: int = 4,
    cli_model: str = "",
    cli_effort: str = "",
) -> Task:
    return _build_task(
        runner=runner,
        skill="verify-pr",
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
    return _build_task(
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
    return _build_task(
        runner=runner,
        skill="wiki",
        scenario=scenario,
        sandbox=sandbox,
        turn_timeout_s=turn_timeout_s,
        max_turns=max_turns,
        cli_model=cli_model,
        cli_effort=cli_effort,
    )
