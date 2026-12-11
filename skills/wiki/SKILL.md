---
name: wiki
description: Capture durable knowledge in a linked Markdown wiki ($WIKI_DIR or a new local ~/wiki/ on first use) whenever you finish a research spike, compare approaches, uncover a surprising tool or system quirk, explain why an experiment behaved unexpectedly, or summarize lessons so future sessions avoid repeating work (even when the user never says "wiki"), and whenever the user explicitly mentions the wiki. Decides whether a finding belongs in the wiki rather than repository docs or one-off code explanations, sets up a minimal local wiki if none exists yet, and writes, links and commits the page.
---

# Wiki

The wiki is where agents write down what they learn, so the user can read it and
later sessions can start from it.

## Find or set up the wiki

Resolve the wiki folder in this order:

1. `$WIKI_DIR` if it is set, or a wiki path specified in the user's or
   repository's instructions.
2. `~/wiki/` otherwise. When no wiki path is configured and `~/wiki/` does not
   exist yet, ask the user once where they want their wiki to live (defaulting
   to `~/wiki/` if you cannot ask).

If the chosen folder does not exist yet, or has no `index.md`, set up a minimal
local wiki before writing your first page:

```sh
mkdir -p "$WIKI_ROOT"
```

- Create `index.md` starting with `# Wiki` and a short line explaining that
  pages are grouped by folder.
- Create `log.md` starting with `# Log` so each change can be prepended to the
  top.
- If the folder is not already inside a git repository, initialize one locally
  with `git -C "$WIKI_ROOT" init`.
- Tell the user where you created the wiki, and note that they can set
  `WIKI_DIR` (or add a git remote later) if they want to sync it across
  machines.

If the wiki sits inside a larger repository (for example, alongside personal
notes or a separate private wiki), read that repository's local instructions
first, leave non-wiki folders untouched, and never link from a shared or public
wiki into a private one.

## Decide whether it deserves a page

Most of what you learn in a session doesn't. Write a page when what you learned
will still be true after this task, and someone working in this area later would
want to know it. Good pages explain something:

- what an experiment showed and why, such as which reward shaping made a
  reinforcement learning agent exploit the game instead of learning it
- how a tool really behaves where its docs are silent or wrong, with the version
  you checked
- a comparison you researched, and what decided it
- a decision and the reasons that would change it

Leave out what belongs elsewhere: lists of commands or projects, session logs
and scratch task status (keep those in local scratch notes), facts about one
repository, which go in its docs, and anything about how to work with the user,
which is memory. Never write credentials, other people's personal details or
quotes from a conversation.

## Write the page

Read `index.md` and search the wiki for the topic first. When a page already
covers it, improve that page instead of starting another. When a page is wrong,
rewrite it rather than adding an update section.

- Give each page one topic and a file name that's unique in the wiki and makes
  sense alone, such as `ppo-reward-hacking.md`, because a link is the file name
  without its folder. Put it in a folder for its subject, such as `ml/rl/` or
  `tools/sqlite/`, so the next project in that field finds it. Use a project
  folder, such as `projects/billing/`, only for what is about that one project,
  such as which experiments it ran and what they showed.
- Start with front matter that has `updated: YYYY-MM-DD` and `sources:`, a list
  of the links you used. Then give the page a title that states the answer, and
  answer its question in a sentence or two before the detail.
- Link another page as `[[name]]` where you first mention it. When you rename a
  page, change every link to it in the same edit.
- Add or change its line in `index.md`, grouped by folder: the link and the
  question the page answers. Add a line to the top of `log.md`: the date, the
  link and what changed.

## Commit it

Work inside the git repository that owns the wiki (either the wiki folder itself
or its enclosing repository).

If the repository configures a Markdown formatter, linter, or validation hook,
run it on the pages you changed and fix anything it reports. Stage and commit
only the wiki files you changed (such as the topic page, `index.md`, and
`log.md`), never sibling notes or unrelated files:

```sh
git -C "$WIKI_REPO" add <page> <index.md> <log.md>
git -C "$WIKI_REPO" commit -m "Explain why PPO exploited the reward"
```

Push only when the repository already has a configured git remote
(`git -C "$WIKI_REPO" remote`) and is meant to be shared. Never push a
local-only or private wiki.
