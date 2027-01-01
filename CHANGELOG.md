# Changelog

## 1.16.3 (2026-12-31)

- **`AGENTS.md` without a `CLAUDE.md`:** by default, Claude Code 2.1.277 and later reads `AGENTS.md` itself when no `CLAUDE.md`,
  `.claude/CLAUDE.md` or `CLAUDE.local.md` is there or in a folder above. memgate now counts it as Claude's rule file in
  the setup report, load check, capture, size check and cleanup, and no longer asks for a `CLAUDE.md` that imports it. A
  `CLAUDE.md` that imports `AGENTS.md` works as before.
- **`CLAUDE.local.md`** counts among Claude's rule files. Projects that have one, or that have only `AGENTS.md`, are
  asked for Claude's load check once more.
- **Cleanup:** it holds back a draft that would stop Claude Code reading `AGENTS.md`, and a memory's move to an
  `AGENTS.md` that Claude Code doesn't load. It checks when it plans and again just before it applies.
- **Imports** in rule files are followed as Claude Code's docs describe: four levels deep, not when written with
  backslashes or shown as an example in code (one that runs over two lines can still be
  followed), and with escaped spaces.
- **Limits:** memgate doesn't read Claude Code's version or its "Project instructions" setting. On an older version, or
  with the setting changed or `AGENTS.md` support turned off, the report can be wrong; the load check shows it. It also
  goes by the project's top folder, so a session started in a subfolder with its own `CLAUDE.md` can load less.

## 1.16.2 (2026-12-31)

No change to how memgate works.

- **README:** the quick start covers what a practice install in an empty folder ran into: Claude Code's own first
  questions, what to ask for in the second session, and when a new memory is saved and loaded.
- **Plugin description:** says memgate is best started in a new project, and that the plugin alone installs only the
  skills.

## 1.16.1 (2026-12-31)

- **Load check:** Claude's goes out of date only when the project's `CLAUDE.md` or a file it imports (such as
  `AGENTS.md`) changes, not each time memgate saves or updates a memory. Claude load checks saved with 1.16.0 are asked
  for once more. An `AGENTS.md` that no `CLAUDE.md` imports isn't covered.

## 1.16.0 (2026-12-30)

The first public release. The version number continues from private development.

- **Corrected facts:** when you say a plain project fact has changed, memgate updates the memory by itself, archives the
  old text and tells you once, at the next session start, with how to undo it. Rules, deletions and unclear cases
  still go to a session.
- **Changed memories in an open session:** a memory the session was already shown that has since changed or been removed
  is pointed to, once, by the next message that fits it.
- **Cost:** capture's two readings run one after the other, so the second can reuse the first's prompt cache.
- **README:** starts with new projects, then adding memgate to an existing one.

**Tested on** one made-up project with ten questions, one run, which the change was designed on, so expect less
elsewhere. Only the last of its eight saves was redone with the near-final version.

| Setup | Points | Outdated answers | Cost of the ten answers |
|---|---:|---:|---:|
| memgate 1.16.0 | 19 of 19 | 0 | $0.76 |
| memgate 1.15.0 | 17 of 19 | 3 | $1.54 |
| Claude Code's own memory | 13 of 19 | 0 | $0.46 |

With the work sessions and saving included, memgate cost about 1.8 times as much as Claude Code's own memory
($6.36 against $3.47).

Limits: whether your words clearly change a fact is a model's judgment; code checks the rest. Two sessions starting at the
same moment can both show the notice.

Onboarding steps: none needed (capture does this by itself where it is on).
Cleanup files reviewed: 8f9c3969652d.

## 1.15.0 (2026-12-30)

Not released publicly; its test results are the ones in the README.

**The test behind the README's numbers.** 102 questions about five of the author's projects, written from the same
project conversations memgate searches: what was said, found, tried or decided. A second model scored each answer
against a key. Answers by Opus 5.5, run through Claude Code.

| Setup | Tries | Points | Cost per answer | Seconds | Marked outdated |
|---|---:|---:|---:|---:|---:|
| memgate 1.15.0 | 2 | 254.5 of 396 | $0.119 | 18.3 | 8 of 204 |
| Claude Code's own memory | 2 | 173.5 of 396 | $0.075 | 13.1 | 14 of 204 |
| memgate 1.14.11 (before search) | 2 | 156 of 396 | $0.074 | 12.4 | not scored the same way |
| The project's instructions or skills only | 1 | 54.5 of 198 | $0.077 | | 6 of 102 |
| None of these | 1 | 45 of 198 | $0.040 | | 8 of 102 |

Limits:

- 1.15.0 was improved on these same questions, so expect less on new ones.
- Four of the five projects had no repository in the test. In the one that had it, Claude Code's own memory scored
  higher (60 against 57.5 of 94).
- A sixth project, with its files and 12 questions memgate hadn't been improved on, two tries each: memgate 29.5 of 42
  points, Claude Code's own memory 18, project instructions only 23. The scoring model marked 6, 5 and 4 of 24 answers as
  outdated, so memgate was no better there; two of each came from one question whose key is open to argument. Its lead over instructions only is not certain with so few questions.
- A seventh project, with its files and 12 new questions, run by the `try-memgate` skill, two tries each: memgate 28.5 of
  46 points, Claude Code's own memory 8.5, no memory 8.5 ($0.111, $0.106 and $0.110 per answer). Claude wrote, answered
  and graded; a second maker's model scored the same shuffled answers 27.5, 10.5 and 11.5. That project's own memory
  held only a few notes, so it was close to having none.
- The project where Claude Code's own memory had scored higher, again, with 12 new questions, two tries each: memgate 17.5
  of 34 points, Claude Code's own memory 17.5, no memory 9.5 ($0.170, $0.104 and $0.132 per answer). A second maker's
  model scored the same shuffled answers 18, 16.5 and 13. Too close to call. The memories were built before 1.15.0's last fixes.
- It tests recalling a project's past, not ordinary coding.
- Costs are Claude Code's estimates for the answers, without memgate's background runs. `mem.py status` shows what
  those use on your machine.

**What this version adds**

- **Conflicts:** saved memories that contradict each other are found and settled in the background where capture is on.
  A change needs two judges to agree on the memory and the kind of change; the old text is archived, and the next
  session start says what changed and how to undo it. Conflicts your words don't settle stay as they are, and
  `mem.py status` lists them. The checks are model judgments: runs differ in what they find.
- **Search:** where capture is on, your messages from then on, each with the end of what the agent said before it, are
  kept in one file sessions can search.
- **Dates:** each memory shows the day you said it or the day it was last checked.
- **Quotes:** a rule is no longer lost because its quote was shortened with "...".
- **Usage:** the tokens, dollars and seconds of memgate's own model calls are logged, and `mem.py status` adds up the
  tokens and dollars.
- **Speed:** the session start's hooks and the hook after each shell command do less work.
- **Files outside the project:** memgate's rule comparison and cleanup used to read files that a project's instruction
  file, agent or skill points to outside its folder. Now they do so only where Claude Code's own approval of such
  imports was given.

Onboarding steps: none needed (the conflict check runs by itself where capture is on).
Cleanup files reviewed: 8f9c3969652d.
