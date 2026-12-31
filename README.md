# memgate

memgate gives Claude Code a memory of your project that is checked before it is used. It saves the rules you
give, the choices you settle and useful facts about the project. Each new session starts with a checked list of
them, in full where they fit.

Claude Code already has a memory of its own: notes that Claude writes for itself. memgate takes its place in the
projects where you turn it on, and works differently:

- **Memories are checked for age.** Each one says where it came from and how long it holds. One whose end date has
  passed isn't loaded. One that lists a file that is gone, or that memgate can see has changed, is loaded with a
  warning.
- **Contradictions are looked for.** When memories change, memgate looks in the background for two that can't both
  be followed. If two separate model checks agree on which one to change, and whether to rewrite or retire it,
  memgate makes that change. They can still get it wrong.
- **Sessions ask before changing your rules.** A session needs your approval to change a memory that came from you.
  Three background jobs don't: the memory cleanup, the settling of contradictions, and capture, which updates a
  project fact when you say it changed. They tell you afterwards, at the next session start, and how to undo it.
- **Past conversations can be searched.** A session can look up what was said, tried or found before.

Saving new memories from your messages as you work, looking for contradictions and searching past conversations all
need *capture*. It is off until you turn it on (see [Quick start](#quick-start)).

The simplest place to start is a new project: there is nothing to bring over, and memgate builds its memory as you
work. You can also [add it to a project you already have](#add-it-to-an-existing-project).

## Does it help?

In our own test (December 2026) it did, at a higher cost per answer. Claude (Opus 5.5) answered 102 questions about
the past of five of the author's projects: what was said, found, tried or decided. A second model scored the answers.

| Setup | Points | Cost per answer |
|---|---:|---:|
| memgate 1.15.0 | 64% | $0.119 |
| Claude Code's own memory | 44% | $0.075 |
| The project's instructions or skills only, no memory | 28% | $0.077 |
| None of these | 23% | $0.040 |

memgate was improved on those same questions, so three smaller tests used 12 new questions each:

| Project | memgate | Claude Code's own memory | No memory |
|---|---:|---:|---:|
| A sixth project | 70% | 43% | 55% (its instruction files only) |
| A seventh, where Claude Code had saved only a few notes | 62% | 18% | 18% |
| One of the first five again, where Claude Code's own memory had done slightly better (64% to 61%) | 51% | 51% | 28% |

Read these with care:

- Twelve questions are a rough signal. memgate's lead over the instruction files in the sixth project, and both of
  its comparisons in the last row, are too close to call.
- The 102 questions were written from the same conversations memgate searches. All the questions ask about the past;
  ordinary coding wasn't tested.
- Four of the first five projects were tested without their files. In the one that had them, Claude Code's own memory
  did slightly better.
- In the first table, the two memories got two tries at each question, the other two setups one.
- Costs are Claude Code's estimates for the answers alone. memgate's background runs cost extra. In the last row an
  answer cost $0.170 with memgate and $0.104 with Claude Code's own memory.

The full figures and limits are in [CHANGELOG.md](CHANGELOG.md), under 1.15.0. For comparison, a study that didn't
test memgate found that Claude Code passed more tasks in a simulated month of work with its own memory on than off
(60.4% to 48.6% with Opus 4.8; [Apple researchers, 2026](https://arxiv.org/html/2609.32391)).

## Quick start

You need Claude Code and Python 3.12 or later, with no extra packages. On Windows, memgate's commands start with
`py -3.13 -I`, so `py -3.13 --version` must work; on Linux they start with `python3 -I`. Tested with Python 3.13 on
Windows and 3.12 on Linux. macOS isn't tested.

These steps are for a new project. If Claude Code has already worked in the project, read
[Add it to an existing project](#add-it-to-an-existing-project) first: the install can start a cleanup that sends old
notes and messages to Claude and changes the project's instruction files without asking.

1. Clone this repository.
2. Open Claude Code in the new project. The first time, it may ask whether you trust the folder; answer yes to go on
   ("No" closes it). Other questions it may ask at first, such as a new display or using your Chrome browser, aren't
   memgate's; answer them as you like. Then ask: "Install memgate from `PATH/TO/memgate`, following its INSTALL.md."
   It asks where memgate should live, shows you the settings it will change and waits for your yes.
3. Start a new session there and ask: "Finish the memgate install here, following INSTALL.md in
   `PATH/TO/INSTALLED/memgate`." A box asks to switch on memgate's skills in this project. It may also offer
   to add memgate's hooks and permissions to your settings for all projects, so that any session can set one up; you
   can decline, or ask for it later.
4. To have memgate save memories by itself, ask: "Turn on memgate's capture here, reading my messages from today on."
   A box says what capture reads, sends and saves; approve it to turn it on. From then on, what you say in one session
   is read in the background when you open the next one, and the sessions you open after that load what was saved. A
   notice at the start of a session lists it.

The boxes in steps 3 and 4 need a permission mode that can show them, so not bypass or don't-ask mode.

Without step 4, new memories come only from what a session chooses to save.

A new project starts with an empty memory. The tests above used projects that already had a history, with capture's
memories and searchable conversations, so they don't show how much memgate helps in a project's first days.

You turn memgate on one project at a time. Adding it to all projects in step 3 leaves your other projects' memory
settings alone: until you set a project up, memgate doesn't load memories or start capture or cleanup there.

For your next project, if you did that, open Claude Code there and ask: "Turn on memgate and its capture here,
reading my messages from today on, following INSTALL.md in `PATH/TO/INSTALLED/memgate`." One box covers it, and it
works from the next session. If you didn't, repeat steps 2 to 4, telling Claude to use the memgate you already
installed.

[What the install changes](#what-the-install-changes) has the details, and [Uninstall](#uninstall) undoes it.

### Add it to an existing project

The steps are the same, with two differences:

- **Old notes are cleaned up.** The install turns Claude Code's own memory off in that project. If that memory had
  already saved notes there, memgate usually starts cleaning them up at the next session. The cleanup sends those notes
  and your past messages in the project to Claude. It can then change memgate's memories and the project's instruction
  files without asking; it backs up each file it changes and tells you afterwards. Read [Privacy](#privacy) before you
  install.
- **Capture can read back.** In step 4 you can give an earlier date instead of today. Capture then also reads your
  messages since that date that Claude Code still has (it deletes conversations after 30 days unless told otherwise).

### Test it on your own project first

The `try-memgate` skill installs nothing and works on copies. In your project's folder, start Claude Code with
memgate's skills for that session only, giving the path to your clone:

```
claude --plugin-dir PATH/TO/memgate
/memgate:try-memgate
```

1. It shows an estimated cost and waits for your yes: about $12 at API prices on Opus 5.5 with two memories to
   compare and 150 messages of history, about $22 with 1,200. The amount you agree to isn't a hard cap: a run can
   pass it by up to about $3 at those prices.
2. It writes about a dozen questions from your own past conversations in that project.
3. New sessions answer them with memgate, with Claude Code's own memory (if it has notes there) and with neither.
4. Claude grades the shuffled answers.

The test sends those conversations, Claude Code's notes and the project files its sessions read to Claude, and its test
folder keeps copies of the conversations and the project. If your settings keep Claude Code's notes in a folder that
projects share, other projects' notes can be in it too. memgate may tie or lose there, and a dozen questions are a
rough signal. The project needs git and enough past conversations; Claude Code deletes those after 30 days unless told
otherwise.

To have the skills in every project, install them as a plugin: `claude plugin marketplace add jibarix/memgate`, then
`claude plugin install memgate@memgate`. The plugin holds only the skills; the memory itself is set up per project, as
in the steps above.

## What it guarantees, and what it doesn't

- **Guaranteed:** every record a session receives passed memgate's check at that session's start.
  A record whose validity date has passed, or with a required field missing or malformed, is held,
  never loaded (a session can still read held files; only loading is gated). A loaded record is
  flagged when a file in its `paths` is gone, or when a local file in its `paths` or `source` has
  changed since the record was last verified, as far as a change in the file's size or modified time
  shows it.
- **Not guaranteed:** that only memgate writes the store. The guard is a Claude Code hook that reads
  each command's text and blocks direct edits to the store. It stops accidental and casual edits,
  not a determined session. It is not a sandbox.
- **Not guaranteed:** that a record is true. memgate checks a record's form and validity, not its
  statement.

The exact limits of each are in [docs/REFERENCE.md](docs/REFERENCE.md#what-it-guarantees-in-detail).

## Privacy

memgate has no server of its own. Its background jobs send text through your own `claude` command, to Anthropic or to
whatever provider or gateway you set that command up for:

- **Capture**, once you turn it on: your messages from the start date you give, each with the end of Claude's turn
  before it, plus your rule files, skills, agents and saved memories, retired ones included.
- **The conflict check**, part of capture: your saved memories, with the messages of yours they came from.
- **The memory cleanup**, which starts by itself after the install where Claude Code's own memory had saved notes:
  those notes, your memories, rule files, skills and agents, and the messages you typed in the project that Claude
  Code still has, from any date. Of the project's other files it gets the names, not the contents.

Files that your rule files import are sent too, so check that none of them is private. Imported files outside the
project are sent only by capture, and only if you approved such imports in Claude Code.

With capture on, memgate also keeps a copy of your messages, with the end of what Claude said before each, in a
text file on your computer. It stays when you turn capture off and after Claude Code deletes its own transcripts. If
you delete it, turn capture off first, or it can be written again. Your words are also kept in other files of
memgate's store: the memories, their drafts, and the prompts that led to them.

What a session loads or finds in the store goes to Claude, like any file it reads.
[What leaves your computer](docs/REFERENCE.md#what-leaves-your-computer) has the details: what each job sends and can
reach, and the few other network calls.

## What a session sees

A project with three records: a standing rule, a code-freeze status valid until 2026-12-03, and a pointer
to `deploy.md`, which has since been deleted. At a session's start on 2026-12-04, memgate's hook
gives the session this (paths shortened, instructions cut to `...`):

```
## Memories (memgate, 2 loaded, 1 held)
Each line is one checked record: key (kind; the day the owner said it, or the day it was last checked; flags), then its full text where it fits (the owner's rules first, then the shortest); a line with a key alone didn't fit. ...

- deploy-steps (pointer; checked 2026-11-20; unverified: path gone <project>/deploy.md): Deploy steps are in deploy.md.
- test-command (rule; said 2026-11-18): Run the tests with py -3.13 -I test_mem.py before committing.

## Needs re-check (held in <store>/quarantine, not loaded, not current)
...
- freeze: expired 2026-12-03: needs re-check
```

The rule loads as it is. The pointer loads with a flag, so the session knows to check it before
relying on it. The freeze is held: the session sees only that it needs a re-check, and can update or
retire it with `mem.py`.

## What the install changes

[INSTALL.md](INSTALL.md) is written for the agent: it places memgate, merges its settings into the project's
`.claude/settings.local.json` (keeping yours, after a backup), shows you the change and waits for your yes, then
checks the result with `mem.py status`. The same file covers installing the memory skills, updating an installed
memgate, the optional meaning fingerprints, and uninstalling.

What the settings do: auto memory is off for the project; memgate's hook runs at session start (load
the checked records), after a compaction (your typed messages from the part summarized, each with its
three closest rules and memories, for the session to judge whether you changed one; with a follow-up hook at
the end of turns, compaction queues the messages that match and the end of the turn reviews them), before tool
calls (the guard and the approval boxes) and after shell calls (apply what you approved); sessions run `mem.py`
without a prompt, except `mem.py release`, `propose` and `onboarding-set`, and the optimizer's commands that
ask, which open a box each time (permission modes that show no approval box refuse them). Projects that
qualify also clean up their memory in the background: what the cleanup reads is sent to Claude, and the changes
that pass its checks are applied without asking, your own rules included.
Once the project has records, what memgate gives a new session normally includes a list headed
`## Memories (memgate, N loaded, M held)`; a project with no records gets no list, though a notice can still appear.

The store lives in `~/.claude/memgate/<project-id>/` (`active/`, `archive/`, `quarantine/`,
`pending/`, and a generated `INDEX.md`). Set `MEMGATE_HOME` to put it elsewhere.

Your old auto-memory files stay where they are. To bring them over, use the onboarding skills below,
or convert them to a JSON list of records and run `mem.py import --from FILE --dry-run` first;
`cmd_import` in `mem.py` defines the format.

## Using it

- **Records.** A session saves and changes records with `mem.py add`, `update --key K --rev N` and
  `retire`; the start-of-session text tells it the exact command. Each record needs a **kind**
  (rule, lesson, status, pointer, design or approval), a **source** (an absolute path, a URL, or
  `owner YYYY-MM-DD` for something you said) and a **valid** (`until YYYY-MM-DD`, `until <event>`
  with a `--check` saying how to tell, or `standing` for your own rules and lessons). `mem.py`
  explains anything it refuses. In a project that isn't onboarded, `add` and `import` save nothing.
- **Your own records** (source `owner YYYY-MM-DD`): a session can change one only with your approval. It runs
  `mem.py propose update|retire`, and Claude Code shows you an approval box with every field that
  would change. Approve and memgate makes that change; press Esc and nothing changes. Three background
  jobs change them without a box and tell you at your next session start: the memory cleanup, the
  settling of saved memories that conflict (see Privacy), and capture, when you said a saved project fact has
  changed ("the cutoff is 4pm now"). For a rule, or when its readings don't agree, capture leaves the change for a
  session to raise with you. A session that
  wants to retire many of your records asks once: `propose retire-many` lists them all in one box.
- **Held records waiting for you.** Tell the session what to do with one; it runs `mem.py release`,
  and Claude Code shows you an approval box with the full record. Or press **a** on the record in the
  dashboard.
- **Where a record came from.** memgate logs each write (a write can succeed without a log entry, if
  logging fails) and links it to the tool call, transcript lines and prompt that
  made it, where it can; most links rest on the command's output and are marked unverified. `mem.py history --key K` lists a record's writes; `mem.py audit` says how far
  each record's trail goes.
- **Settings.** `mem.py status` lists the Claude Code settings that change what memgate does in a
  project, such as how long transcripts are kept.
- **Dashboard.** `py -3.13 -I dash.py` (Windows) or `python3 -I dash.py` (Linux). It shows each
  project's memory system and counts, what its next session would receive, held records, search,
  write history, the memory map (**m**) and the universe of active records across projects (**u**). Press **?** for keys.
  Similar records (**d**) and the universe's meaning view need `embed.py`: see
  [Similar records and the universe](docs/REFERENCE.md#similar-records-and-the-universe).

Details of each: [docs/REFERENCE.md](docs/REFERENCE.md).

## Onboarding existing memories

`onboarding/` takes stock of the memories you already have: a read-only analysis of one workspace
(the asks that recur across its repositories, what your rules already cover, suggestion cards for
wider rules, which the `skills/wider-rules` skill turns into rules you approve line by line), and two
agent skills (`skills/memory-sort`, `skills/memory-optimizer`) that move each of a project's memories
to where it belongs and check for lost instructions. In the workspace analysis, each step that calls a model
first writes the material of yours it would send to a payload file and stops; it sends only when run again with
that file's hash (`--send HASH`), so read the file before giving it. Later calls in a step can also include the model's
earlier answers. See
`onboarding/README.md` and `onboarding/KNOWN-ISSUES.md`. memgate's hook and guard run in Claude Code
only; other clients can read the files a cleanup writes, but memgate's check and guard don't run there.

## Uninstall

Ask your agent to uninstall memgate from a project ([INSTALL.md](INSTALL.md#uninstall)). It removes
the hooks and permission rules the install added to the project's `.claude/settings.local.json`, sets Claude Code's own
memory back to what it was before, and removes memgate's skills there. Entries you already had stay. If you let memgate
add its hooks for all projects, ask it to undo that too. The store in `~/.claude/memgate` stays until you delete it.

## More

- [docs/REFERENCE.md](docs/REFERENCE.md): the guarantees in detail, records, the write log,
  Claude Code settings, the dashboard and its pages, deciding on a held record, and tests.
- [INSTALL.md](INSTALL.md): installing, updating and uninstalling, for your agent.
- [CHANGELOG.md](CHANGELOG.md): what changed in each version.
- `onboarding/README.md` and `onboarding/KNOWN-ISSUES.md`: bringing existing memories over.

## License

MIT. See `LICENSE`.
