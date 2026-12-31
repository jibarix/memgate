# memgate reference

The details behind the [README](../README.md).

## What it guarantees in detail

- **Guaranteed:** every record a session receives passed memgate's check at that session's start. A
  record that fails (its validity date has passed, or a required field is missing or malformed) is moved to `quarantine/` and
  listed as held, never loaded. A loaded record is flagged, not held, when a file in its `paths` is
  gone, or when a local file in its `paths` or `source` differs from when the record was last
  verified (added, updated or loaded by the owner; memgate keeps a fingerprint of each in
  `sources.json`). A file with no fingerprint from then (a record saved before memgate kept them, or
  added with an earlier `--verified` date) is flagged when it was modified after that date. Not seen:
  a change not yet pulled (memgate reads the local copy only), a change that keeps the file's size
  and modified time (it is re-read only when one of them moves), and files on another machine
  (network paths and Windows mapped drives are never contacted; a network share mounted as a
  local folder on Linux or macOS is read like any other).
- **Not guaranteed:** that only memgate writes the store. The guard is a Claude Code hook that reads
  each command's text and blocks direct edits to the store. It is not a sandbox. A session running as
  you can still get round it: a script saved elsewhere and then run, or a path built in pieces
  (`cd ~/.claude && cd memgate/...`), or a list of store paths written to a file by one command and
  read by the next. It stops accidental and casual edits, not a determined one. It errs toward
  blocking: a harmless command can be refused, for example a search for the words `find -delete`
  without quotes, or a piped `cat <<'EOF'` whose text names the store and an interpreter.
- **Not guaranteed:** that a record is true. memgate checks a record's form and validity, not its
  statement.

## What leaves your computer

memgate has no server. In an onboarded project, the session-start hook starts two jobs in the background: capture (once
you switch it on) and the memory cleanup (while the project's old memories aren't cleaned up). Both send text through
your own `claude` command, to the provider it is set up for: Anthropic, unless your settings name another provider or a
gateway.

**Capture sends:**

