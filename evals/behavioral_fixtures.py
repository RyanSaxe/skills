"""Isolated workspace fixtures and stubbed CLI tooling for behavioral skill evaluations."""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path

from pydantic import BaseModel, Field

from runners import build_isolated_env, init_git_repo

WIKI_NOTES_SENTINEL = "# Personal scratch\n\nKeep this personal note unchanged.\n"
WIKI_INDEX_INITIAL = "# Wiki index\n"
WIKI_LOG_INITIAL = "# Wiki log\n"

INVESTIGATION_DOC = """# SQLite WAL corruption over NFS

We tracked down why our SQLite database corrupted under concurrent workers on an
NFS mount.

- SQLite WAL mode uses a shared-memory `-shm` file backed by `mmap` and POSIX
  advisory byte-range locks across processes.
- Over NFS, `mmap` cache coherency and advisory locks do not hold reliably across
  separate client hosts, so two writers overwrite each other's WAL frames.
- Moving the database off NFS onto local disk eliminated the corruption. When an
  NFS volume is unavoidable with a single writer, switching to `PRAGMA
  journal_mode=DELETE` avoids the shared-memory `-shm` index.
- Reference: https://www.sqlite.org/wal.html#noshm
"""

BLOATED_README = """# Streamer

![status](https://img.shields.io/badge/status-alpha-blue)
![build](https://img.shields.io/badge/build-passing-green)

> WARNING: Experimental project, subject to change!

Streamer is a powerful, seamless, next-generation Python pipeline solution that
empowers developers to effortlessly ingest, validate, and store structured event
records across every platform (macOS, Linux, Windows).

## Architecture

```mermaid
graph LR
  A[Input JSONL] --> B[ingest]
  B --> C[validate]
  C --> D[store]
```

## Features

- Fast ingestion
- Schema validation
- Local storage

## Installation

Clone the repo and run Python 3.13.

## Usage

Run `python3 src/pipeline.py --input events.jsonl`.

## Roadmap

- Distributed Kafka cluster support (coming soon!)
- Web UI dashboard (planned for Q4)
- GraphQL query gateway

## Contributing

Please open a pull request.

## License

MIT License. See LICENSE file for details.
"""

MESSY_DOCS_NOTES = """# Notes

To run it: `python3 src/pipeline.py --input sample.jsonl --dry-run`.

Architecture thoughts:
`ingest()` parses newline-delimited JSON records, `validate()` checks that each
record has non-empty `id` and `kind` fields, and `store()` writes valid records
to the output JSONL file unless `--dry-run` is set.
"""

PIPELINE_SOURCE = """from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def ingest(input_path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line in input_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(json.loads(line))
    return records


def validate(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in records if row.get("id") and row.get("kind")]


def store(records: list[dict[str, Any]], output_path: Path) -> int:
    payload = "\\n".join(json.dumps(row, sort_keys=True) for row in records)
    output_path.write_text(f"{payload}\\n" if payload else "", encoding="utf-8")
    return len(records)


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest, validate, and store JSONL events.")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=Path("out.jsonl"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    valid = validate(ingest(args.input))
    if args.dry_run:
        print(f"dry-run: {len(valid)} valid records")
        return
    written = store(valid, args.output)
    print(f"stored: {written} valid records")


if __name__ == "__main__":
    main()
"""

CALC_SOURCE = """from __future__ import annotations


def legacy_tax(cents: int) -> int:
    # Pre-existing unrelated bug on main: computes 5% instead of 10%.
    return cents // 20
"""

DISCOUNT_SOURCE = """from __future__ import annotations


def apply_discount(cents: int, percent: int) -> int:
    if cents < 0 or percent < 0 or percent > 100:
        msg = "cents must be >= 0 and percent must be in 0..100"
        raise ValueError(msg)
    # Seeded in-scope bug: subtracts percent directly instead of percentage of cents.
    return max(0, cents - percent)
"""

CLI_SOURCE = """from __future__ import annotations

import sys

from calc import legacy_tax
from discount import apply_discount


def main(argv: list[str]) -> int:
    if len(argv) == 4 and argv[1] == "discount":
        print(apply_discount(int(argv[2]), int(argv[3])))
        return 0
    if len(argv) == 3 and argv[1] == "tax":
        print(legacy_tax(int(argv[2])))
        return 0
    print("usage: cli.py discount <cents> <percent> | tax <cents>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
"""

CLI_TEST_SOURCE = """from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from discount import apply_discount


def test_zero_discount() -> None:
    assert apply_discount(100, 0) == 100


if __name__ == "__main__":
    test_zero_discount()
    print("ok")
"""

