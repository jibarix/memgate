# Installing memgate (for the agent doing it)

The owner asks in plain words: "install memgate in this project", "install the memory skills",
"update memgate". Each job below ends with a check; report its result. Below, `PY` is
`py -3.13 -I` on Windows or `python3 -I` on Linux (3.12 or later; `py -3.13 --version` or
`python3 --version` tells you), and `MG` is the folder memgate is installed in.

Before a job's changes, show the owner what will change and how to undo it, and wait for their yes;
that yes covers what you showed. Installing packages, deleting, replacing something the owner
edited, or going beyond what you showed needs its own yes. Back up each file before you change it,
to its own path, and confirm the copy matches.

## Install memgate in a project

1. **Find or place memgate.** If a project's `.claude/settings.local.json` already names a
   `.../memgate/hook.py`, that folder is the candidate `MG`: tell the owner its path and its
   `version.py` against this repository's, and which of its files differ from this repository's;
   if it is older or differs, ask the owner to choose: use it as it is, update it first (below), or
   a new folder. Don't run its `mem.py` before they choose. Otherwise ask the owner where
   memgate should live (it must stay there: every project's settings point at it) and copy there
   this repository's files (see "Which files" below).
2. **Print the settings:** `PY MG/mem.py settings`. It prints JSON with `MG`'s absolute path and
   changes nothing.
3. **Merge, don't replace.** In the project's `.claude/settings.local.json` (create it if missing):
   set `"autoMemoryEnabled": false`; add each printed hook to its event unless an entry with the
   same matcher already runs that exact command, keeping every other entry, including other hooks
   in the same group; add
   the printed `allow` and `ask` rules that aren't already there. Leave every other key as it is. An
   existing entry naming another memgate folder's `hook.py` or `mem.py`: ask the owner before
   replacing it.
4. **Show the owner, then write.** Show the merged file's changes and what they do: at every session
   start memgate loads the checked records; before each Write, Edit, Bash or PowerShell call its guard
   blocks direct edits to the store; after Bash and PowerShell calls it applies approved releases and
   links writes to their call; after a compaction it lists the owner's typed messages from the part
   summarized, each with its three closest rules and memories, for the session to judge whether one
   changes a rule (it asks the owner before changing the owner's); the messages the compaction summary
   marks as changing a rule are queued, and the end of a turn continues once to review those not yet
   shown; auto memory is off in this project; sessions run `mem.py` without a prompt except
   `mem.py release`, `mem.py propose`, `mem.py onboarding-set` and `mem.py optimizer`, which ask, and
   write a fresh map or universe page (`dash.py --map`, `dash.py --universe`) without a prompt; a project
   that qualifies also gets its memory cleaned up in the background: what the cleanup reads is sent to
   Claude, and the changes that pass its checks are applied without asking, the owner's rules included. It applies to sessions started after the change. Undo:
   restore the backup, or delete the file if it didn't exist. After their yes, write it (Claude Code
   may ask the owner to approve the write) and parse it as JSON.
5. **Check:** read the file back and confirm each printed hook is under its event with its matcher,
   and each printed rule is there. Then `PY MG/mem.py --cwd PROJECT status`: each `memgate hook:`
   and `Permission:` line must say set, `Hooks allowed` yes, and built-in auto memory off. Report
   what it says. This checks the
   settings; the hooks first run in the next session, and a project with no records gets no start
   text until its first record. Then, from a session started there, run
   `PY MG/mem.py onboarding-set --cwd PROJECT --settings on`, one command on its own: with the
   settings already in place, its box only switches memgate's skills on there (see "Install the
   memory skills"). The same command repairs any project whose result line said the skills weren't
   switched on.
6. Old auto memories stay where they are. Bringing them over is a separate job (the skills below);
   don't start it unasked.
7. **Every other project, from any session.** From a session in this first project, run
   `PY MG/mem.py onboarding-set --cwd PROJECT --global on`, one command on its own: the owner's approval
   box adds memgate's hooks and `mem.py` rules to their user settings (auto memory left as it is), once.
   A project whose own settings don't run memgate's start hook then gets nothing from memgate (a store
   alone doesn't change that), and any session can onboard one with one box:
   `PY MG/mem.py onboarding-set --cwd PROJECT --settings on --capture on --unsaved-from YYYY-MM-DD`.

## Install the memory skills

memory-sort, memory-optimizer and wider-rules are in `MG/skills/`. For Claude Code, `MG` is also a
plugin (`.claude-plugin/`), and the settings box (`--settings on`) switches it on in that project only,
with Claude Code's own commands run in the project folder:
`claude plugin marketplace add MG --scope local` and `claude plugin install memgate@memgate --scope local`.
The skills then load from `MG` in place, as `memgate:memory-sort`, `memgate:memory-optimizer` and
`memgate:wider-rules` (and `memgate:try-memgate`, the test in the README, which only the person can start), so an update reaches every onboarded project at its next session start; don't
copy them to `~/.claude/skills/` (a copy there loads in every project and goes stale at updates).
**Check:** the box's result line says the skills are on; if it says they aren't, run the two commands
it names in that project. For another client, ask the owner where it loads skills. The skills find
`mem.py` through `mem-command.txt` beside the stores, which the hook writes at session start; say
whether it exists yet.

## Update an installed memgate

1. **Find the install:** the folder the projects' settings name (`hook.py`'s path), and
   `~/.claude/memgate/mem-command.txt` (`MEMGATE_HOME` if set), which names `MG/mem.py`. More than
   one folder: list them and ask which. Name the projects whose settings point at `MG`; the update
   reaches all of them.
2. **Compare:** `MG/version.py` against this repository's, and list the `CHANGELOG.md` entries in
   between for the owner. Same version and no file differs: no code to update; go to step 8.
3. **Build beside it.** Copy this repository's files (see "Which files" below) to a new folder
   next to `MG`, named `MG-new`, and run `PY test_optimize.py`, `PY test_mem.py`, `PY test_hook.py`,
   `PY test_dash.py`, `PY test_universe.py` and `PY test_trial.py` there (about 15 minutes; they work in temporary
   folders). Never copy over
   `MG` itself. A failure: stop and report it; `MG` is untouched. Then `PY MG-new/compat.py MG`:
   in a temporary folder, each version writes sample records and both must read them the same way,
   so an undo would leave the stores readable. Report what it prints, including what it didn't
   test. Exit 0: go on. Exit 1 (not compatible) or 3 (inconclusive): tell the owner; with their yes,
   once they have closed every other Claude Code session using this store folder
   (`~/.claude/memgate`, or `MEMGATE_HOME`) and run no memgate command elsewhere, copy that folder
   to a new folder beside it, confirm the copy, and only then switch.
4. **Switch.** Name the old folder `OLD` = `MG-old-v<old>` (add `-2`, `-3` until no such folder
   exists). In Bash: `mv MG OLD && { mv MG-new MG || { mv OLD MG; false; }; }`. The two renames are
   not one step: while `MG` is missing, a hook call in a project using it exits 2 and Claude Code
   refuses that call. Non-zero exit: if `MG/version.py` gives the old version, the switch was
   undone; stop and report. If `MG` is missing, run `mv OLD MG`; if Claude Code refuses it, ask the
   owner to run it in a terminal outside Claude Code. A rename refused because a file is in use:
   retry a few times, then stop and tell the owner.
5. **Check, before anything else changes:** `MG/version.py` gives the new version; in a project
   using `MG`, run `PY MG/hook.py pre-tool-use` from Bash: Claude Code must refuse it with "memgate:
   its hooks are run by Claude Code, not from a session" (the guard ran; if it runs instead, it does
   nothing).
