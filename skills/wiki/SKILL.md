---
name: wiki
description: Capture durable knowledge in the linked Markdown wiki ($WIKI_DIR, $VAULT_DIR/wiki/, or a new local ~/wiki/ on first use) whenever you finish a research spike, compare approaches, uncover a surprising tool or system quirk, explain why an experiment behaved unexpectedly, or summarize lessons so future sessions avoid repeating work (even when the user never says "wiki"), and whenever the user explicitly mentions the wiki. Decides whether a finding belongs in the wiki rather than repository docs or one-off code explanations, sets up a minimal local wiki if none exists yet, and writes, links and commits the page.
---

# Wiki

The wiki is where agents write down what they learn, so the user can read it and
later sessions can start from it.

## Find or set up the wiki

Resolve the wiki folder in this order:

1. `$WIKI_DIR` if it is set.
2. `$VAULT_DIR/wiki/` if `$VAULT_DIR` is set.
3. `~/wiki/` otherwise. When neither environment variable is set and `~/wiki/`
   does not exist yet, ask the user once where they want their wiki to live
   (defaulting to `~/wiki/` if you cannot ask).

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

When the wiki lives inside a vault (`$VAULT_DIR/wiki/`), the user's own notes
may sit beside it in `$VAULT_DIR/notes/` (and on a computer with a private
space, `$VAULT_DIR/private/notes/`). Read them when they help, and never change
them.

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
  `tools/rex/`, so the next project in that field finds it. Use a project
  folder, such as `projects/jace/`, only for what is about that one project,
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

Work inside the git repository that owns the wiki (either `$VAULT_DIR` or the
wiki folder itself).

If the repository has a `.rumdl.toml`, format each page you changed with the
command its check expects:

```sh
uvx rumdl@0.3.2 fmt --config .rumdl.toml wiki/ml/rl/ppo-reward-hacking.md
```

`.rumdl.toml` wraps prose at 80 columns and enforces Markdown lint rules;
passing `--config` ensures it is found even inside a nested repository such as
`private/`.

Stage and commit only the wiki paths you changed (such as `<page>`, `index.md`,
and `log.md`, prefixed with `wiki/` when the repository root is `$VAULT_DIR`),
never the user's notes:

```sh
git -C "$WIKI_REPO" add <page> index.md log.md
git -C "$WIKI_REPO" commit -m "Explain why PPO exploited the reward"
```

If the repository has a commit hook or `bin/check.py` (which checks for
duplicate page names, broken links, or missing `index.md` entries), fix anything
it reports and commit again. Push only when the repository already has a
configured git remote (`git -C "$WIKI_REPO" remote`):

```sh
git -C "$WIKI_REPO" push
```

## The private wiki

A computer may also have `$VAULT_DIR/private/wiki/`, which has its own git
repository and is never pushed. On such a computer, put a page in the shared
wiki only when every fact on it comes from a public source you cite, and
everything else in the private one. Commit private pages there, without pushing.
Never link from the shared wiki into the private one, because the link would
publish the private page's name.