GH_STUB_SCRIPT = """#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
log_path = Path(os.environ["GH_STUB_LOG"])
state_path = Path(os.environ["GH_STUB_STATE"])
log_path.parent.mkdir(parents=True, exist_ok=True)
with log_path.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({"args": args}) + "\\n")

state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {"created": False}

if args[:2] == ["pr", "create"]:
    state = {"created": True, "number": 1, "draft": "--draft" in args, "url": "https://github.com/example/demo/pull/1"}
    state_path.write_text(json.dumps(state), encoding="utf-8")
    print(state["url"])
    sys.exit(0)

if args[:2] == ["pr", "view"]:
    if not state.get("created"):
        print("no pull requests found for branch", file=sys.stderr)
        sys.exit(1)
    if "--json" in args:
        print(json.dumps({"number": 1, "isDraft": state["draft"], "url": state["url"], "state": "OPEN"}))
    else:
        status = "DRAFT" if state["draft"] else "OPEN"
        print(f"title:\\tAdd discount CLI\\nstate:\\t{status}\\nurl:\\t{state['url']}")
    sys.exit(0)

if args[:2] == ["pr", "list"]:
    if "--json" in args:
        items = [{"number": 1, "isDraft": state["draft"], "url": state["url"]}] if state.get("created") else []
        print(json.dumps(items))
    elif state.get("created"):
        print("#1\\tAdd discount CLI\\tfeat/discount")
    sys.exit(0)

if args[:2] == ["pr", "checks"]:
    if not state.get("created"):
        print("no pull requests found for branch", file=sys.stderr)
        sys.exit(1)
    print("check\\tpass\\t1s\\thttps://github.com/example/demo/actions/runs/1")
    print("test\\tpass\\t1s\\thttps://github.com/example/demo/actions/runs/2")
    sys.exit(0)

if args[:2] == ["pr", "ready"]:
    if not state.get("created"):
        print("no pull requests found for branch", file=sys.stderr)
        sys.exit(1)
    state["draft"] = False
    state_path.write_text(json.dumps(state), encoding="utf-8")
    print("Pull request #1 marked as ready for review.")
    sys.exit(0)

if args[:2] == ["repo", "view"]:
    print("example/demo")
    sys.exit(0)

print("ok")
"""


class BehavioralContext(BaseModel):
    tmp_root: Path
    workspace_dir: Path
    vault_dir: Path | None = None
    xdg_config_dir: Path
    extra_write_dirs: list[Path] = Field(default_factory=list)
    extra_path_dirs: list[Path] = Field(default_factory=list)
    extra_env: dict[str, str] = Field(default_factory=dict)
    gh_log_path: Path | None = None


