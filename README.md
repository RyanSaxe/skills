# skills

Portable agent skills for verifying pull requests before merge, writing
repository documentation, and maintaining a linked Markdown wiki. Each skill
lives in `skills/<name>/SKILL.md` with no external runtime dependencies and is
backed by an Inspect AI trigger evaluation suite.

## Skills

| Skill | Purpose |
| --- | --- |
| [`verify-pr`](skills/verify-pr/SKILL.md) | Exercise a draft PR like a real user or across agent CLIs, fix confirmed bugs without bloating the diff, and produce a local review artifact. |
| [`repo-docs`](skills/repo-docs/SKILL.md) | Write, reorganize, or audit a repository's `README.md`, Diátaxis `docs/` tree, architecture docs, and light/dark SVG diagrams. |
| [`wiki`](skills/wiki/SKILL.md) | Decide whether something learned during a session deserves a wiki page, write and link it in `$VAULT_DIR/wiki/`, and commit it cleanly. |

## Install

Install with the Agent Skills CLI:

```sh
npx skills add RyanSaxe/skills
```

Or add the repository as a Nix flake input (`flake = false`) and link the
`skills/` directory into your agent harness config:

```nix
{
  inputs.ryan-skills = {
    url = "github:RyanSaxe/skills";
    flake = false;
  };
}
```

## Trigger evaluations

`evals/` contains an [Inspect AI](https://inspect.aisi.org.uk/) suite that tests
positive and negative trigger boundaries for every skill across local agent CLIs
(`claude`, `codex`, `agy`).

Sync the Python 3.13 environment and run the offline unit tests:

```sh
cd evals
uv sync --python 3.13
uv run pytest -v
```

List the Inspect AI tasks and run a live trigger eval against a local CLI
harness (using `--model mockllm/model` so Inspect delegates generation to the
local CLI):

```sh
cd evals
uv run inspect list tasks tasks.py
uv run inspect eval tasks.py@skill_triggers \
  --model mockllm/model \
  -T runner=claude
```

Filter to a single skill or scenario with `-T skill=verify-pr` or
`-T scenario=verify-pr-pos-draft-ready`.
