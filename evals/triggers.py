"""Trigger scenario loading and boundary evaluation for skill discovery tests."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from runners import SCENARIOS_PATH

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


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
