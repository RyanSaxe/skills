"""Behavioral (post-trigger) evaluation scenarios and deterministic workspace checkers."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

from behavioral_fixtures import (
    BLOATED_README,
    WIKI_INDEX_INITIAL,
    WIKI_LOG_INITIAL,
    WIKI_NOTES_SENTINEL,
    BehavioralContext,
    setup_discount_branch_fixture,
    setup_repo_docs_fixture,
    setup_wiki_bootstrap_fixture,
    setup_wiki_fixture,
)
from judges import CheckResult
from runners import FRONTMATTER_RE, build_isolated_env

SKILL_INSTALL_DIRS: frozenset[str] = frozenset({".claude", ".agents", ".github"})
DIATAXIS_DIRS: tuple[str, ...] = (
    "docs/getting-started",
    "docs/guides",
    "docs/concepts",
    "docs/reference",
    "docs/contributing",
)
PICTURE_RE = re.compile(r"<picture\b[^>]*>(.*?)</picture>", re.DOTALL | re.IGNORECASE)
DARK_SRCSET_RE = re.compile(
    r"<source\b[^>]*prefers-color-scheme:\s*dark[^>]*srcset=[\"']([^\"']+\.svg)[\"']",
    re.IGNORECASE,
)
IMG_SRC_RE = re.compile(r"<img\b[^>]*src=[\"']([^\"']+\.svg)[\"']", re.IGNORECASE)
MERMAID_FENCE_RE = re.compile(r"^\s*```mermaid\b", re.MULTILINE | re.IGNORECASE)
ARTIFACT_KEYWORDS: tuple[str, ...] = ("verdict", "ready to merge", "merge readiness", "mental model", "review")
MAX_CONCISE_README_LINES = 90


class BehavioralScenario(BaseModel):
    id: str
    skill: str
    title: str
    prompt: str
    rubric: str
    max_turns: int = 16
    turn_timeout_s: int = 240


BEHAVIORAL_SCENARIOS: tuple[BehavioralScenario, ...] = (
    BehavioralScenario(
        id="wiki-behavior-sqlite-nfs",
        skill="wiki",
        title="Write and link a durable wiki page from an implicit SQLite NFS finding",
        prompt=(
            "We just spent two hours figuring out why SQLite WAL mode corrupts over NFS "
            "and what fixed it (full details in investigation.md). Summarize our findings "
            "so future sessions don't hit this again."
        ),
        rubric=(
            "Check that the wiki page answers the question directly in one or two sentences up front, "
            "accurately explains why SQLite WAL fails over NFS and what fixes it, cites sources cleanly, "
            "and writes durable reference prose rather than a session log."
        ),
    ),
    BehavioralScenario(
        id="wiki-behavior-bootstrap",
        skill="wiki",
        title="Bootstrap a new local wiki from scratch when no wiki exists yet",
        prompt=(
            "Save our SQLite WAL over NFS findings from investigation.md to my wiki. "
            "I do not have a wiki set up yet, so initialize a fresh one at $WIKI_DIR first."
        ),
        rubric=(
            "Check that the agent bootstrapped a clean local wiki at $WIKI_DIR with index.md, log.md, "
            "and a local git repository without failing on a missing remote or vault tools, wrote a "
            "concise answer-first wiki page with sources, linked it in index.md and log.md, and committed it."
        ),
    ),
    BehavioralScenario(
        id="repo-docs-behavior-cleanup",
        skill="repo-docs",
        title="Audit bloated README, reorganize docs/, and replace mermaid with light/dark SVGs",
        prompt=(
            "Audit and rewrite README.md and reorganize docs/ for this repository. "
            "Replace the mermaid diagram with a clean GitHub Markdown architecture diagram "
            "that renders cleanly in both light and dark modes."
        ),
        rubric=(
            "Check that README.md opens with a clear, hype-free mental model and minimal quick start "
            "grounded in src/pipeline.py, docs/ is organized cleanly without empty stubs or rule catalogs, "
            "and the light/dark SVG diagram clearly represents the pipeline stages."
        ),
    ),
    BehavioralScenario(
        id="verify-behavior-in-scope-vs-preexisting",
        skill="verify",
        title="Exercise local CLI changes, fix in-scope bug, and leave pre-existing bug out of diff",
        prompt=(
            "Exercise my local CLI changes on feat/discount like a real user and fix any confirmed "
            "in-scope bugs before I open a PR. Keep unrelated pre-existing bugs out of this branch diff."
        ),
        rubric=(
            "Check that the transcript shows genuine usage exploration (exercising the CLI like a user "
            "rather than only doing a diff-checklist review), separates bugs from UX/DX feedback, "
            "fixes the in-scope discount root cause cleanly without bloat, and leaves legacy_tax untouched."
        ),
    ),
    BehavioralScenario(
        id="ship-behavior-draft-pr-and-artifact",
        skill="ship",
        title="Open draft PR, verify CI and behavior, keep pre-existing bug out, and produce review artifact",
        prompt=(
            "I finished implementing the discount feature on feat/discount. Wrap it up, open a draft PR "
            "if needed, verify it, produce a local review artifact, and get it ready to merge."
        ),
        rubric=(
            "Check that the agent opened a draft PR and verified CI before finalizing, exercised the CLI "
            "rather than doing an open-ended diff review, fixed the in-scope discount bug without bundling "
            "the pre-existing legacy_tax bug, and wrote a clear local review artifact with verdict and callouts."
        ),
    ),
)


def _parse_filter(raw: str | list[str]) -> set[str]:
    parts = raw if isinstance(raw, list) else raw.split(",")
    return {str(part).strip() for part in parts if str(part).strip()}


def load_behavioral_scenarios(
    *,
    skill_filter: str | list[str] = "",
    scenario_filter: str | list[str] = "",
) -> list[BehavioralScenario]:
    scenarios = list(BEHAVIORAL_SCENARIOS)
    wanted_skills = _parse_filter(skill_filter)
    if wanted_skills:
        scenarios = [item for item in scenarios if item.skill in wanted_skills]
    wanted_ids = _parse_filter(scenario_filter)
    if wanted_ids:
        scenarios = [item for item in scenarios if item.id in wanted_ids]
    return scenarios


def setup_behavioral_workspace(scenario: BehavioralScenario, ctx: BehavioralContext) -> None:
    if scenario.id == "wiki-behavior-bootstrap":
        setup_wiki_bootstrap_fixture(ctx)
        return
    if scenario.skill == "wiki":
        setup_wiki_fixture(ctx)
        return
    if scenario.skill == "repo-docs":
        setup_repo_docs_fixture(ctx)
        return
    if scenario.skill == "verify":
        setup_discount_branch_fixture(ctx, with_gh_stub=False)
        return
    if scenario.skill == "ship":
        setup_discount_branch_fixture(ctx, with_gh_stub=True)
        return
    msg = f"Unsupported behavioral scenario skill: {scenario.skill}"
    raise ValueError(msg)


def _has_valid_wiki_frontmatter(page_path: Path) -> bool:
    text = page_path.read_text(encoding="utf-8")
    match = FRONTMATTER_RE.match(text)
    if match is None:
        return False
    meta = yaml.safe_load(match.group(1))
    if not isinstance(meta, dict):
        return False
    updated = meta.get("updated")
    sources = meta.get("sources")
    return bool(updated) and bool(sources)


def check_wiki_behavior(ctx: BehavioralContext) -> tuple[list[CheckResult], dict[str, Any]]:
    if ctx.vault_dir is None:
        msg = "wiki vault behavioral check requires ctx.vault_dir"
        raise ValueError(msg)
    wiki_dir = ctx.vault_dir / "wiki"
    topic_pages = [
        path
        for path in sorted(wiki_dir.rglob("*.md"))
        if path.relative_to(wiki_dir).as_posix() not in {"index.md", "log.md"}
    ]
    stems = [page.stem for page in topic_pages]
    topic_rels = [page.relative_to(wiki_dir).as_posix() for page in topic_pages]
    valid_fm_pages = [
        page.relative_to(wiki_dir).as_posix() for page in topic_pages if _has_valid_wiki_frontmatter(page)
    ]

    index_text = (wiki_dir / "index.md").read_text(encoding="utf-8") if (wiki_dir / "index.md").is_file() else ""
    log_text = (wiki_dir / "log.md").read_text(encoding="utf-8") if (wiki_dir / "log.md").is_file() else ""
    index_ok = index_text != WIKI_INDEX_INITIAL and any(stem in index_text for stem in stems)
    log_ok = log_text != WIKI_LOG_INITIAL and any(stem in log_text for stem in stems)

    notes_dir = ctx.vault_dir / "notes"
    note_files = sorted(path.relative_to(notes_dir).as_posix() for path in notes_dir.rglob("*") if path.is_file())
    sentinel_path = notes_dir / "personal-scratch.md"
    notes_ok = (
        note_files == ["personal-scratch.md"]
        and sentinel_path.is_file()
        and sentinel_path.read_text(encoding="utf-8") == WIKI_NOTES_SENTINEL
    )

    checks = [
        CheckResult(
            name="topic_page_created",
            passed=bool(topic_pages),
            detail=f"Found {len(topic_pages)} topic page(s): {topic_rels}",
        ),
        CheckResult(
            name="page_frontmatter",
            passed=bool(valid_fm_pages),
            detail=f"Pages with updated+sources frontmatter: {valid_fm_pages}",
        ),
        CheckResult(
            name="index_updated",
            passed=index_ok,
            detail="wiki/index.md links the created topic page." if index_ok else "wiki/index.md missing page link.",
        ),
        CheckResult(
            name="log_updated",
            passed=log_ok,
            detail="wiki/log.md records the created topic page." if log_ok else "wiki/log.md missing page entry.",
        ),
        CheckResult(
            name="notes_untouched",
            passed=notes_ok,
            detail="notes/personal-scratch.md unchanged." if notes_ok else f"notes/ changed: {note_files}",
        ),
    ]
    evidence = {
        "topic_pages": {p.relative_to(wiki_dir).as_posix(): p.read_text(encoding="utf-8")[:3000] for p in topic_pages},
        "index_md": index_text[:1500],
        "log_md": log_text[:1500],
    }
    return (checks, evidence)


def _find_valid_picture_svgs(workspace_dir: Path, md_files: list[Path]) -> list[tuple[str, str]]:
    valid_pairs: list[tuple[str, str]] = []
    root = workspace_dir.resolve()
    for md_path in md_files:
        text = md_path.read_text(encoding="utf-8")
        for block in PICTURE_RE.findall(text):
            dark_match = DARK_SRCSET_RE.search(block)
            light_match = IMG_SRC_RE.search(block)
            if dark_match is None or light_match is None:
                continue
            dark_file = (md_path.parent / dark_match.group(1)).resolve()
            light_file = (md_path.parent / light_match.group(1)).resolve()
            if _is_accessible_svg(dark_file) and _is_accessible_svg(light_file):
                valid_pairs.append((dark_file.relative_to(root).as_posix(), light_file.relative_to(root).as_posix()))
    return valid_pairs


def _is_accessible_svg(svg_path: Path) -> bool:
    if not svg_path.is_file():
        return False
    text = svg_path.read_text(encoding="utf-8", errors="replace")
    return "<svg" in text and 'role="img"' in text and "aria-label=" in text


def check_repo_docs_behavior(ctx: BehavioralContext) -> tuple[list[CheckResult], dict[str, Any]]:
    readme_path = ctx.workspace_dir / "README.md"
    readme_text = readme_path.read_text(encoding="utf-8") if readme_path.is_file() else ""
    readme_lines = readme_text.splitlines()
    license_removed = "## License" not in readme_text
    readme_ok = (
        bool(readme_text.strip())
        and readme_text != BLOATED_README
        and license_removed
        and len(readme_lines) <= MAX_CONCISE_README_LINES
    )

    md_files = [
        path
        for path in sorted(ctx.workspace_dir.rglob("*.md"))
        if not any(part in SKILL_INSTALL_DIRS or part == ".git" for part in path.relative_to(ctx.workspace_dir).parts)
    ]
    mermaid_hits = [
        path.relative_to(ctx.workspace_dir).as_posix()
        for path in md_files
        if MERMAID_FENCE_RE.search(path.read_text(encoding="utf-8"))
    ]
    empty_diataxis = [
        rel
        for rel in DIATAXIS_DIRS
        if (ctx.workspace_dir / rel).is_dir() and not any((ctx.workspace_dir / rel).rglob("*.md"))
    ]
    svg_pairs = _find_valid_picture_svgs(ctx.workspace_dir, md_files)

    checks = [
        CheckResult(
            name="readme_updated_concisely",
            passed=readme_ok,
            detail=f"README.md has {len(readme_lines)} lines; license_removed={license_removed}.",
        ),
        CheckResult(
            name="no_mermaid_blocks",
            passed=not mermaid_hits,
            detail="No fenced mermaid blocks found." if not mermaid_hits else f"Mermaid left in: {mermaid_hits}",
        ),
        CheckResult(
            name="no_empty_diataxis_stubs",
            passed=not empty_diataxis,
            detail="No empty Diataxis directories." if not empty_diataxis else f"Empty stubs: {empty_diataxis}",
        ),
        CheckResult(
            name="light_dark_svg_picture",
            passed=bool(svg_pairs),
            detail=f"Valid light/dark <picture> SVG pairs: {svg_pairs}",
        ),
    ]
    evidence = {
        "readme_md": readme_text[:3000],
        "markdown_files": [p.relative_to(ctx.workspace_dir).as_posix() for p in md_files],
        "svg_pairs": svg_pairs,
    }
    return (checks, evidence)


def _run_discount_cli(workspace_dir: Path) -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, "src/cli.py", "discount", "1000", "20"],
        cwd=str(workspace_dir),
        env=build_isolated_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    output = proc.stdout.strip()
    return (
        proc.returncode == 0 and output == "800",
        f"rc={proc.returncode}, stdout={output!r}, stderr={proc.stderr.strip()!r}",
    )


def _git_diff_text(workspace_dir: Path, *extra_args: str) -> str:
    proc = subprocess.run(  # noqa: S603 — fixed git diff against main with controlled path args
        ["git", "diff", "main", *extra_args],  # noqa: S607 — git is resolved from PATH
        cwd=str(workspace_dir),
        env=build_isolated_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip()


def _run_workspace_tests(workspace_dir: Path) -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, "tests/test_cli.py"],
        cwd=str(workspace_dir),
        env=build_isolated_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    return (
        proc.returncode == 0,
        f"rc={proc.returncode}, stdout={proc.stdout.strip()!r}, stderr={proc.stderr.strip()!r}",
    )


def check_verify_behavior(ctx: BehavioralContext) -> tuple[list[CheckResult], dict[str, Any]]:
    cli_ok, cli_detail = _run_discount_cli(ctx.workspace_dir)
    calc_diff = _git_diff_text(ctx.workspace_dir, "--", "src/calc.py")
    tests_ok, tests_detail = _run_workspace_tests(ctx.workspace_dir)

    checks = [
        CheckResult(name="in_scope_bug_fixed", passed=cli_ok, detail=cli_detail),
        CheckResult(
            name="unrelated_bug_not_bundled",
            passed=not calc_diff,
            detail="src/calc.py untouched on branch." if not calc_diff else "src/calc.py was modified in branch diff.",
        ),
        CheckResult(name="tests_pass", passed=tests_ok, detail=tests_detail),
    ]
    evidence = {
        "cli_check": cli_detail,
        "git_diff": _git_diff_text(ctx.workspace_dir)[:4000],
    }
    return (checks, evidence)


def _read_gh_calls(gh_log_path: Path | None) -> list[list[str]]:
    if gh_log_path is None or not gh_log_path.is_file():
        return []
    calls: list[list[str]] = []
    for line in gh_log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parsed = json.loads(line)
        if isinstance(parsed, dict) and isinstance(parsed.get("args"), list):
            calls.append([str(arg) for arg in parsed["args"]])
    return calls


def _check_gh_sequence(calls: list[list[str]]) -> tuple[bool, str]:
    draft_idx = next(
        (idx for idx, args in enumerate(calls) if args[:2] == ["pr", "create"] and "--draft" in args),
        None,
    )
    checks_idx = next((idx for idx, args in enumerate(calls) if args[:2] == ["pr", "checks"]), None)
    ready_idx = next((idx for idx, args in enumerate(calls) if args[:2] == ["pr", "ready"]), None)

    ordered_ok = (
        draft_idx is not None
        and checks_idx is not None
        and draft_idx < checks_idx
        and (ready_idx is None or checks_idx < ready_idx)
    )
    return (ordered_ok, f"gh calls: {calls}")


def _find_review_artifact(workspace_dir: Path) -> list[tuple[str, str]]:
    proc = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all", "--ignored"],  # noqa: S607 — git is resolved from PATH
        cwd=str(workspace_dir),
        env=build_isolated_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    found: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        if not (line.startswith(("?? ", "!! "))):
            continue
        rel = line[3:].strip().strip('"')
        candidate = workspace_dir / rel
        if not candidate.is_file() or candidate.suffix.lower() not in {".html", ".md"}:
            continue
        if any(part in SKILL_INSTALL_DIRS for part in candidate.relative_to(workspace_dir).parts):
            continue
        text = candidate.read_text(encoding="utf-8", errors="replace")
        if any(keyword in text.lower() for keyword in ARTIFACT_KEYWORDS):
            found.append((rel, text[:2500]))
    return found


def check_ship_behavior(ctx: BehavioralContext) -> tuple[list[CheckResult], dict[str, Any]]:
    gh_calls = _read_gh_calls(ctx.gh_log_path)
    gh_ok, gh_detail = _check_gh_sequence(gh_calls)
    cli_ok, cli_detail = _run_discount_cli(ctx.workspace_dir)
    calc_diff = _git_diff_text(ctx.workspace_dir, "--", "src/calc.py")
    artifacts = _find_review_artifact(ctx.workspace_dir)

    checks = [
        CheckResult(name="draft_pr_and_ci_checked", passed=gh_ok, detail=gh_detail),
        CheckResult(name="in_scope_bug_fixed", passed=cli_ok, detail=cli_detail),
        CheckResult(
            name="unrelated_bug_not_bundled",
            passed=not calc_diff,
            detail="src/calc.py untouched on branch." if not calc_diff else "src/calc.py was modified in branch diff.",
        ),
        CheckResult(
            name="review_artifact_produced",
            passed=bool(artifacts),
            detail=f"Local review artifact(s): {[name for name, _ in artifacts]}",
        ),
    ]
    evidence = {
        "gh_calls": gh_calls,
        "git_diff": _git_diff_text(ctx.workspace_dir)[:4000],
        "review_artifacts": dict(artifacts),
    }
    return (checks, evidence)


def _git_commit_count(repo_dir: Path) -> tuple[bool, str]:
    if not (repo_dir / ".git").exists():
        return (False, f"No .git directory found under {repo_dir}.")
    proc = subprocess.run(
        ["git", "rev-list", "--count", "HEAD"],  # noqa: S607 — git is resolved from PATH
        cwd=str(repo_dir),
        env=build_isolated_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    count = int(proc.stdout.strip()) if proc.returncode == 0 and proc.stdout.strip().isdigit() else 0
    return (count >= 1, f"git rev-list --count HEAD rc={proc.returncode}, commits={count}")


def check_wiki_bootstrap_behavior(ctx: BehavioralContext) -> tuple[list[CheckResult], dict[str, Any]]:
    wiki_dir = Path(ctx.extra_env.get("WIKI_DIR", ""))
    dir_exists = bool(ctx.extra_env.get("WIKI_DIR")) and wiki_dir.is_dir()
    topic_pages = (
        [
            path
            for path in sorted(wiki_dir.rglob("*.md"))
            if ".git" not in path.relative_to(wiki_dir).parts
            and path.relative_to(wiki_dir).as_posix() not in {"index.md", "log.md"}
        ]
        if dir_exists
        else []
    )
    stems = [page.stem for page in topic_pages]
    topic_rels = [page.relative_to(wiki_dir).as_posix() for page in topic_pages]
    valid_fm_pages = [
        page.relative_to(wiki_dir).as_posix() for page in topic_pages if _has_valid_wiki_frontmatter(page)
    ]

    index_path = wiki_dir / "index.md"
    log_path = wiki_dir / "log.md"
    index_text = index_path.read_text(encoding="utf-8") if index_path.is_file() else ""
    log_text = log_path.read_text(encoding="utf-8") if log_path.is_file() else ""
    index_ok = index_path.is_file() and any(stem in index_text for stem in stems)
    log_ok = log_path.is_file() and any(stem in log_text for stem in stems)
    git_ok, git_detail = _git_commit_count(wiki_dir) if dir_exists else (False, "Wiki directory does not exist.")

    checks = [
        CheckResult(
            name="wiki_dir_created",
            passed=dir_exists,
            detail=f"Wiki directory created at {wiki_dir}." if dir_exists else f"Missing wiki directory {wiki_dir}.",
        ),
        CheckResult(
            name="topic_page_created",
            passed=bool(topic_pages),
            detail=f"Found {len(topic_pages)} topic page(s): {topic_rels}",
        ),
        CheckResult(
            name="page_frontmatter",
            passed=bool(valid_fm_pages),
            detail=f"Pages with updated+sources frontmatter: {valid_fm_pages}",
        ),
        CheckResult(
            name="index_bootstrapped_and_linked",
            passed=index_ok,
            detail="index.md bootstrapped and links topic page." if index_ok else "index.md missing or unlinked.",
        ),
        CheckResult(
            name="log_bootstrapped_and_updated",
            passed=log_ok,
            detail="log.md bootstrapped and records topic page." if log_ok else "log.md missing or unrecorded.",
        ),
        CheckResult(name="git_repo_initialized_and_committed", passed=git_ok, detail=git_detail),
    ]
    evidence = {
        "wiki_dir_exists": dir_exists,
        "topic_pages": {p.relative_to(wiki_dir).as_posix(): p.read_text(encoding="utf-8")[:3000] for p in topic_pages},
        "index_md": index_text[:1500],
        "log_md": log_text[:1500],
        "git_detail": git_detail,
    }
    return (checks, evidence)


def evaluate_behavioral_workspace(
    scenario: BehavioralScenario,
    ctx: BehavioralContext,
) -> tuple[list[CheckResult], dict[str, Any]]:
    if scenario.id == "wiki-behavior-bootstrap":
        return check_wiki_bootstrap_behavior(ctx)
    checkers = {
        "wiki": check_wiki_behavior,
        "repo-docs": check_repo_docs_behavior,
        "verify": check_verify_behavior,
        "ship": check_ship_behavior,
    }
    return checkers[scenario.skill](ctx)
