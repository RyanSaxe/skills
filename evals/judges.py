"""Hybrid deterministic and LLM-as-a-judge scoring for behavioral skill evaluations."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from inspect_ai.model import get_model
from pydantic import BaseModel, Field

JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)
DETERMINISTIC_WEIGHT = 0.6
JUDGE_WEIGHT = 0.4
DEFAULT_JUDGE_PASS_SCORE = 0.7


class CheckResult(BaseModel):
    name: str
    passed: bool
    detail: str


class JudgeVerdict(BaseModel):
    used: bool
    passed: bool | None = None
    score: float | None = None
    rationale: str = ""
    model: str = ""
    note: str = ""


class BehavioralEvaluation(BaseModel):
    scenario_id: str
    skill: str
    deterministic_passed: bool
    deterministic_score: float
    checks: list[CheckResult] = Field(default_factory=list)
    judge: JudgeVerdict
    combined_score: float
    passed: bool
    summary: str


JudgeCallable = Callable[[str], Awaitable[str]]


def build_judge_prompt(
    *,
    scenario_prompt: str,
    rubric: str,
    checks: list[CheckResult],
    evidence: dict[str, Any],
) -> str:
    check_lines = "\n".join(f"- {'PASS' if item.passed else 'FAIL'} {item.name}: {item.detail}" for item in checks)
    evidence_json = json.dumps(evidence, indent=2, sort_keys=True)[:12000]
    return (
        "You are grading an autonomous coding agent's execution of a skill.\n"
        "Respond with ONLY a JSON object with keys:\n"
        '  "passed": boolean,\n'
        '  "score": number between 0.0 and 1.0,\n'
        '  "rationale": concise string explaining the grade.\n\n'
        f"User prompt:\n{scenario_prompt}\n\n"
        f"Qualitative rubric:\n{rubric}\n\n"
        f"Deterministic checks:\n{check_lines}\n\n"
        f"Observed artifacts and transcript excerpt:\n{evidence_json}\n"
    )


def parse_judge_response(raw_text: str, *, model_name: str) -> JudgeVerdict:
    match = JSON_BLOCK_RE.search(raw_text)
    if match is None:
        return JudgeVerdict(
            used=True,
            passed=False,
            score=0.0,
            rationale=f"Judge output did not contain JSON: {raw_text[:200]}",
            model=model_name,
        )
    try:
        parsed = json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        return JudgeVerdict(
            used=True,
            passed=False,
            score=0.0,
            rationale=f"Judge JSON parse error: {exc}",
            model=model_name,
        )
    if not isinstance(parsed, dict):
        return JudgeVerdict(
            used=True,
            passed=False,
            score=0.0,
            rationale="Judge JSON payload was not an object.",
            model=model_name,
        )
    raw_score = parsed.get("score", 0.0)
    score = max(0.0, min(1.0, float(raw_score))) if isinstance(raw_score, (int, float)) else 0.0
    passed = bool(parsed.get("passed", score >= DEFAULT_JUDGE_PASS_SCORE))
    rationale = str(parsed.get("rationale") or "").strip()
    return JudgeVerdict(
        used=True,
        passed=passed,
        score=round(score, 4),
        rationale=rationale,
        model=model_name,
    )


async def run_llm_judge(
    prompt: str,
    *,
    judge_model: str = "",
    judge_fn: JudgeCallable | None = None,
) -> JudgeVerdict:
    if judge_fn is not None:
        raw_text = await judge_fn(prompt)
        return parse_judge_response(raw_text, model_name=judge_model or "injected-judge")

    normalized = judge_model.strip()
    if not normalized or normalized == "mockllm/model":
        return JudgeVerdict(
            used=False,
            model=normalized,
            note="Deterministic-only score: judge_model unset or mockllm/model.",
        )

    model = get_model(normalized)
    output = await model.generate(prompt)
    return parse_judge_response(output.completion, model_name=normalized)


def combine_behavioral_evaluation(
    *,
    scenario_id: str,
    skill: str,
    checks: list[CheckResult],
    judge: JudgeVerdict,
) -> BehavioralEvaluation:
    total = len(checks)
    passed_count = sum(1 for item in checks if item.passed)
    det_score = round(passed_count / total, 4) if total else 0.0
    det_passed = total > 0 and passed_count == total

    if judge.used and judge.score is not None:
        combined = round(DETERMINISTIC_WEIGHT * det_score + JUDGE_WEIGHT * judge.score, 4)
        overall_passed = det_passed and bool(judge.passed)
        judge_note = f"judge={judge.score:.2f} ({'pass' if judge.passed else 'fail'})"
    else:
        combined = det_score
        overall_passed = det_passed
        judge_note = judge.note or "deterministic-only"

    failed_names = [item.name for item in checks if not item.passed]
    det_summary = f"{passed_count}/{total} deterministic checks passed"
    if failed_names:
        det_summary += f" (failed: {', '.join(failed_names)})"

    return BehavioralEvaluation(
        scenario_id=scenario_id,
        skill=skill,
        deterministic_passed=det_passed,
        deterministic_score=det_score,
        checks=checks,
        judge=judge,
        combined_score=combined,
        passed=overall_passed,
        summary=f"{det_summary}; {judge_note}.",
    )
