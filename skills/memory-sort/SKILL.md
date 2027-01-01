---
name: memory-sort
description: First half of a memory cleanup. Read every saved memory of a project, split each into its instructions, and decide where each one goes, in a ledger that the memory-optimizer skill drafts from. Use when memory-optimizer asks for the sort. Writes only the ledger.
---

# Memory sort

Output: one ledger file in scratch; change nothing else. Losses start here: an
instruction missing from the ledger can't be put back later.

## 1. Gather and map
- Every memory for the project: any old auto-memory folder (`~/.claude/projects/<project>/memory/`)
  and its memgate store if it has one: the folder that `projects.tsv` in `~/.claude/memgate/` (or
  `$MEMGATE_HOME`) pairs with the project's main repository folder. Each record in full, in `active/`
  and the held ones in `quarantine/`. mem.py's command is in `mem-command.txt` there; if missing, say so.
  Also what the owner asked there but no memory saved: their messages in past sessions
  (`owner_messages.py`, in this folder) and the project's part of the meta-memory report
  if one exists; a standing ask gets a row.
- What already instructs the sessions there: the project's CLAUDE.md, AGENTS.md and the
  files they import, the global rules, the skills and subagent definitions (`.claude/agents/`,
  `~/.claude/agents/`) in full, setup docs, and the files each memory
  points to. Check facts in files and transcripts; ask before opening email or other accounts.
- At the top of the ledger, a short map: what the project does and who runs what; how it
  relates to the projects its memories name (what depends on what); which files each
  client loads (Claude Code: CLAUDE.md and its imports, or AGENTS.md with no CLAUDE.md; Codex: AGENTS.md).

## 2. Read by topic, one row per instruction
- Group the memories by topic, so duplicates and conflicts sit side by side.
- One table row per instruction: `| id | memory | line | instruction | decision | reason | |`,
  the instruction in the memory's words (every prohibition, condition, next step, path,
  date and what it rests on: an owner message, the memory's account of the owner's
  guidance, the agent's own step, such as a "How to apply" no owner message asks for, or
  unknown), the last cell left for the drafter. Decision: RETIRE, FILE <path> or KEEP. A
  memory can hold a standing rule, an open obligation and finished history: one row each.
- Compare scope, conditions and dates before calling two rows a conflict: both may hold.
  A real conflict: both rows KEEP, the conflict named.

## 3. Decide each row
1. Findable in the repo or on screen in seconds → retire.
2. Already said by the global rules, a skill or a repo file → retire, citing the line,
   which must carry the instruction itself (its prohibition, condition or next step),
   not just its topic.
3. Stale or done → retire, with what you checked (the folder is gone, the date passed).
   Done retires the history, not a prohibition or condition inside it.
4. A rule or fact a session can't find by itself → name the file: the project's
   instruction file, a facts file, a project skill (a repeatable procedure), or a rules
   file where its material lives; one that every client doing that work loads. Material
   a rule says must never be committed goes in no file in the repo.
5. Current state with no other home → keep as a memory.

- How this project works with a related one (what the other relies on, what to ask or
  tell its session), and work that runs from this repo whoever it serves, stays here.
  How to do work inside another project, or in every project, isn't this project's:
  KEEP it, naming where it may belong.
- A standing instruction gets a home; a one-off exception ("not this time") gets none.
- When unsure (a row may be outdated, not match how the owner works today, or be the
  agent's step rather than the owner's), check the
  files it points to first; KEEP only what that can't settle, as written, saying why:
  nothing unsure is retired or widened, and the owner isn't asked.

## 4. Check the ledger
- Count: every memory has at least one row; give the real total.
- Reread each memory against its rows: nothing left out, nothing widened or narrowed.
- End with the rows kept because unsure, one line each with why.
