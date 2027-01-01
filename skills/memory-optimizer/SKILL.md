---
name: memory-optimizer
description: Clean up a project's saved memories (memgate records or old auto-memory files) by moving each one to where it belongs, retiring the rest, and proving nothing was lost. Use when the owner asks to clean up, optimize, sort or cut down a project's memories. Not for saving a new memory or for editing one record.
---

# Memory optimizer

A memory loads in every session whether it's needed or not, and a memory that duplicates
or contradicts an instruction file gets followed less. The job: give each memory its
right home, retire the rest, and show the owner that no instruction was lost.

Who does each step: the sort and the drafts go to agents on the client's cheaper model,
the review to one on its strongest, a different model from the drafter's if there is one.
Where the client can't start an agent or pick its model, this session does each step in
turn, starting the review from the memories, the ledger and the drafts only. The report
names the model used for each step. Count the run with mem.py's command: first `count-run --cwd PROJECT
--component optimizer --start`, then, however it ends, the same with `--id ID --outcome O` instead of `--start`.

## 1. Sort first, in a separate agent
- The sort agent runs the memory-sort skill for the project and writes the ledger: the
  map, one row per instruction with its decision, and the rows kept because unsure.
- Check every memory appears in it before drafting; send it back if not.

## 2. Draft in scratch, from the ledger
- The draft agent drafts each changed file in a scratch folder, beside a copy of the original.
- Each row's decision is the spec: don't re-decide. A row you think is wrong stays a
  memory, saying why.
- Fold into existing lines; don't repeat what the file already says. A rule that's costly
  to break goes near the top of its file: earlier instructions are followed better.
- Put rules where every client that works there loads them: AGENTS.md. Claude Code reads
  it itself only when no CLAUDE.md or CLAUDE.local.md is there or in a folder above; if one
  is, the project's CLAUDE.md must import it (`@AGENTS.md`). Don't add one otherwise. If the work is
  usually done from another folder, add a one-line pointer there too. Before writing either file in a public repository, add
  both to the project's `.gitignore` (make one if there is none), so `git add` skips them
  (not once tracked); in a private one tracking them is fine.
- Keep the owner's meaning exactly: don't widen a rule or drop its condition; keep the
  date and who said it.
- Fill each row's last cell: the draft path:line or the retirement's
  citation. Run `check_ledger.py` (beside this file) and fix every problem it prints.
- Then check both ways, reopening the memories:
  each instruction arrives with its trigger, scope, exceptions and order, under a heading
  that doesn't change it; each instruction and claim in the drafts comes from a row or
  the original file.
- Check facts in files and transcripts; ask before opening email or other accounts.
- Look for stale references to memories in setup docs and scripts (copy steps, folders).
- List each private fact a draft would put in a file git tracks (contact details, money,
  account or ID numbers): it stays in a memory instead, and is listed.

## 3. Review, then show the owner
- The review agent checks the drafts against the memories and the ledger. It finds
  losses the ledger misses. Re-check the final drafts, or name what's unreviewed.
- Show the owner: the count, the ledger, the drafts' diffs and line counts, and the
  rows kept because unsure. Wait for their answer; an unclear answer is a question back, not a yes.

## 4. Apply and check
- Before writing, check that no original changed since the review (record revisions,
  files); if one did, show the owner what changed first. Write only what was reviewed.
- Back up each file, write, and commit only your own paths, by name: sync tools and
  `git add -A` sweep in other sessions' work. No push without the owner's yes.
- Retire every moved memory in one approval box: a file with one line per memory (key, a tab,
  its destination), then mem.py's command (in `mem-command.txt`, memgate's folder) and
  `propose retire-many --list FILE`, run on its own; recount.
- Then the load check, once every moved memory is retired (if not, stop and tell the owner): note the inputs `mem.py onboarding`
  shows, then from the project folder give each client that works there, read-only (for example
  `claude -p --permission-mode plan`, `codex exec -s read-only`), a task on each side of every
  moved rule's condition or exception, and see which way it acts; a quote isn't enough. Record
  every client's result with those inputs in one `onboarding-set` command. Once it passes, old
  auto-memory folders go to the system's trash, with the owner's yes (asking to onboard the project is one).
- Report: what moved where, every memory write, anything done beyond the request, and
  a reminder to close open sessions there and start new ones, in each client.
  Turning memgate on or off for a project is a settings change: only on the owner's yes.
