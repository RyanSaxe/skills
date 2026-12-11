# skills

Portable agent skills for verifying changes through real usage, shipping
branches to merge-ready pull requests, writing repository documentation, and
maintaining a linked Markdown wiki. Each skill lives in `skills/<name>/SKILL.md`
with no external runtime dependencies and is backed by an Inspect AI trigger and
behavioral evaluation suite.

## Skills

| Skill | Purpose |
| --- | --- |
| [`verify`](skills/verify/SKILL.md) | Exercise local changes, a prototype, or a draft PR through independent simulated users or multiple agent CLIs, triage bugs vs UX/DX feedback, fix in-scope root causes, and pass subtractive diff and security gates. |
| [`ship`](skills/ship/SKILL.md) | Take finished branch work to a merge-ready PR: organize commits, open a draft PR, get CI green, run `verify`, produce a local review artifact, and mark the PR ready when clear. |
| [`repo-docs`](skills/repo-docs/SKILL.md) | Write, reorganize, or audit a repository's `README.md`, Diátaxis `docs/` tree, architecture docs, and light/dark SVG diagrams. |
| [`wiki`](skills/wiki/SKILL.md) | Decide whether something learned during a session deserves a wiki page, bootstrap a minimal local wiki if none exists yet (`$WIKI_DIR`, `$VAULT_DIR/wiki/`, or `~/wiki/`), and write, link, and commit the page cleanly. |

## Install

Install with the Agent Skills CLI:

```sh
npx skills add RyanSaxe/skills
```

Or add the repository as a Nix flake input (`flake = false`) and link `skills/`
into your agent harness config:

```nix
{
  inputs.ryan-skills = {
    url = "github:RyanSaxe/skills";
    flake = false;
  };
}
```

## Evaluations

`evals/` contains an [Inspect AI](https://inspect.aisi.org.uk/) suite with two
layers across local agent CLIs (`claude`, `codex`, `agy`):

- **Trigger evals:** verify positive recall (including implicit prompts that do
  not name the skill) and negative boundaries.
- **Behavioral evals:** run each skill end to end in an isolated workspace and
  score outputs with deterministic structural checks plus an optional
  LLM-as-a-judge rubric.

Sync the Python 3.13 environment and run the offline unit tests:

```sh
cd evals
uv sync --python 3.13
uv run pytest -v
```

List the Inspect AI tasks and run a live trigger or behavioral eval (passing
`--model mockllm/model` so Inspect delegates agent execution to the local CLI):

```sh
cd evals
uv run inspect list tasks tasks.py
uv run inspect eval tasks.py@skill_triggers \
  --model mockllm/model \
  -T runner=claude
uv run inspect eval tasks.py@wiki_behavior \
  --model mockllm/model \
  -T runner=claude
```

Filter triggers with `-T skill=ship` or `-T scenario=ship-pos-wrap-up`, and add
`-T judge_model=anthropic/claude-sonnet-4-5` to enable the LLM judge alongside
deterministic checks on behavioral tasks.