6. **Move the runtime data** from `OLD` into `MG`, one folder at a time: `embed-venv/`,
   `embed-models/` and `backup-*/`, the ones that exist. Delete nothing.
7. **Settings:** run `PY MG/mem.py settings` and compare with each project's settings. If memgate
   now prints an entry a project lacks, merge it as in "Install memgate in a project", steps 3-5.
   Then `PY MG/mem.py --cwd PROJECT status` passes, as in that job's step 5, for each project.
8. **Onboarding steps**, on every update, also when step 2 found nothing to do, and after the
   installed skills are updated (below): for each project named in step 1, run
   `PY MG/mem.py --cwd PROJECT onboarding` (it changes nothing) and show the owner the projects with
   steps needed, one line each, for example `one project: 3 needed (rules only in CLAUDE.md, a
   held record, old memory folder)`, and any it couldn't read or whose cleanup history is unknown.
   Do nothing in a project without the owner's yes for it; one they put off is listed again next
   time. Their yes, or their own request to onboard a project, covers every step listed for it: do
   them without asking more. Each step's `how` names the skill section that does
   it; record all the answers and results with one
   `mem.py onboarding-set --cwd PROJECT ...`, one command on its own: it records only after the owner approves the box
   memgate's hook shows (or types y in their own terminal), and records nothing run any other way.

