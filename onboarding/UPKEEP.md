# Upkeep and follow-ups (1.8.0)

Upkeep keeps what onboarding sorted up to date: a message that changes or ends a saved rule must
reach that rule, and a line capture drafts must not load beside a near-copy of a saved one.
Adding a new instruction is capture's job only; upkeep and follow-ups change or retire.

## How it works
- **Capture** (session start, background) drafts the owner's new standing instructions, as before.
  A drafted line that the merge marks as partly said by a saved memgate record is not saved: it
  becomes a "hold" follow-up. A message that changes a saved record or a rule-file line becomes an
  "update", "retire" or "file" follow-up, with the owner's quoted words. One kind it makes itself
  (`capture.correct`): an update of a project fact the owner stated (kind design, for the whole project, valid
  until they change it, checked only by asking them: a topic the check names must stand word for word in the fact), when both readings ask for that one change from the same
  message, the merge, shown the message (a cut one doesn't count), is sure the owner settled it in their own words, the new
  text is one reading's own, and the record is the very file the readings saw, last written before the
  message. Two changes to one record still waiting in capture's drafts, or a message a session settled
  before, go to a session. The old text is archived, the source becomes the message's day, and the next
  session start tells the owner once, with how to undo it.
- **PreCompact** asks the compaction summary to end each owner message that adds to, narrows,
  contradicts or ends a loaded rule or memory with `[memgate-change]`. The rest of the summary is
  unchanged.
- **PostCompact** keeps a marked message only when its words match one message the owner typed in
  the transcript (a mark that matches none, or two different messages, is dropped) and writes it as a
  "check" follow-up; when the store stays locked past its 15-second wait, they are parked in
  `followup/pending/` and the next Stop adds them. Text the owner pasted into a message is part of that message: the session is told
  to judge only the owner's own words.
- **Stop**: when the session ends its turn and this checkout has open follow-ups it hasn't shown this
  session, it blocks once with the list: each item's quoted words, message id, the saved text and the
  exact command. The session judges each from the owner's words, then changes it (a record not sourced
  to the owner), proposes it (an owner record: the owner's approval box), asks the owner (a rule file
  line), or leaves it, and runs `mem.py settle --id ID --outcome ...`. An item stays open until settled;
  a later session sees it once. A retirement whose record is already gone settles itself; an item whose
  record changed stays open and is shown with the current text.
- Where PreCompact, PostCompact and Stop aren't all registered, upkeep at compaction pastes the owner's
  messages with their closest rules, as in 1.7.

- **Conflicts between saved memories** (`settle.py`, after each capture run, only when a memory changed
  since the last check): two readings look for two memories a session can't both follow, and two more
  calls judge each pair found. When both judges pick a change to the same memory, memgate makes it
  without asking, the owner's own rules included: the specific case becomes the general rule's
  exception, or the replaced memory is narrowed or retired. The old text is archived and the next
  session start tells the owner once, with how to undo it; an undone settlement isn't made again while
  the other memory says the same. If the memory an exception was written for is later retired, changed or expires,
  the same two judges decide whether the exception goes. When the owner's words don't show which memory they want, both stay as
  they are and `mem.py status` lists the pair. Rule files (CLAUDE.md, AGENTS.md) aren't compared, and a
  session already open keeps the text it loaded.

Follow-ups are files in `<store>/followup/<id>.json`. A message capture and compaction both found is
asked about once.

## Walkthrough (what you'd see)
Your project's memgate record says "Save every report in the reports/ folder." Late in a long session
you type "stop saving reports in reports/; put them in docs/reports/ from now on." When the context
compacts, the summary marks that message; memgate checks you typed it and files a follow-up. When the
session next finishes a reply, it continues once instead: it tells you that the saved rule says
reports/, proposes the update, and your approval box opens. You approve or decline; the follow-up is
settled either way and doesn't come back. If that session ends first, the next session in this project
gets it once at the end of its first reply, with your message's id, so it can find your words in the
earlier transcript.

Tested 2026-12-07 in a sandbox (claude -p, Opus 5.5), one run each: the summary marked the 3 messages
that changed a loaded rule (two CLAUDE.md lines, one memory), 2 that added new rules, and none of the
pasted text; each became a follow-up; Stop blocked once per session; a new session found the quote in the
earlier transcript and proposed the update. Capture on the same messages queued the same 3 changes and
saved the 2 new rules, with no copy of the memory. On one project's 2026-12-07 batch, save() held 4 of
the 15 lines 1.7.8 saved: 2 real near-copies, 1 that adds to a saved rule, 1 distinct fact (a false hold; the session can
save it on its own). Not tested: an interactive session, Stop with several follow-ups across checkouts,
and how often a session leaves a real change "unchanged".

## Turning it off
Remove the PreCompact, PostCompact and Stop entries that run `hook.py` from the project's
`.claude/settings.local.json` (or settings.json). Upkeep at compaction then works as in 1.7. Nothing
turns them back on by itself; `mem.py settings` prints the full block.
