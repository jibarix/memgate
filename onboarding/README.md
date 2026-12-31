# memgate onboarding

Tools for taking stock of the memories you already have before (or after) turning memgate on. Three
parts, each usable on its own:

1. **Workspace analysis** (this folder): reads one workspace (a folder of repositories), finds the
   asks that recur across its repositories, checks which ones your rules already cover, and drafts
   suggestion cards for wider rules. It changes no file outside its output folder; the
   `../skills/wider-rules` skill drafts rules from the cards and writes only the lines you answer yes to.
2. **Memory cleanup per repository** (`../skills/memory-sort`, `../skills/memory-optimizer`): two agent
   skills that move each of a project's memories to where it belongs and show that no instruction was
   lost. Nothing is written until you approve the drafts.
3. **Upkeep**: messages that change or end a saved rule reach it, through follow-ups. See `UPKEEP.md`.

## Workspace analysis

Python 3.12 or later, no extra packages. The model steps call Claude Code's `claude -p` (see Known
issues). Run from this folder; `OUT` is any new folder.

```
python -I -B meta_memory.py WORKSPACE OUT [--exclude REPO ...]   # inventory: every memory, no model
python -I -B asks.py WORKSPACE OUT/asks.json [--exclude REPO ...] # your typed messages with memory signals, no model
python -I -B group.py OUT OUT/asks.json                          # themes (model step: see below)
python -I -B dims.py OUT                                         # coverage and model-matched pairs (model step)
python -I -B suggest.py OUT                                      # suggestion cards, no model
python -I -B matrix.py OUT                                       # theme x repository map (map-4d.html)
python -I -B excerpt.py OUT REPO OUT/REPO.md                      # one repository's part, for memory-sort
```

**Snapshots** (what the memories said at a date). `meta_memory.py` keeps one inventory and cuts each
body short, so after a cleanup the earlier text is gone. `snapshot.py` saves each memory file's full
text (MEMORY.md, an auto-memory file and its memgate copy, a record and its earlier or retired copies, each
kept; not memgate's INDEX.md, which is rebuilt from the records) in a dated file, only when the memories or
what could be read changed since the last one, and compares two of a workspace:

```
python -I -B snapshot.py WORKSPACE SNAPS [--exclude REPO ...]   # save one into the folder SNAPS
python -I -B snapshot.py --compare SNAPS [FROM [TO]]            # added, removed, changed, with the text diff
```

FROM and TO are dates (the last snapshot on or before that day) or snapshot file names; by default the
two latest. A memgate record that likely moved in its store (same key: held, retired) shows as one change; one whose repository or
store folder or file wasn't read in one of the two is listed apart, not as removed or added.
Take one before and after a cleanup, or whenever you want a point to compare against; nothing
takes them for you.

**What it reads.** The workspace folder and each folder directly inside it are the repositories. For
each, it reads its old auto-memory files, its memgate store (active, held and retired records) and its
Claude Code transcripts, matched by the folder each session ran in. Anything it can't place is listed
under "Left out" in the report with the reason: excluded repositories, links that lead outside the
workspace, session folders whose project is gone, a repository's memgate store when the repository
is a git worktree or sits inside another git repository (that store belongs to the other
repository), and repositories with a custom `autoMemoryDirectory` (not read). Messages from
subagents, and transcripts that started in another folder, are skipped. To decide which workspace a session folder belongs to, it reads the
first lines of transcripts in folders whose name starts with the workspace's; nothing from those lines
is kept.

**What leaves the machine.** Only `group.py` and `dims.py` send anything, and neither sends on the
first run. Each writes `OUT/payload-group.md` or `OUT/payload-dims.md` (provider, model, number of
calls, and every piece of your material it would send, verbatim), prints a cost estimate from that
step's last run in `OUT` and a hash, and stops. To leave items out, rerun with `--drop ID,ID` (ids are
the first field of an item line, such as `m12` or `a40`) or `dims.py --skip-repo REPO`: that writes a
new payload and a new hash; read it, then rerun with the same options and `--send HASH`. An id or
repository that matches nothing is refused, and so is a hash that doesn't match the current payload.

**Reading the results.** `dims.md` lists themes by how many repositories they appear in, and whether
the global rules and each repository's own files cover them (a model's judgement on the files named).
"Model-matched pairs" are a memory and a later message that a model judged to make the same ask; the
memory's date basis is shown, and a pair doesn't show the earlier session had the memory loaded.
`suggestions.md` has one card per theme seen in more than one repository: the separate asks under it,
each with where and when you said it, what the rules already say, and what's missing. Coverage is
judged on a theme's first 8 asks, so a card judged "full" is still shown, with how many asks that was. You pick a sentence, word it and choose where it goes; the tool writes no rule. The `wider-rules` skill
drafts each missing rule with its place and writes only the lines you answer yes to.

## Memory cleanup per repository

In Claude Code, the settings box switches the memory skills on in that project only, as a plugin that
loads from memgate's folder, so updates reach it ([INSTALL.md](../INSTALL.md#install-the-memory-skills);
other clients: ask your agent to install them there). Then ask a session in the project to clean up its memories. The skills don't
assume a client or model: the sort and drafts run on the client's cheaper model, the review on its
strongest; where the client can't start agents, the session does each step in turn. memgate's hook
and guard are Claude Code hooks: in another client (Codex, Gemini) a session can read the files the
cleanup writes, but memgate's check at session start and its guard don't run there.

## Tests

```
python -I -B tests/test_workspace.py   # workspace boundary: siblings, exclusions, links, expired folders
python -I -B tests/test_gate.py        # nothing sent without --send; changed payload refused; cards
```

Both build a throwaway workspace and use a fake model: no model calls and none of your data.

## Known issues

See `KNOWN-ISSUES.md`.