Keep a list of each move and settings change as you make it. **Undo**, and do it if step 5, 6 or 7
fails (step 4 handles its own failure): restore the settings backups; ask the owner to close every
other Claude Code session using the store, so none starts or finishes an approved change meanwhile;
if `PY MG/mem.py` still runs, run `PY MG/mem.py --cwd PROJECT check` for each project, so it
finishes any approved change it left half done, and report what it prints. Then read each JSON file in each
store's `pending/` folder: if one's `state` is `applying`, an approved change is unfinished and an
older release may drop it, so stop, switch nothing back, and report it. Otherwise move the folders
back to
`OLD`, then switch back with a name `F` = `MG-failed` (add `-2`, `-3` until no such folder exists):
`mv MG F && { mv OLD MG || { mv F MG; false; }; }`; check `MG/version.py` gives the old version and
report. If step 3 copied the store, no hook of the old release may touch the store the new one wrote,
so after moving the folders back make no further tool call, the switch included. Give the owner the
commands, to run in a terminal outside Claude Code once every Claude Code session using the store is
closed, this one too, and with no memgate command running elsewhere: the switch back above and its
`version.py` check; rename the store folder to a new name (it keeps the records written since the
switch, to compare by hand); copy the backup back to the store's name; `diff -r BACKUP STORE` to
confirm the copy. Then they can reopen sessions.

After a successful update, the projects whose settings switch the memgate plugin on get the new
skills at their next session start. Updating from before 1.11.0: run the two plugin commands above in
each onboarded project, then offer to move any old copies in `~/.claude/skills/{memory-sort,
memory-optimizer,wider-rules}` to the trash (back them up first; only with the owner's yes).

**Which files.** In a git checkout of memgate (its top folder holds `mem.py` and `version.py`):
`git -C <that folder> ls-files`. From an unpacked release: every file in it except `__pycache__`.

## Optional: meaning fingerprints

Similar records (**d**) and the universe's meaning view need `embed.py`, which needs `fastembed`.
Installing packages is the owner's call: check each version in `embed-requirements.txt` for known
vulnerabilities, report what you found, and wait for their yes. The list pins one file per package
(hashed), made on Windows with Python 3.13; elsewhere those hashes won't install, so say so and
ask. Then, in `MG`:
`PY -m venv embed-venv`, then `embed-venv/Scripts/python -m pip install --require-hashes -r
embed-requirements.txt` (Linux: `embed-venv/bin/python`), and run `embed.py` with that Python. Its
first run downloads the model into `MG/embed-models/`.
**Check:** `embed.py` ends with "N computed, M unchanged. Saved to ..." and `meaning.json` is there.
**d** lists pairs when at least two records that would load have usable, current fingerprints.

## Uninstall

In each project the owner names, after their yes and a backup of its `.claude/settings.local.json`:
remove the hook entries, `mem.py` rules and `dash.py --map` / `--universe` rules memgate added (other hooks in the same group stay;
entries that were there before memgate stay), and set `autoMemoryEnabled` back to what it was
before memgate. The install's backup shows what was there; if you can't tell, ask. In that project,
also run `claude plugin uninstall memgate@memgate --scope local` (it removes the skills there and its
keys from that file); once no project has it, `claude plugin marketplace remove memgate`. **Check:** read
the file back: the entries memgate added are gone, and `claude plugin list` run there doesn't show
memgate. A `status` line still set comes from an entry
that was there before memgate or from another settings file; report which. The
store in `~/.claude/memgate` stays unless the owner asks to delete it. Do the same in the user
settings if step 7 added memgate there.