- your messages, each with the end (up to 1,500 characters) of the agent turn it answered;
- the rule files sessions load and the files they import, followed to any depth (files outside the project only where
  Claude Code's own record says you approved such imports for it);
- memgate's records for the project (active, held and retired), your skills and agents, its earlier drafts with your
  answers, and things you asked for once in messages it read earlier;
- when the records changed since its last check, the records again with the messages of yours quoted when it saved
  them (from any checkout of the project), to find and settle two that conflict (see [onboarding/UPKEEP.md](../onboarding/UPKEEP.md)).

**Capture keeps on your computer** your messages from its start on, each with the end of what the agent said before
it, in `capture/<checkout>/conversations.md` in the store, for the project's sessions to search. They stay after Claude
Code deletes its transcripts, and capture writes a deleted one again while its transcript exists: switch capture off
before deleting them; switching it on again can write the file again. What a session finds there goes to Claude like any
file it reads. Other files in the store quote you too: the records, capture's drafts and follow-ups, and the prompts
that led to a write (`provenance/`, kept with or without capture).

**The cleanup** starts at a session start when Claude Code's own memory is off in the project, that memory's folder is
the default one (not set by `autoMemoryDirectory`), the folder holds a memory besides its `MEMORY.md` index, and no
cleanup is recorded as done. The old files stay where they are. A run that failed or held items back can run again at
a later session start, sending these again; after three such runs in a row it stops until you ask for a retry. A draft
left waiting is applied from its own copies. It sends:

- the old memories, the records, the rule files with the files they import inside the project, the project's skills and
  agents, and the messages you typed in the project's sessions that Claude Code still has, whatever start date capture was
  given (scripted sessions are left out);
- your global CLAUDE.md, skills and agents;
- the names (not contents) of the project's files: those git tracks or doesn't ignore; where git can't list them, all
  of them, ignored ones included.

Its model runs in a temporary copy of these with only the Read, Grep and Glob tools, plus Write and Edit in its output
folder there (no shell, no MCP servers, no hooks). Before the cleanup writes an AGENTS.md or CLAUDE.md that git doesn't
already ignore, it asks GitHub through your own `gh` whether the repository is public.

**The rest.** Apart from these, the hook, `mem.py` and the dashboard make no network calls. When they check the files a
record cites, they don't open network paths or Windows mapped drives; a network share mounted as a local folder on
Linux or macOS is read like any other folder. The store itself is read wherever you put it. The pages the dashboard
writes hold your records' text; their security policy blocks every network load. The optional `embed.py` downloads its
model the first time it runs. The onboarding analysis can call a model: see the README's
[Onboarding existing memories](../README.md#onboarding-existing-memories). The `try-memgate` skill sends parts of the
project and its past conversations to Claude, after showing its estimate and getting your yes.

## Records

A session saves and changes records with `mem.py add`, `update --key K --rev N` and `retire`. The
start-of-session text tells it the exact command. Each record needs:

- **kind:** rule, lesson, status, pointer, design or approval;
- **source:** an absolute path, a URL, or `owner YYYY-MM-DD` for something you said;
- **valid:** `until YYYY-MM-DD`, `until <event>` with a `--check` saying how to tell, or `standing`
  for your own rules and lessons.

`add` refuses a key that exists, and `update` needs the record's current revision; old revisions go to
`archive/`. `mem.py` explains anything it refuses.

**Your own records.** `update` and `retire` refuse a record whose source is `owner YYYY-MM-DD`. The
session runs `mem.py propose update ...` or `propose retire ...` instead, with the same arguments,
as one command on its own, with `propose` first; from another folder it names the project after the
subcommand (`propose update --cwd PROJECT ...`), never before it, so the
settings' `ask` rule for `mem.py propose` asks you even if the hook fails. That command doesn't
make the change itself; memgate's hook shows you
Claude Code's approval box: the project, record and revision, each changed field as was and now,
whether a held record would be loaded again, and a warning
if the change takes the record out of your hands. Approve, and memgate makes exactly that change
after the command runs, if the record hasn't changed meanwhile; press Esc, and nothing changes.
To retire several in one box, the session writes a file with one line per record (the key, a tab, the
reason) and runs `mem.py propose retire-many --list FILE`: the box lists each record with its reason, and
approving retires all of them, any record included (archived as `retire` does); if one changed meanwhile,
none is retired. Bypass and don't-ask modes are refused. There is no terminal path: your own changes go through a
session's box too.

**`--by upkeep`** on `add`, `update`, `retire` and `propose` says the change comes from upkeep. It
is stored on that revision only and in the write's log, and shown by `history` and the dashboard as
declared, not verified.

**`settle --id ID --outcome changed|proposed|asked|unchanged [--note N]`** closes a follow-up: something
capture or a compaction found in your messages that a session must settle (see `onboarding/UPKEEP.md`).
The Stop hook lists the open ones with this command.

## Where each change came from

Claude Code's auto memory keeps one trace of where a memory came from: `originSessionId`, the first
conversation that saved the file. It doesn't change on later edits, and no file names a message or line.

memgate logs every write: add, update, retire, import, a release, and a record moved to held, at a
session's start or by any command (the command prints the hold's write line too, so it is bound to the call). Each write gets a file in the store's `provenance/` folder. It records:

- the time and the operation;
- each record changed, with its revision, the file written and its SHA-256, and where the previous
  revision went;
- the session that ran `mem.py`: its `CLAUDE_CODE_SESSION_ID`, empty when run outside a session. A
  hold at a session's start is logged under the session that started.

An import is logged after each record it writes, so an import that stops partway shows what it wrote.
Each write except an approved release or change is first logged as started, with the hash of the text about to
be written (those are logged right after they write); if memgate stops
before logging the finished write, the entry stays marked started, and it counts for a file only if the
file holds that text. A release or approved change keeps its approved tool call in its log entry, so it stays traced even if
memgate stops before binding it.

`mem.py` prints `memgate write <store>/<id>` for each write. After the command, memgate's post-tool hook
reads that line and binds the write to the tool call that printed it. The binding records:

- the tool-call id and the prompt id, which Claude Code gives the hook;
- the transcript's path;
- the line numbers and row ids of the tool call and of your prompt it was answering;
- the tool (Bash or PowerShell) and the command;
- a copy of that prompt's text, kept once per prompt in `provenance/prompts/`, so it outlives the
  transcript. Claude Code deletes transcripts after `cleanupPeriodDays` (30 unless your settings say
  otherwise).

A write is bound only if its log file was written while that tool call ran (allowing a few seconds for
clock steps and the hook starting up), and, when both are known, in
the same session. If a second tool call claims the same write, both claims are kept and shown. Claude
Code writes transcripts asynchronously, so a line can be missing when the write is bound; the binding
then says "not found when bound", and the post-tool hook looks for it again after each later Bash or
PowerShell call in that session. If the session ends before the line is written, the binding stays
incomplete. An approved release is bound by memgate itself, with the call it was approved
in, after it lets go of the store's lock; a release finished after an interruption keeps one log entry.
`history` marks every other binding "unverified", since it rests on the write line in the call's output.
A failure while logging never undoes or fails a write: the command says the write was made but not
logged.

`mem.py history --key K` lists a record's logged writes, oldest first, with the session, tool call,
command, transcript lines and the prompt's first 300 characters (`--full` for all of it). Its first line
gives this project's `cleanupPeriodDays` and the settings file it comes from. The prompt is the one the
session was answering when it wrote, not proof that you said what the record states. The record's `source` is its claimed source. Writes made before 1.3 aren't logged; an
imported record's first conversation is the `originSessionId` in its `origin` file.

`mem.py audit` (`--all` for every store) counts this store's active and held records by how far their
trail goes: bound to an approved release; bound by the write line in a call's output (unverified); logged
but not linked to a call; changed outside memgate since its last logged write; or older than the log. It
lists each record that needs a look, including traced ones whose transcript is gone, and says whether
memgate kept the prompt. It changes nothing.

The log is as strong as the guard: a session set on it could print a false write line or set its own
session id. A false claim shows up as a second claim on the write, or as a session that doesn't match.

## Claude Code settings that matter to memgate

`mem.py status` (or **c** on the dashboard's Projects or Project screen) lists the Claude Code
settings that change what memgate does in a project. Each one shows its current value, the settings file
it comes from, and what it means for memgate:

- **Conversation transcripts** (`cleanupPeriodDays`, 30 days by default): after that many days a
  record loses the conversation it came from. `mem.py history` still shows the prompt text memgate
  kept, but not the transcript lines it names.
- **Built-in auto memory** (`autoMemoryEnabled`, or the `CLAUDE_CODE_DISABLE_AUTO_MEMORY`
  environment variable): off, because memgate works in its place.
- **Auto memory folder** (`autoMemoryDirectory`): where the dashboard and the map look for old auto
  memories.
- **Hooks allowed** (`disableAllHooks`, `allowManagedHooksOnly`), and each of memgate's hooks.
- **Permissions**: `mem.py` allowed without a prompt, `mem.py release` asking, and the default
  permission mode. Bypass and don't-ask modes refuse releases.

memgate reads the managed settings file, the project's `.claude/settings.local.json` and
`.claude/settings.json`, and your user `settings.json` (`CLAUDE_CONFIG_DIR` if set), in Claude Code's
order. A `--settings` flag or a policy set another way can override them, and memgate doesn't see
those. It changes nothing.

Below the settings, `status` counts memgate's own runs in the project (`runs.py`, from 1.9.0): each
run of capture, upkeep, PreCompact, PostCompact and a Stop that showed follow-ups is one row in the
store's `runs.tsv` (id, local time, component, outcome, count, checkout), including runs that changed
nothing or failed; a capture run killed before its end shows as a start with no end, and the
memory-optimizer skill counts its runs with `mem.py count-run` (--start, then --id and --outcome). A Stop with nothing to show adds one to that day's total in `runs-daily.json` instead
of a row.
From 1.15.0 each `claude -p` call these runs make (capture's readings and merge, the conflict check, each cleanup
step) is a row in the store's `usage.tsv`: local time, step, models, tokens (input, cache write, cache read, output),
dollars, seconds, exit code (`stopped` for a call that timed out). `status` adds up the tokens and dollars. The dollars are Claude Code's own estimate at API prices, not a
bill. What the start list and searches add to your own sessions isn't in it.

Past conversations (`talks.py`, from 1.15.0): where capture is on, each capture run adds the owner's messages from
capture's start on, each with the last 1,200 characters of what the agent said before it, to
`capture/<checkout>/conversations.md`, newest first, by code alone. The session start says where it is and to search
it in small pieces. Each line starts with its UTC day. Reading a folder outside the project follows Claude Code's permission mode: in auto mode the search ran without
asking; in default and accept-edits modes Claude Code asks (tested 2026-12-29). A session's last turn, with no
message after it, isn't kept. A deleted entry is written again while its transcript exists: switch capture off first.

For each component, `status` shows its runs today and in all, and its last outcome.

The background memory cleanup (`optimize.py`, from 1.10.0) keeps its work in the store's
`optimizer/<old folder>/`: `state.json` (not run, running, drafted, applied, held back, not needed, declined, retry, failed with a
count; a run found still "running" when the next one takes the job counts as failed) and one folder per run, holding `manifest.json` (what each step read and wrote, by hash, the models, what
the review blocks), `work/ledger.md`, `work/review.md`, and after an answer `diffs.md` and `backup/`. The model's
file tools reach only the run folder (`claude -p --restricted`, its working folder; Edit allowed only on the
step's own output; hooks off). `mem.py show-optimizer` shows a drafted run; `mem.py optimizer --apply RUN`,
`--decline RUN` and `--retry` (also replaces a drafted run) go through the owner's approval box like `propose`;
the answer is counted in `runs.tsv` as `optimizer-answer`, not as another optimizer run. From 1.14.0 a drafted run is
applied by itself in the background (the owner's choice), the owner's own records included, and the next
session start tells the owner once what it did and how to undo it; the box commands still work by hand.

## Dashboard

Open a terminal and run the dashboard. The title bar shows the memgate version on every screen.

```
py -3.13 -I dash.py      # Windows
python3 -I dash.py       # Linux
```

**Projects** shows which memory system each project uses, how many checked records its next session would receive, and how many records need attention. Projects using memgate come first, followed by projects using auto memory that have files, largest count first. Press **h** to show or hide projects with no records or auto memories. They start hidden. The totals cover the projects shown and count shared files once. A **~** at the start of a path stands for your home folder. The last-change date comes from the project’s memory files, memory folders, and local settings. Select a row with ↑ or ↓ and press Enter.

**Project** shows what that session would get. Tab moves through **Loaded**, **Waiting for you**, **Held**, and **History**. Loaded also lists active files that would be held at the next start, with the reason. Those files are excluded from the loaded count. A project using auto memory shows its unchecked memories. If it also has a memgate store, you can inspect both.

**Record file** shows the file, then its **Write history** from memgate's log, oldest first: each write's time and action, the session, the tool call (marked as an approved release or an unverified match), whether the transcript is still on disk, and the start of the prompt. If the file differs from its last logged write, it says the file was changed outside memgate. Writes before memgate 1.3 were not logged.

If the dashboard cannot open an active file, its project shows **?** for Loaded. If it can open the file but finds invalid UTF-8, the row says **Would be held: not UTF-8**. The other valid records still count. In auto memories, **�** stands in for unreadable characters.

**Partial view** tells you how many items the dashboard could not read. You see the latest available data when you open the dashboard, press **r**, or return from a release decision. If the whole refresh fails, a notice tells you that the previous data is still on screen.

On the Projects screen, **memgate, start hook missing** means auto memory is off and the project has no SessionStart command running `hook.py session-start`. A new session gets zero records. **(path unknown)** identifies an auto-memory folder whose project path could not be found in its session files. You can still open its memories.

**Record** shows the selected file’s path and full text, or **could not read** if the file was unavailable. Scroll with ↑/↓, j/k, or PgUp/PgDn. Press **?** for the glossary and keys, **Esc** or **Backspace** to go back, **r** to refresh, and **q** to quit.

Press **s** on the Projects screen to see the Summary: the active files in each memgate store, split three separate ways: by kind, by validity (standing or expiring) and by source (the owner, or a file or URL). Each count shows its share of that row's records; the kinds add up to the records, and validity and source do too unless a file's value is malformed. Its counts include files that would be held at the next start, so its Records can be higher than the project's loaded count.

Press **m** on the Projects screen to write the memory map and open it in your browser (Windows; elsewhere the dashboard shows the path). The map is `map.html` beside the stores, in `~/.claude/memgate/` or `MEMGATE_HOME`. `dash.py --map` writes it without opening the dashboard. For each project, the map draws every active and held record, with the old auto-memory file it was imported from, the conversation that wrote that file (its transcript on disk, gone, or unknown), and the files and pages it cites. A record also links to the conversation whose tool call made its last logged write, labelled with the operation, or with "not bound to a call" when the log knows only the session that ran `mem.py`. A record changed outside memgate since that write, or older than the log, points to unknown. A record's details show its `mem.py audit` state. The map doesn't guess from transcript text. Click a node to highlight what it came from and what depends on it, and to show its full text in a panel you can scroll; **Map / table** switches to a list. Writing the map changes no store file or transcript. It opens no file and checks no path that leads to another machine: a network path, a link to one, or (on Windows) a mapped network drive. Those show as not checked, as does an auto-memory file that is itself a link. The page holds your records' text. Its security policy blocks every network load, and record text is shown only as text, never run.

To browse fixtures, supply both `--memgate-home PATH` and `--claude-projects PATH`. Add `--today YYYY-MM-DD` to preview a date. With the default paths, the dashboard reads `MEMGATE_HOME` (or `~/.claude/memgate`) and `~/.claude/projects`.

A session may run `dash.py --window` to open the dashboard for you in a new window. This works on Windows only; elsewhere it prints the command for you to run. It may also run exactly `dash.py --map` or `dash.py --universe` (the latter writes `universe.html` beside the stores and prints its path), so it can make a fresh page when you ask and send it to you; the settings memgate prints allow both without a prompt.

### Finding things on the Project screen

- **/** searches: type, and only rows whose key or text contain what you typed stay. **Enter** keeps
  the search, **Esc** clears it.
- **f** steps through the kinds among the section's records, then back to all.
- An active record is marked **new** when its file was written in the last 7 days, and **expires
  soon** when its `until` date is today or within 7 days. A date already past is held, not marked.
  In a narrow window a line says how many rows carry a mark; a wider window shows which.

### What the next session receives

Press **p** on the Project screen to see the text memgate's start hook would give a new
session there now, with its size against Claude Code's 10,000-character cap for start text (over it,
the session sees only a preview) and how much of it each part takes. The check runs on a temporary
copy of the store's record files, so the store is not touched. A store that is a link or on another
machine isn't followed, and the screen says so. When an approved release was interrupted, or some
entries are links, a note says the next session may differ from what is shown.

### Similar records and the universe

`embed.py` saves a meaning fingerprint for each active record, in `meaning.json` beside the stores.
Run it with a Python that has `fastembed` installed (`embed-requirements.txt` pins it and its
dependencies with hashes, and [INSTALL.md](../INSTALL.md#optional-meaning-fingerprints) sets it up; the model is
`ibm-granite/granite-embedding-small-english-r2`, kept in `embed-models/` beside `embed.py`; the
first run downloads it). It reads the stores, writes `meaning.json` and keeps the model in `embed-models/`, and keeps a
record's fingerprint while its text is unchanged. Nothing else in memgate needs `fastembed`.

- Press **d** on the Project screen to list each record that would load beside the one closest to it
  in meaning, among records with a saved fingerprint for their current text, most similar first; Enter shows a pair side by side (one after the other in a narrow window). The similarity ranks how close two
  records are; it doesn't show that they are about the same thing or that they disagree.
- Press **u** on the Projects screen to write `universe.html` beside the stores and open it: every
  active record that parses, from every project, on one graph, linked by shared uncommon words or, once `embed.py`
  has run, by meaning, with a switch between the two. Like the map, it only reads the stores, and its
  security policy blocks every network load.

## Deciding on a held record

Some records are held for your decision, for example one that conflicts with your instructions. A
session can't load or drop them.

**From the dashboard.** In **Waiting for you**, select a record and press **a**. The dashboard gives the terminal to the adjacent `mem.py`, which shows the file and asks for your decision. Type **l** to request loading, **d** to archive it, or just press **Enter** to leave it held. Press Enter at the return prompt to reopen the refreshed dashboard. Browsing is read-only.

**From a session.** Tell the session what to do with the record. It runs `mem.py release --key K --answer load|drop|leave` from the project's folder, with the exact command the start-of-session text gives, or from another folder with `--cwd PROJECT` after `release`. Claude Code then shows you an approval box with the full record. Approve it, and memgate makes the change and shows a line starting with "memgate:" under the command. Press Esc, and nothing changes. Each record needs its own approval. The box's text, the full record, goes to you, not the session; but in a run with nobody to answer the box (`claude -p`), Claude Code denies the call and may pass that text to the session. A session can also read held records with its file tools: the guard blocks writes, not reads. Bypass and don't-ask permission modes are refused, since they show no box. A request whose box you declined is cleared once its record is decided or changed, or when its session restarts.

## Tests

```
py -3.13 -I test_mem.py      # Windows; python3 -I on Linux
py -3.13 -I test_hook.py
py -3.13 -I test_dash.py
py -3.13 -I test_universe.py
py -3.13 -I test_optimize.py
```