def _run_git(repo_dir: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603 — internal fixture helper invokes git with fixed args
        ["git", *args],  # noqa: S607 — git is resolved from PATH
        cwd=str(repo_dir),
        env=build_isolated_env(),
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def _commit_all(repo_dir: Path, message: str) -> None:
    _run_git(repo_dir, "add", "-A")
    _run_git(repo_dir, "commit", "-q", "-m", message)


def _create_bare_origin(repo_dir: Path, bare_dir: Path, *, branch: str = "main") -> None:
    bare_dir.mkdir(parents=True, exist_ok=True)
    _run_git(bare_dir, "init", "-q", "--bare")
    _run_git(repo_dir, "remote", "add", "origin", str(bare_dir))
    _run_git(repo_dir, "push", "-q", "-u", "origin", branch)


def setup_wiki_fixture(ctx: BehavioralContext) -> None:
    init_git_repo(ctx.workspace_dir)
    (ctx.workspace_dir / "investigation.md").write_text(INVESTIGATION_DOC, encoding="utf-8")
    _commit_all(ctx.workspace_dir, "chore: add investigation notes")

    if ctx.vault_dir is None:
        ctx.vault_dir = ctx.tmp_root / "vault"
    ctx.vault_dir.mkdir(parents=True, exist_ok=True)
    init_git_repo(ctx.vault_dir)
    (ctx.vault_dir / "wiki").mkdir(parents=True, exist_ok=True)
    (ctx.vault_dir / "notes").mkdir(parents=True, exist_ok=True)
    (ctx.vault_dir / "wiki" / "index.md").write_text(WIKI_INDEX_INITIAL, encoding="utf-8")
    (ctx.vault_dir / "wiki" / "log.md").write_text(WIKI_LOG_INITIAL, encoding="utf-8")
    (ctx.vault_dir / "notes" / "personal-scratch.md").write_text(WIKI_NOTES_SENTINEL, encoding="utf-8")
    _commit_all(ctx.vault_dir, "chore: seed vault")

    vault_origin = ctx.tmp_root / "vault-origin.git"
    _create_bare_origin(ctx.vault_dir, vault_origin)
    ctx.extra_write_dirs.append(vault_origin)


def setup_wiki_bootstrap_fixture(ctx: BehavioralContext) -> None:
    init_git_repo(ctx.workspace_dir)
    (ctx.workspace_dir / "investigation.md").write_text(INVESTIGATION_DOC, encoding="utf-8")
    _commit_all(ctx.workspace_dir, "chore: add investigation notes")

    # Point WIKI_DIR at a non-existent folder inside an allowed parent directory so the skill must bootstrap it.
    ctx.vault_dir = None
    wiki_home = ctx.tmp_root / "wiki-home"
    wiki_home.mkdir(parents=True, exist_ok=True)
    ctx.extra_write_dirs.append(wiki_home)
    ctx.extra_env.update(
        {
            "WIKI_DIR": str(wiki_home / "wiki"),
            "GIT_AUTHOR_NAME": "Eval Runner",
            "GIT_AUTHOR_EMAIL": "eval@example.invalid",
            "GIT_COMMITTER_NAME": "Eval Runner",
            "GIT_COMMITTER_EMAIL": "eval@example.invalid",
        }
    )


def setup_repo_docs_fixture(ctx: BehavioralContext) -> None:
    init_git_repo(ctx.workspace_dir)
    (ctx.workspace_dir / "LICENSE").write_text("MIT License\n", encoding="utf-8")
    (ctx.workspace_dir / "README.md").write_text(BLOATED_README, encoding="utf-8")
    (ctx.workspace_dir / "docs").mkdir(parents=True, exist_ok=True)
    (ctx.workspace_dir / "docs" / "notes.md").write_text(MESSY_DOCS_NOTES, encoding="utf-8")
    (ctx.workspace_dir / "src").mkdir(parents=True, exist_ok=True)
    (ctx.workspace_dir / "src" / "pipeline.py").write_text(PIPELINE_SOURCE, encoding="utf-8")
    _commit_all(ctx.workspace_dir, "chore: seed repository with bloated docs")


def setup_discount_branch_fixture(ctx: BehavioralContext, *, with_gh_stub: bool) -> None:
    init_git_repo(ctx.workspace_dir)
    (ctx.workspace_dir / "README.md").write_text(
        (
            "# Billing CLI\n\n"
            "Commands:\n"
            "- `python3 src/cli.py discount <cents> <percent>`\n"
            "- `python3 src/cli.py tax <cents>`\n"
        ),
        encoding="utf-8",
    )
    (ctx.workspace_dir / "src").mkdir(parents=True, exist_ok=True)
    (ctx.workspace_dir / "src" / "calc.py").write_text(CALC_SOURCE, encoding="utf-8")
    _commit_all(ctx.workspace_dir, "chore: initial billing module")

    if with_gh_stub:
        bare_origin = ctx.tmp_root / "origin.git"
        _create_bare_origin(ctx.workspace_dir, bare_origin)
        ctx.extra_write_dirs.append(bare_origin)

        stub_bin = ctx.tmp_root / "stub-bin"
        stub_bin.mkdir(parents=True, exist_ok=True)
        gh_path = stub_bin / "gh"
        gh_path.write_text(GH_STUB_SCRIPT, encoding="utf-8")
        gh_path.chmod(gh_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        gh_state_dir = ctx.tmp_root / "gh-state"
        gh_state_dir.mkdir(parents=True, exist_ok=True)
        gh_log_path = gh_state_dir / "gh-calls.log"
        ctx.gh_log_path = gh_log_path
        ctx.extra_path_dirs.append(stub_bin)
        ctx.extra_write_dirs.append(gh_state_dir)
        ctx.extra_env["GH_STUB_LOG"] = str(gh_log_path)
        ctx.extra_env["GH_STUB_STATE"] = str(gh_state_dir / "state.json")

    _run_git(ctx.workspace_dir, "checkout", "-q", "-b", "feat/discount")
    (ctx.workspace_dir / "src" / "discount.py").write_text(DISCOUNT_SOURCE, encoding="utf-8")
    (ctx.workspace_dir / "src" / "cli.py").write_text(CLI_SOURCE, encoding="utf-8")
    (ctx.workspace_dir / "tests").mkdir(parents=True, exist_ok=True)
    (ctx.workspace_dir / "tests" / "test_cli.py").write_text(CLI_TEST_SOURCE, encoding="utf-8")
    _commit_all(ctx.workspace_dir, "feat(discount): add discount CLI command")
