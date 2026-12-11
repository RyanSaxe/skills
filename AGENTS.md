# Working on skills

This repository ships portable agent skills that work across agent harnesses
without host-specific tooling, backed by Inspect AI trigger and behavioral
evaluations.

## Vision and non-goals

Every skill should transfer cleanly to any user's machine and trigger reliably
from natural requests, not only when a prompt names the skill.

- Never reference host-specific paths, private tools, or dotfiles conventions
  inside a skill.
- Never ship a skill or change its frontmatter description without matching
  trigger and behavioral evaluation coverage.
- Never weaken isolation or stub out real CLI execution in live evals. Unit
  tests cover harness parsing and scoring logic offline; live evals exercise
  real local CLIs.
- Do not add backwards-compatibility shims before a first release.

## Eval architecture and invariants

The evaluation harness runs real local CLIs (`claude`, `codex`, `agy`) through
Inspect AI tasks while keeping every run hermetically isolated from the host:

- **Workspace isolation:** each sample runs inside a fresh temporary directory
  with its own local `.git` repository so CLIs stop walking upward for parent
  skills or configs. Skills are installed into `.claude/skills/`,
  `.agents/skills/`, and `.github/skills/`.
- **Environment and sandbox isolation:** runs strip `GIT_DIR`, `GIT_WORK_TREE`,
  `GIT_INDEX_FILE`, `CLAUDECODE`, `VAULT_DIR`, and `WIKI_DIR`, redirect
  `WIKI_DIR` into the temporary directory, prepend temporary stub binaries (such
  as fake `gh`) only for that run, and wrap execution in a macOS Seatbelt
  profile that denies writes outside the temporary workspace and CLI state
  paths.
- **Trigger boundary discipline:** every skill needs positive scenarios
  (including natural implicit prompts that omit the skill's name) and negative
  near-miss scenarios that verify sharp boundaries between sibling skills.
- **Hybrid behavioral scoring:** behavioral evals score every run with
  deterministic structural checks on workspace files, git diffs, and stub logs,
  combined with an optional LLM-as-a-judge rubric scorer. When `judge_model` is
  unset or `mockllm/model`, the scorer returns the deterministic score and
  records an explicit metadata note rather than faking a judge verdict.

## Workflow and rules

- Changes land on `main` via pull requests.
- Follow Conventional Commits (for example
  `feat(skills): split verify and ship`).
- Ask before adding a new dependency.
- After changing a skill's frontmatter description, run live trigger evals
  against at least one local CLI and confirm accuracy before pushing.

## Checks

Run hooks from the repository root and tests from `evals/`:

```sh
prek run --all-files
cd evals && uv run pytest -v
cd evals && uv run inspect list tasks tasks.py
```

Run live trigger and behavioral smoke evals against a local CLI harness:

```sh
cd evals
uv run inspect eval tasks.py@skill_triggers \
  --model mockllm/model \
  -T runner=claude \
  -T skill=ship
uv run inspect eval tasks.py@wiki_behavior \
  --model mockllm/model \
  -T runner=claude
```
