"""The project's past conversations, kept where a session can search them: one file in capture's folder for
the checkout (conversations.md), newest first, each entry the owner's message and the end of what the agent said before it.
One file, with the day on every line, because a search over several files repeats each one's full path on every line it
finds: 46% of what the searches brought back in the test (2026-12-29).
Written by capture's background run, by code alone; the project's sessions read them. What capture saves as records is
what the owner asked for or stated; what a session found, tried or measured is only here. Claude Code deletes its
transcripts after cleanupPeriodDays; these files stay.

Keeping the words and searching them, rather than a model's notes on them, did best among the ways tried in memgate's
own test (2026-12-29, CHANGELOG 1.15.0). Others found the same with plain search:
https://github.com/graydeon/mousa, https://hatchery.build/blog/the-bitter-lesson-for-agent-memory; and one the
opposite, with raw transcripts: https://databricks.com/blog/memcurrent-designing-persistent-memory-production-agents."""
import re
from pathlib import Path

BEFORE = 1200  # characters of the end of what the agent last said before the message, as tested
HEAD = re.compile(r"^\d\d-\d\d-\d\d \d\d:\d\d:\d\d$", re.M | re.A)  # an entry's first line; its other lines have text after the day


def place(c: Path) -> Path:
    return c / "conversations.md"


def entry(m: dict) -> str:
    """The entry as it will be read back: no half characters; each line starts with its day, and a message's later
    lines are indented after it, so that a pasted line reading "OWNER: ..." can't pass for the start of what the owner
    said."""
    def plain(text):
        return "\n  ".join(str(text).splitlines())
    day, text = m["time"][2:10], (f"SESSION (end of its turn): {plain((m['prev'] or '')[-BEFORE:])}\n"
                                  f"OWNER: {plain(m['text'])}")
    return "\n".join([f"{day} {m['time'][11:19]}"] + [f"{day} {x}" for x in text.split("\n")]).encode(
        "utf-8", "replace").decode("utf-8") + "\n"


def keep(c: Path, messages: list, write) -> int:
    """Add the messages not in the file yet; how many. An entry already there, word for word, is the mark that it was
    kept, so a run stopped partway repeats nothing; the same words sent again ("use A", "use B", "use A") are kept each
    time, in order to the second, since the last one decides. A message whose time can't be read has no place and is left out."""
    entries = {(m["time"], entry(m)): None for m in messages  # a message copied by a fork: once
               if re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", m["time"], re.A)}
    f = place(c)
    text = f.read_text(encoding="utf-8", errors="replace") if f.is_file() else ""  # one bad byte mustn't stop them all
    at = [x.start() for x in HEAD.finditer(text)]
    was = [text[a:b].rstrip("\n") + "\n" for a, b in zip(at, at[1:] + [len(text)])][::-1]  # oldest first
    had, new, seen = {}, [], {}
    for e in was:
        had[e] = had.get(e, 0) + 1
    for _, e in entries:
        e = e.rstrip("\n") + "\n"
        seen[e] = seen.get(e, 0) + 1
        if seen[e] > had.get(e, 0):
            new.append(e)
    if new:
        top = text[:at[0] if at else len(text)]  # words someone put above the first entry stay there
        write(f, top + ("\n" if top and not top.endswith("\n") else "") + "\n".join(
            sorted(was + new, key=lambda e: e[:17])[::-1]))
    return len(new)


def at_start(c: Path) -> str:
    """For a session's start: where the conversations are and when to search them; "" when none are kept yet."""
    f = place(c)
    if not f.is_file():
        return ""
    return ("## Past conversations (memgate)\n"
            f"This project's earlier conversations are in one file, newest first: {f.as_posix()}. When a task may "
            "depend on something found, tried, decided or said before, search it with Grep (or grep) before answering. "
            "Keep what comes back small: search for words particular to the task, with head_limit 20, then Read only the "
            "lines around a match (offset, and limit 40), never the whole file; if the match isn't there, new messages moved "
            "it down: search again. Later messages win over earlier ones. "
            "Every line starts with its day; SESSION and OWNER after it say who spoke, and the indented lines that follow "
            "are the same speaker's.")
