---
name: ship
description: "Take finished work on a branch all the way to a merge-ready pull request: clean up commits, open a draft PR (if none exists) and get CI green, run the verify inner loop for unbiased usage exploration and root-cause fixes, produce a local review artifact with verdict and callouts, and mark the PR ready when clear. Trigger when the user asks to ship, finish, wrap up, land, or get their branch or draft PR ready to merge. Do not trigger for read-only reviews of someone else's PR or local-only QA before opening a PR."
---

# Ship

Take finished work on a branch from local edits to a merge-ready pull request.
This skill owns the outer shipping workflow: clean commits, a green draft PR,
real-usage verification via `verify`, a local review artifact for the final
human merge call, and marking the PR ready when nothing blocks merge.

Do not run open-ended agent code review against the diff. Use `verify` for real
usage exploration and constrained subtractive gates instead.

## 1. Prepare clean commits and a green draft PR

1. Inspect the branch diff against the base branch and confirm the repository's
   own local checks (formatters, linters, type checks and tests) pass.
2. Organize uncommitted or messy work into coherent commits that follow the
   repository's commit convention. Keep unrelated edits out of the branch.
3. Push the branch and check whether a pull request already exists. If no PR
   exists yet, open a **draft** pull request with a clear summary of what
   changed and why.
4. Wait for every required CI check on the draft PR to finish. If CI is red, fix
   the failure cleanly on the branch, push and wait for green before moving to
   step 2.

## 2. Run the `verify` inner loop

Run the `verify` skill against the green draft PR branch so independent
explorers exercise the real product from scratch, confirm fixes at their root
cause and keep unrelated pre-existing bugs out of the branch diff.

If `verify` is not installed in the current environment, run the same inner loop
directly:

1. Spin up independent explorers against the draft PR branch without telling
   them what changed or what bugs you suspect. Use simulated users for
   human-facing products and multiple installed agentic CLIs for agent-facing
   products.
2. Separate findings into **bugs and issues** (default: implement in-scope root
   causes, split small clear pre-existing bugs into separate upstream draft PRs,
   never ignore a reproducible bug) and **UX/DX feedback** (default: ask
   non-blockingly).
3. Track decisions in a loop ledger shared with subtractive review (never shown
   to explorers).
4. After each round of fixes, confirm draft PR CI is green, pass a constrained
   subtractive diff review (bloat/churn and cited convention violations only)
   and an exploit-backed security check when crossing trust boundaries, then
   re-run fresh explorers until clean.

Confirm draft PR CI is green again after any commits landed during verification.

## 3. Produce the local review artifact

If a dedicated `review-artifact` skill is available, use it to produce the
artifact. Otherwise, render a local review artifact in an available local
browser viewer, falling back to a self-contained local HTML or Markdown file in
a gitignored directory or OS temp path (such as `$TMPDIR`) so private and work
code never leaves localhost and never dirties the repository. Include:

- **Merge readiness verdict:** a clear top-of-page verdict stating whether the
  PR is ready to merge or needs human attention.
- **Mental model summary:** what changed, why this approach was chosen and what
  the final verification round exercised.
- **Required callouts:** every high-risk change, every deviation from prior
  alignment or specs, any blocking open questions from triage, and links to any
  upstream draft PRs spawned for pre-existing bugs (highlighting any blocking
  dependency).
- **Optional UX/DX asks and triage digest:** unanswered optional UX/DX
  suggestions plus a collapsed summary of explorers run, fixes landed and items
  ignored.

## 4. Mark ready and hand back

- If there are no required callouts, no blocking open questions and all CI
  checks are green, mark the draft pull request ready for review (`gh pr ready`)
  and report that it is clear to merge, including the path or URL of the local
  review artifact.
- If any required callout or blocking question remains, leave the PR in draft
  status and highlight the exact decisions needed in your handoff.
