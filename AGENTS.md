# Working on skills

This repository holds portable agent skills under `skills/` and an Inspect AI
trigger evaluation suite under `evals/`.

## Layout

- `skills/<name>/SKILL.md`: portable skill definitions. Each skill directory is
  self-contained and must not depend on private or host-specific dotfiles tools.
- `evals/`: Python 3.13 Inspect AI trigger eval harness (`tasks.py`,
  `runners.py`, `scenarios.json`) and offline unit tests (`evals/tests/`).

## Rules

- Keep every skill portable and self-contained. When adding or editing a skill's
  trigger description, add or update matching positive and negative cases in
  `evals/scenarios.json`.
- Keep eval runs isolated from real state: install skills into a throwaway
  temporary workspace, run under macOS Seatbelt when available, and override
  `VAULT_DIR` to an isolated path inside the temporary directory.
- Changes land on `main` via pull requests.
- Follow Conventional Commits (for example `feat(skills): add verify-pr`).
- Ask before adding a new dependency.
- Do not add backwards-compatibility shims before a first release.

## Checks

Run hooks from the repository root and unit tests from `evals/`:

```sh
prek run --all-files
cd evals && uv run pytest -v
cd evals && uv run inspect list tasks tasks.py
```

Run a live trigger smoke eval against a local CLI harness (`claude`, `codex`, or
`agy`) with:

```sh
cd evals
uv run inspect eval tasks.py@skill_triggers \
  --model mockllm/model \
  -T runner=claude \
  -T scenario=verify-pr-pos-draft-ready
```
