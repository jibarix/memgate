"""Capture: read the owner's messages that no capture run has read yet and draft the instructions they meant
to keep, then check each drafted line (passes) and save the ones that pass as rules of this project (save),
with no step for the owner. A message that changes a saved project fact updates it the same way where both
readings and the merge agree (agreed, correct); other changes to what is saved are left for a session
(followup.py). Lines that don't pass stay in the closed drafts with the reason. mem.py
capture-answer answers a line in a file still in open/ (one a stopped run left there). This is memgate's only path for instructions given in
sessions that nothing saved.

Only in a checkout where the owner turned it on (mem.py onboarding-set --capture on, their approval box), and
only from the start they gave (--unsaved-from). hook.py session-start starts it in the background at each
session start; it reads what earlier sessions left, so a session that crashed or whose window was closed is
read too (the pattern Codex's and Gemini CLI's memory pipelines use: work at the next start, not at exit,
where Claude Code gives a hook 1.5 seconds). By hand: py -3.13 -I capture.py --cwd P.

Each batch of messages is read twice and merged: three claude -p calls, one after another (the second reading
sends the same text, so it can pay the lower cached price), with no tools, no MCP servers, no
hooks and no saved session, run from the store's capture/work folder so their own transcripts can't become
owner messages. Every answer is JSON, checked against the batch before anything is kept. A batch is marked
read (by message id) only after its drafts are written; a batch that fails stays unread and is tried again
at the next start, and the batches before it stay done. Expectations the owner voiced only once are kept
(capture/<checkout>/once.json) and shown to later readings, so a repeat in another session is caught.

Before the readings, each run also keeps the conversations themselves where sessions can search them (talks.py)."""
import datetime as dt, hashlib, json, os, re, shlex, shutil, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHUNK = 1_600_000      # characters per claude -p call, prompt included: a test read 1,666,963 in one call
ONCE_MAX = 200_000     # characters of earlier single occasions shown to a reading, newest kept
READING_MAX = 512_000  # characters one reading can return at most: 128,000 output tokens (Claude Code's cap for a model
                       # it doesn't know; https://code.claude.com/docs/en/env-vars.md) at about 4 characters each
TIMEOUT = 3600         # seconds per claude -p call
FAILS = 3              # as the cleanup's (optimize.FAILS, the owner's choice): stop after 3 failed runs in a row, tell once
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

FORMAT = """Answer with JSON only, no other text, in this shape:
{"lines": [{"kind": "rule", "tier": 1, "instruction": "when X, do Y", "why": "why it is in this tier", "quotes": [{"id": "a message id", "words": "the owner's words"}]}],
 "once": [{"id": "a message id", "expectation": "one sentence", "words": "the owner's words"}],
 "changes": [{"record": "a memgate record key, or empty", "file": "a rule file path, or empty", "line": "that file line's text, or empty", "op": "update", "text": "the whole new text (for update)", "why": "...", "quotes": [{"id": "a message id", "words": "the owner's words"}]}]}
Use only message ids shown below. {"lines": [], "once": [], "changes": []} is a valid answer when nothing qualifies."""

READER = """Below are messages the owner typed in one project's Claude Code sessions, each with its id, time and the end of the agent turn it answered. Before them, under "Earlier single occasions", are expectations the owner voiced once in messages read earlier.

Find instructions the owner meant to keep for this project. Save nothing by default. Sort each into a tier:

Tier 1, stated as lasting: the owner said, even once, that it should govern future work, with or without the word "remember" ("remember", "always", "from now on", "every time", "never", "until I say otherwise").
Tier 2, recurring: the same expectation came up on separate occasions, without being stated as lasting. Count occasions, not messages: several reminders about one unfinished task are one occasion; the same request about two different tasks are two. Corrections and complaints that something wasn't done count, and so does a routine set up once and asked for again later. An earlier single occasion that these messages repeat counts: quote both. Most occasions first.
Tier 3, other: anything else that reads as lasting but whose scope is unclear.

A one-time request is not an instruction. Each line: the instruction in one sentence with the trigger it applies to ("when X, do Y"), the owner's words quoted with each message's id, and why it is in its tier.

Facts: what the owner said this project is or has settled for it, in their own words: its purpose, its data sources, the methods or choices they fixed for it ("our goal is...", "we use X", "this is calculated monthly"). Not a request for one task, not a guess. Put each in "lines" with "kind": "fact" and tier 1, the fact in one sentence as "instruction", keeping any limit they gave ("for now"). Instructions have "kind": "rule".

Under "once", list each expectation that came up on only one occasion in these messages and would be tier 2 if it came up again: not a tier 1 line, not a one-time request.

Changes: after the messages, under "What sessions here load", are the memgate records and rule files every session here loads. Where the owner says, in their own words, that one of them is wrong, outdated or finished, or should change for good, list it under "changes": for a record, its key as "record"; for a rule file line, the file's path as "file" and the line's text as "line". "op" is "update", with the whole new text as "text", or "retire" for a record that should go. Quote the owner's words with the message id. A request for one task is not a change. An instruction that only adds to a record without changing what it says is a line, not a change.

""" + FORMAT + "\n\n"

MERGE = """Below are two independent readings (A and B) of the same owner messages, as JSON. After them: what this project's sessions load or can use, in kinds, and the lines earlier drafts offered the owner with the owner's answer.

Merge A and B into one list in the same tiers. Every line in either reading goes in once; where both have it, keep the higher tier and all quotes. Keep each line's "kind" (rule or fact); where the readings differ on it, make it a rule with the tier of the reading that called it a rule. Then, for each line:
- Rule files and memgate records are loaded by every session here. If they already say the whole line, drop it. If they say part of it, keep the line and put where that part is said (file or record key) in "covered".
- Subagent definitions and skills: their text applies only when that subagent runs or that skill is used. Don't drop a line for one; name the file that says it in "covered".
- Past decisions (records held for the owner, retired or superseded): don't drop a line for one; name it in "past".
- Earlier drafted lines: drop a line the owner already answered, that was saved, or that still waits for an answer, unless one of its quotes is from a later message that changes it; then keep it and name the earlier line in "past". Don't drop a line for an earlier one marked "not saved"; name it in "past".
Merge the two "once" lists the same way, leaving out one that is now a line. Merge the two "changes" lists: each change once, with all its quotes; where they differ on the new text, copy the one closer to the owner's words exactly.
For each change to a record, reread the owner's messages under "Messages the changes quote" and give "sure": true only when all of this holds, else false: both readings found this change and mean the same by it; the owner says it in their own words as settled from now on (not a question, an idea, a what-if, something for one task or one day, or text they pasted or quoted from someone else); and "text" says what the owner said and keeps every other fact, limit and condition the record has.

Answer with JSON only, no other text, in this shape:
{"lines": [{"kind": "rule", "tier": 1, "instruction": "when X, do Y", "why": "...", "quotes": [{"id": "...", "words": "..."}], "covered": "", "past": ""}],
 "once": [{"id": "...", "expectation": "...", "words": "..."}],
 "dropped": [{"instruction": "...", "reason": "where it is said, or which earlier line"}],
 "changes": [{"record": "", "file": "", "line": "", "op": "update", "text": "...", "why": "...", "sure": false, "quotes": [{"id": "...", "words": "..."}]}]}
Use only message ids from the readings. Empty lists are valid.

"""


class Stopped(Exception):
    """The owner turned capture off or changed where it starts while a run was going."""


class Bad(Exception):
    """A model's answer isn't the JSON asked for, or names messages outside the batch."""


def load():
    sys.path.insert(0, str(HERE))
    import mem
    return mem, mem.onboarding_steps()


def folder(d: Path, key: str, make: bool = True) -> Path:
    """This checkout's capture folder: each worktree has its own drafts, log and lock. make=False only names it."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", key).strip("-")[-40:]
    c = d / "capture" / f"{slug}-{hashlib.sha256(key.encode()).hexdigest()[:8]}"
    if not make:
        return c
    for sub in ("open", "closed", "runs"):
        (c / sub).mkdir(parents=True, exist_ok=True)
    (d / "capture" / "work").mkdir(parents=True, exist_ok=True)
    return c


def mem_command(rest: str) -> str:
    """mem.py as installed, then `rest`: the one form the approval guard (hook.py) takes, so a session can run it as
    shown. Paths in `rest` go through shlex.quote, as the guard reads them back with shlex."""
    from runner import command
    return f"{command(HERE / 'mem.py')} {rest}"


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


FAILED_HERE = []  # this process's "failed" rows: a run that logs one has failed, whatever it did besides
UNKEPT = []  # this run could not keep some conversations: said in its outcome, for mem.py status


def log(c: Path, outcome: str, n: int = 0, detail: str = "", cap: int | None = 500):
    """cap=None for a saved row: the session start reads its keys back, so none may be cut. Every line break
    (any that str.splitlines splits on) and tab becomes a space, so one row stays one line."""
    if outcome == "failed":
        FAILED_HERE.append(detail)
    with open(c / "log.tsv", "a", encoding="utf-8") as fh:
        fh.write(f"{now()}\t{outcome}\t{n}\t{' '.join(detail.split())[:cap]}\n")


def streak(c: Path, since: str) -> dict:
    """Capture's failed runs in a row here, kept in streak.json and changed only under the run lock:
    {"since": when capture was switched on (switching it on again starts a new count), "failed": n,
    "last": [time, detail] of the last failure, "running": when the run holding the lock began}.
    The log stays for reading; the count no longer comes from it."""
    try:
        s = json.loads((c / "streak.json").read_text(encoding="utf-8"))
    except FileNotFoundError:  # none yet (memgate 1.14.5 or older): start from the count its log gave
        rows = logged_streak(c, since)
        return {"since": since, "failed": len(rows), **({"last": [rows[0][0], rows[0][3]]} if rows else {})}
    except (OSError, ValueError):
        s = {}
    if not isinstance(s, dict) or s.get("since") != since:
        return {"since": since, "failed": 0}
    return s


def logged_streak(c: Path, since: str) -> list:
    """1.14.5's count, from the log: the failed rows at its end logged after `since`, newest first (an "unreadable"
    row neither counts nor ends it). Read only where streak.json isn't there yet, so an upgrade keeps a stop."""
    try:
        rows = [ln.split("\t") for ln in (c / "log.tsv").read_text(encoding="utf-8").splitlines()]
    except OSError:
        return []
    out = []
    for r in reversed(rows):
        if len(r) > 1 and r[1] == "unreadable" and r[0] > since:
            continue
        if len(r) < 4 or r[1] != "failed" or r[0] <= since:
            break
        out.append(r)
    return out


def failures(c: Path, since: str) -> tuple:
    """(failed runs in a row since capture was last switched on, [time, detail] of the last), read without the lock."""
    s = streak(c, since)
    return int(s.get("failed") or 0), list(s.get("last") or [])


def ended(c: Path, s: dict, failed: str | None) -> dict:
    """A run's one outcome, under the run lock: a failure adds one, anything else ends the streak."""
    s.pop("running", None)
    if failed is None:
        s["failed"], s["last"] = 0, []
    else:
        s["failed"], s["last"] = int(s.get("failed") or 0) + 1, [now(), " ".join(failed.split())[:300]]
    write(c / "streak.json", json.dumps(s, ensure_ascii=False))
    return s


def admitted(c: Path, since: str) -> dict:
    """The streak as a run holding the lock finds it. A run that began and never ended (killed, or the machine
    went down) counts as failed: its calls were made."""
    s = streak(c, since)
    if s.get("running"):
        why = f"the run begun {s['running']} ended without finishing (stopped from outside, or the machine went down)"
        log(c, "failed", 0, why)
        s = ended(c, s, why)
    return s


def last_log(c: Path) -> list:
    try:
        rows = (c / "log.tsv").read_text(encoding="utf-8").splitlines()
        return rows[-1].split("\t") if rows else []
    except OSError:
        return []


def write(f: Path, text: str):
    """Whole or not at all: a reader never sees half a file."""
    tmp = f.with_name(f".{f.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, f)


def take_lock(f: Path):
    """The run lock: held by this process's open file and released by the system when the process ends, so a
    run that dies leaves no lock behind and a live run's lock can't be taken. None if another run holds it."""
    fh = open(f, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def snapshot(steps, d: Path, key: str) -> str:
    """What the owner approved for this checkout: its capture setting and its start."""
    s = steps.load(d)
    return json.dumps([s.get("capture", {}).get(key), s.get("unsaved", {}).get(key, {}).get("from")], sort_keys=True)


def still(steps, d: Path, key: str, snap: str):
    if snapshot(steps, d, key) != snap:
        raise Stopped("capture was turned off or its start changed during the run; stopped before the next call")


def fit(m: dict) -> dict:
    """A message too long for a quarter of a call is cut, saying so."""
    cap = CHUNK // 4
    if len(m["text"]) <= cap:
        return m
    return dict(m, cut=True, text=m["text"][:cap] + f"\n[... {len(m['text']) - cap} characters cut by memgate]")


def messages_text(msgs: list) -> str:
    out = []
    for m in msgs:
        out += [f"## {m['id']} | {m['time'][:16]} | session {m['session'][:8]}",
                "Agent turn it answered (end):", *(f"> {x}" for x in (m["prev"] or "(none)").splitlines()),
                "Owner:", *(f"    {x}" for x in m["text"].splitlines()), ""]
    return "\n".join(out)


def labels(part: list, once: list) -> tuple:
    """(label -> id, id -> label): m1, m2... for this batch's messages, o1, o2... for earlier single occasions."""
    short, back = {}, {}
    for lab, real in [*((f"m{i}", m["id"]) for i, m in enumerate(part, 1)),
                      *((f"o{i}", o.get("id")) for i, o in enumerate(once, 1))]:
        if real not in back:
            short[lab], back[real] = real, lab
    return short, back


def once_text(once: list) -> str:
    """Earlier single occasions, newest first, up to ONCE_MAX characters."""
    out, size = [], 0
    for o in sorted(once, key=lambda o: o.get("time", ""), reverse=True):
        line = f"- {o.get('id')} | {o.get('time', '')[:10]} | {o.get('expectation', '')} | \"{o.get('words', '')}\""
        if size + len(line) > ONCE_MAX:
            break
        out.append(line)
        size += len(line) + 1
    return "# Earlier single occasions\n\n" + ("\n".join(out) or "(none)") + "\n\n# Messages\n\n"


STEPS = {READER[:40]: "capture: reading", MERGE[:40]: "capture: merge"}


def chunks(msgs: list, room: int) -> list:
    out, cur, size = [], [], 0
    for m in msgs:
        n = len(m["text"]) + len(m["prev"]) + 200
        if cur and size + n > room:
            out.append(cur)
            cur, size = [], 0
        cur.append(m)
        size += n
    return out + ([cur] if cur else [])


def step_of(text: str) -> str:
    """Which call this is, by the instructions it starts with (settle.py adds its own)."""
    return next((name for start, name in STEPS.items() if text.startswith(start)), "other")


def result_of(raw: str) -> dict:
    """claude -p's JSON result: an object, or a list of messages whose last result is it. {} if it isn't one."""
    try:
        r = json.loads(raw)
    except ValueError:
        return {}
    if isinstance(r, list):
        r = next((x for x in reversed(r) if isinstance(x, dict) and x.get("type") == "result"), {})
    return r if isinstance(r, dict) else {}


def claude(text: str, work: Path) -> str:
    """One tool-less, hook-less claude -p call; its answer, or an exception. Its tokens and dollars go in the
    store's usage.tsv (runs.usage), a failed call's too."""
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("claude isn't on PATH")
    t0 = time.time()
    load()  # puts memgate's folder on sys.path
    import runs
    out, code = {}, "stopped"  # a call that timed out: no figures came back
    try:
        r = subprocess.run([exe, "-p", "--tools", "", "--strict-mcp-config", "--no-session-persistence",
                            "--output-format", "json", "--settings", json.dumps({"disableAllHooks": True})],
                           input=text.encode("utf-8"), capture_output=True, cwd=work, timeout=TIMEOUT,
                           creationflags=NO_WINDOW,
                           # the cache only serves the twin call right after, and the 1-hour one costs more to write:
                           # https://code.claude.com/docs/en/prompt-caching
                           env={**os.environ, "FORCE_PROMPT_CACHING_5M": "1"})
        out = result_of(r.stdout.decode("utf-8", "replace"))
        code = r.returncode or int(bool(out.get("is_error")))
    except OSError:  # it never started: no call to count
        code = None
        raise
    finally:
        if code is not None:
            runs.usage(Path(work).parent.parent, step_of(text), out, time.time() - t0, code)
    said = out.get("result")
    if r.returncode != 0 or out.get("is_error") or not isinstance(said, str):
        why = r.stderr.decode("utf-8", "replace").strip() or str(said or "no answer")
        raise RuntimeError(f"claude -p exit {r.returncode}: {why[-300:]}")
    return said.strip()


def parse(text: str, ids: set, merged: bool) -> dict:
    """The answer as checked JSON: lines with a tier, an instruction and quotes from these messages, and single
    occasions from them. Raises Bad otherwise; an empty list is a valid answer."""
    a, b = text.find("{"), text.rfind("}")
    try:
        r = json.loads(text[a:b + 1]) if a >= 0 and b > a else None
    except ValueError:
        r = None
    if not isinstance(r, dict) or not isinstance(r.get("lines"), list) or not isinstance(r.get("once", []), list):
        raise Bad(f"not the JSON asked for: {text[:200]!r}")

    def s(x):
        return isinstance(x, str) and x.strip()
    for ln in r["lines"]:
        qs = ln.get("quotes") if isinstance(ln, dict) else None
        if (not isinstance(ln, dict) or ln.get("tier") not in (1, 2, 3) or not s(ln.get("instruction"))
                or ln.get("kind", "rule") not in ("rule", "fact")
                or not isinstance(qs, list) or not qs
                or not all(isinstance(q, dict) and q.get("id") in ids and isinstance(q.get("words"), str) for q in qs)):
            raise Bad(f"a line without a tier, an instruction, or quotes from these messages: {str(ln)[:200]}")
    for o in r.get("once", []):
        if not isinstance(o, dict) or o.get("id") not in ids or not s(o.get("expectation")):
            raise Bad(f"a single occasion without an expectation or a message id from these messages: {str(o)[:200]}")
    if merged and not isinstance(r.get("dropped", []), list):
        raise Bad("\"dropped\" isn't a list")
    if not isinstance(r.get("changes", []), list):
        raise Bad("\"changes\" isn't a list")
    for ch in r.get("changes", []):
        qs = ch.get("quotes") if isinstance(ch, dict) else None
        if (not isinstance(ch, dict) or ch.get("op") not in ("update", "retire")
                or not (s(ch.get("record")) or s(ch.get("file")))
                or (ch.get("op") == "update" and not s(ch.get("text")))
                or not isinstance(qs, list) or not qs
                or not all(isinstance(q, dict) and q.get("id") in ids and isinstance(q.get("words"), str) for q in qs)):
            raise Bad(f"a change without a record or file, an op, its new text, or quotes from these messages: {str(ch)[:200]}")
    return r


def rule_line_found(steps, top: Path, file: str, line: str) -> bool:
    """Whether file is a rule file this checkout's sessions load and has this line, whole (marks and spacing aside)."""
    import os, re
    # a whole line, list or heading marks and spacing aside; only the local files loaded_text read are opened,
    # and the proposed path is compared as text, never touched itself (it could name a share)
    norm = lambda t: " ".join(re.sub(r"^\s*(?:[-*+>#]+|\d+[.)])\s*", "", str(t)).split())
    key = lambda p: os.path.normcase(os.path.normpath(str(p)))
    try:
        want = key(file if Path(file).is_absolute() else top / file)
        for f in [*steps.rule_inputs(top, "claude")[0], Path.home() / ".claude" / "CLAUDE.md"]:
            if key(f) != want or steps.is_remote(str(f)) or not norm(line):
                continue
            rows, want_line = [], norm(line)
            for x in f.read_text(encoding="utf-8", errors="replace").splitlines():
                # an indented line after a line of text continues it (a wrapped list item), unless it starts its own
                if rows and rows[-1].strip() and x[:1].isspace() and x.strip() and norm(x) == " ".join(x.split()):
                    rows[-1] += " " + x
                else:
                    rows.append(x)
            for i in range(len(rows)):  # whole lines, one or a wrapped run of them
                run = ""
                for x in rows[i:]:
                    run = norm(f"{run} {norm(x)}") if run else norm(x)
                    if run == want_line:
                        return True
                    if len(run) >= len(want_line) or not run:
                        break
            return False
    except (OSError, ValueError):
        pass
    return False


def loaded_text(mem, steps, d: Path, top: Path, c: Path) -> str:
    """What the checkout's sessions load or can use, by kind, and the lines earlier drafts offered."""
    parts = ["## Rule files every session here loads"]
    files, _ = steps.rule_inputs(top, "claude")
    for f in [*files, Path.home() / ".claude" / "CLAUDE.md"]:
        if steps.is_remote(str(f)):  # rule_inputs already leaves out the project's own; not opened, not sent
            parts.append(f"### {f}\n(not read: on another machine, or can't tell)")
            continue
        try:
            parts.append(f"### {f}\n{f.read_text(encoding='utf-8', errors='replace')}")
        except OSError:
            pass
    parts.append("## memgate records every session here loads")
    for r in mem.load_all(d).values():
        if "_error" not in r:
            parts.append(f"- {r.get('key')} ({r.get('kind')}): {r.get('statement', '')}")
    parts.append("## Subagent definitions and skills sessions here can use (full text)")
    for f in __import__("nearby").agent_files(top):
        if steps.is_remote(str(f)):
            continue
        try:
            parts.append(f"### {f}\n{f.read_text(encoding='utf-8-sig', errors='replace')}")
        except OSError:
            pass
    parts.append("## Past decisions: records held for the owner, retired or superseded (not loaded)")
    for sub, what in (("quarantine", "held"), ("archive", "retired or superseded")):
        for r in mem.load_all(d, sub).values():
            if "_error" not in r:
                parts.append(f"- {r.get('key')} ({what}): {r.get('statement', '')}")
    parts.append("## Lines earlier drafts offered, with the owner's answer")
    for f in sorted([*(c / "open").glob("*.json"), *(c / "closed").glob("*.json")]):
        try:
            for i, ln in enumerate(json.loads(f.read_text(encoding="utf-8"))["lines"], 1):
                st = (ln.get("answer") or (f"saved as {ln['saved']}" if ln.get("saved") else "")
                      or (f"not saved: {ln['skip']}" if ln.get("skip") else "") or "waiting")
                parts.append(f"- {f.stem} line {i} ({st}): {ln.get('instruction')}")
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return "\n\n".join(parts)


UNMATCHED = "[the reading's quote isn't in this message; its start is shown]"


def squash(t: str) -> str:
    return " ".join(str(t).split()).casefold()


def own_words(words: str, src: str) -> str:
    """The quote as the message has it, or "" when it isn't there. A quote shortened with "..." is found by its
    pieces, in their order, and given back with what was left out: that may be the "not" that turns it around."""
    if squash(words) and squash(words) in squash(src):
        return words
    text = " ".join(str(src).split())
    low = "".join(c.casefold() if len(c.casefold()) == 1 else c for c in text)  # as long as text: places match
    start, at = None, 0
    for p in [p for p in map(squash, re.split(r"\.{3,}|…", str(words))) if p]:
        i = low.find(p, at)
        if i < 0:
            return ""
        start, at = i if start is None else start, i + len(p)
    return "" if start is None else text[start:at]


def clean(ln: dict, said: dict, times: dict) -> dict:
    """A drafted line with only the fields asked for (an answer comes only from the owner, by capture-answer),
    each quote checked against the message it names: words not in it are replaced by its start, saying so."""
    def quote(q):
        src = said.get(q["id"], "")
        words = own_words(q.get("words", ""), src)
        if not words:
            words = src[:300] + ("…" if len(src) > 300 else "") + " " + UNMATCHED
        return {"id": q["id"], "words": words, "time": times.get(q["id"], "")}
    out = {"tier": ln["tier"], "instruction": ln["instruction"], "why": str(ln.get("why", "")),
           "quotes": [quote(q) for q in ln["quotes"]]}
    if ln.get("kind") == "fact":
        out["kind"] = "fact"
    for k in ("covered", "past"):
        if isinstance(ln.get(k), str) and ln[k].strip():
            out[k] = ln[k]
    return out


def render(name: str, key: str, draft: dict) -> str:
    """The drafts file the owner reads: each line numbered, with its tier, quotes, dates and answer."""
    out = [f"# Drafted instructions, {key} ({name})", "",
           f"From {draft['count']} owner message(s), {draft['first'][:16]} to {draft['last'][:16]} UTC, read twice "
           "by claude -p and merged. Then each line was checked: a quote not found in its message doesn't count; "
           "a tier 1 line is saved with one quote found, a tier 2 line with quotes found on two different days, "
           "a tier 3 line isn't saved; a fact the owner stated about the project is saved with one quote found, as "
           "a design record that holds until the owner changes it. Saved lines are memgate records of this project "
           "(shown as [saved: key]).",
           ""]
    for i, ln in enumerate(draft["lines"], 1):
        mark = (f"  [saved: {ln['saved']}]" if ln.get("saved") else f"  [not saved: {ln['skip']}]" if ln.get("skip")
                else f"  [{ln['answer']}" + (", applied" if ln.get("applied") else "") + "]" if ln.get("answer") else "")
        head = "Fact" if ln.get("kind") == "fact" else f"Tier {ln['tier']}"
        out += [f"## {i}. {head}: {ln['instruction']}{mark}",
                *(f"- \"{q['words']}\" ({q.get('time', '')[:10]})" for q in ln["quotes"]),
                f"- Why: {ln.get('why', '')}"]
        out += [f"- Already said in part: {ln['covered']}"] if ln.get("covered") else []
        out += [f"- Past decision: {ln['past']}"] if ln.get("past") else []
        out.append("")
    if draft.get("changes"):
        out += ["## Changes to what is saved (made where marked updated, else for a session to settle)"]
        for ch in draft["changes"]:
            mark = "[updated]" if ch.get("applied") else f"[queued: {ch['queued']}]" if ch.get("queued") else f"[not queued: {ch['skip']}]" if ch.get("skip") else ""
            out += [f"- {ch['op']} {ch['record'] or ch['file'] + ': ' + ch['line']}: {ch['text']} {mark}",
                    *(f"  - \"{q['words']}\" ({q.get('time', '')[:10]})" for q in ch["quotes"])]
        out.append("")
    if draft.get("dropped"):
        out += ["## Dropped", *(f"- {x.get('instruction', '')}: {x.get('reason', '')}" for x in draft["dropped"]
                                if isinstance(x, dict)), ""]
    return "\n".join(out)


def run(cwd: str, skip: str = "", skip_file: str = "", skip_upto: int = -1) -> str:
    """One capture run (see _run), counted in the store's runs.tsv whatever it finds (runs.py), a crash too. A
    failure is counted by its kind only: its text can quote the owner's messages, and stays in capture's log. A
    start row comes first, so a run killed before its end still shows."""
    said, rid, d = None, "", None
    try:
        mem, _ = load()  # also puts memgate's folder on sys.path
        import runs
        d = mem.store_path(cwd)
        if mem.has_store(d):
            rid = runs.start(d, "capture")
        else:
            d = None
    except Exception:  # noqa: BLE001 - counting never stops the work it counts
        pass
    try:
        said = _run(cwd, skip, skip_file, skip_upto)
        try:  # saved memories that conflict (settle.py); its failures are its own, never capture's
            import settle
            found = settle.run(cwd)
            if found not in settle.QUIET:
                said += f"; conflicts: {found}"
        except Exception as e:  # noqa: BLE001
            said += f"; conflicts: failed: {type(e).__name__}"
        return said
    finally:
        outcome = said if said is not None else f"crashed ({type(sys.exc_info()[1]).__name__})"
        if outcome.startswith("failed"):
            outcome = "failed (the reason is in capture's log)"
        try:
            mem, steps = load()  # also puts memgate's folder on sys.path
            import runs
            d = d or mem.store_path(cwd)  # the store its start went to, so the pair stays together
            if mem.has_store(d):
                runs.record(d, "capture", outcome, checkout=str(steps.checkout(cwd)), rid=rid)
        except Exception:  # noqa: BLE001 - counting never stops the work it counts
            pass


def _run(cwd: str, skip: str = "", skip_file: str = "", skip_upto: int = -1) -> str:
    """skip: the session whose compaction began this run; skip_file, its transcript, and skip_upto, that file's
    size when the hook ran. Its messages since its previous compaction wait for a later start: the session itself
    is shown them now (upkeep) and may write one into a rule file, which a later run then sees. Its messages in
    that file before the previous compaction came up at an earlier one, so they are read; without the file and
    size, none of the session's are."""
    mem, steps = load()
    d = mem.store_path(cwd)
    if not mem.has_store(d):
        return "no memgate store here"
    top = steps.checkout(cwd)
    key = str(top)
    snap = snapshot(steps, d, key)  # what the owner approved, read once: every later check compares with it
    if not (json.loads(snap)[0] or {}).get("on"):
        return "capture is off here"
    c = folder(d, key)
    lock = take_lock(c / ".lock")
    if lock is None:
        return "a capture run is already going"
    try:
        s = admitted(c, str((json.loads(snap)[0] or {}).get("since") or ""))
        if s["failed"] >= FAILS:  # checked again under the lock: a run queued behind the last failure calls nothing
            return f"capture is stopped here after {FAILS} failed runs in a row; switching it on again restarts it"
        s["running"] = now()
        write(c / "streak.json", json.dumps(s, ensure_ascii=False))
        FAILED_HERE.clear()
        UNKEPT.clear()
        was = s["failed"]
        try:
            said = read_new(mem, steps, d, top, c, snap, skip, skip_file, skip_upto)
            if UNKEPT:  # first: the outcome is cut at 200 characters, and a drafts folder's path can take them all
                said = "some conversations weren't kept (the reason is in capture's log); " + said
            if not (steps.load(d).get("capture", {}).get(key) or {}).get("on"):
                said += "; capture was turned off, so nothing was saved"
            else:
                said += save(mem, d, key, c)
        except Stopped as e:  # the owner changed the setting: not a failure
            log(c, "stopped", 0, str(e))
            s.pop("running", None)
            write(c / "streak.json", json.dumps(s, ensure_ascii=False))
            return str(e)
        except Exception as e:  # noqa: BLE001 - logged; the batch stays unread, so the next run tries it again
            log(c, "failed", 0, f"{type(e).__name__}: {e}")
            said = f"failed: {e}"
        ended(c, s, FAILED_HERE[-1] if FAILED_HERE else None)
        if was and not FAILED_HERE:  # the log's last row says the streak ended
            log(c, "read", 0, said[:300])
        return said
    finally:
        lock.close()


def finish(steps, d: Path, key: str, c: Path, p: dict, keep_ids=None):
    """A batch's writes, from its pending record (under mem.Lock): drafts not already written (the owner may
    have answered them), the single occasions, then its ids marked read; then the record goes."""
    on_disk = [c / s / f"{p['stamp']}.json" for s in ("open", "closed") if (c / s / f"{p['stamp']}.json").exists()]
    if (p["draft"]["lines"] or p["draft"].get("changes")) and not on_disk:
        write(c / "open" / f"{p['stamp']}.json", json.dumps(p["draft"], ensure_ascii=False, indent=1))
        write(c / "open" / f"{p['stamp']}.md", render(p["stamp"], key, p["draft"]))
    for f in on_disk:  # stopped between the two writes, or answered since: the json, with any answers, rules
        if not f.with_suffix(".md").exists():
            write(f.with_suffix(".md"), render(p["stamp"], key, json.loads(f.read_text(encoding="utf-8"))))
    write(c / "once.json", json.dumps(p["once"], ensure_ascii=False, indent=1))
    state = steps.load(d)
    mine = state.setdefault("unsaved", {}).setdefault(key, {})
    seen = set(mine.get("reviewed", [])) | set(p["read"])
    if keep_ids is not None:  # an id whose transcript is gone can't come back; one unreadable now might
        seen &= keep_ids | set(p["read"])
    mine["reviewed"] = sorted(seen)
    steps.save(d, state)
    (c / "pending.json").unlink()


def pending_ok(p) -> bool:
    """A pending record as finish() writes it: a stamp safe as a file name, a draft with lines, lists of
    occasions and of message ids."""
    return (isinstance(p, dict) and isinstance(p.get("stamp"), str)
            and re.fullmatch(r"\d{4}-\d\d-\d\dT\d{6}Z-[0-9a-f]{4}", p["stamp"]) is not None
            and isinstance(p.get("draft"), dict) and isinstance(p["draft"].get("lines"), list)
            and isinstance(p.get("once"), list) and all(isinstance(o, dict) for o in p["once"])
            and isinstance(p.get("read"), list) and all(isinstance(i, str) for i in p["read"]))


def judged(path: Path, upto: int) -> set:
    """Ids of a transcript's rows before its latest compaction boundary within its first `upto` bytes, its size
    when the start hook ran. The hook runs before Claude Code writes the boundary of the compaction that started
    it (upkeep.segment), so these rows came before an earlier compaction; the rows after it are the stretch
    upkeep is showing now. Bytes written after the hook ran (this compaction's boundary among them) are left
    out, so a run that reads the file later doesn't take that stretch as read."""
    done, cur, left = set(), set(), upto
    try:
        with path.open("rb") as fh:
            while left > 0:
                raw = fh.readline(left)  # one row at a time, never past the size
                if not raw:
                    break
                left -= len(raw)
                try:
                    r = json.loads(raw.decode("utf-8-sig", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(r, dict):
                    continue
                if r.get("type") == "system" and r.get("subtype") == "compact_boundary":
                    done |= cur
                    cur = set()
                elif isinstance(r.get("uuid"), str):
                    cur.add(r["uuid"])
    except OSError:
        return set()
    return done


def read_new(mem, steps, d: Path, top: Path, c: Path, snap: str, skip: str = "", skip_file: str = "",
             skip_upto: int = -1) -> str:
    key = str(top)
    still(steps, d, key, snap)
    if (c / "pending.json").is_file():  # a run stopped between a batch's writes: finish them, call nothing
        with mem.Lock(d):
            still(steps, d, key, snap)
            try:
                p = json.loads((c / "pending.json").read_text(encoding="utf-8"))
            except ValueError:
                p = None
            if pending_ok(p):
                finish(steps, d, key, c, p)
            else:  # kept for the owner, nothing written from it; its messages are read again
                bad = c / f"pending.damaged-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
                os.replace(c / "pending.json", bad)
            snap = snapshot(steps, d, key)
        if pending_ok(p):
            log(c, "finished", 0, "the writes of a batch an earlier run stopped in")
        else:
            log(c, "failed", 0, f"a damaged pending record, kept as {bad.name}; nothing was written from it")
    mine, tr, todo = steps.unsaved({"state": steps.load(d), "folder_key": key, "root": top, "top": top})
    if todo is None:
        log(c, "no start")
        return "where to start isn't recorded (mem.py onboarding-set --unsaved-from)"
    if tr["unreadable"]:
        log(c, "unreadable", len(tr["unreadable"]), "; ".join(f"{p}: {e}" for p, e in tr["unreadable"])[:400])
    try:  # the conversations, for sessions to search: from the owner's start on, those this run leaves unread too
        import talks
        start = steps.when(mine.get("from", ""))
        still(steps, d, key, snap)  # the scan above can take long: not after the owner switched capture off
        talks.keep(c, [m for m in tr["messages"] if (steps.when(m["time"]) or start) >= start], write)
    except Stopped:
        raise
    except Exception as e:  # noqa: BLE001 - the instructions are still read; the next run keeps what is missing
        log(c, "conversations", 0, f"not kept: {type(e).__name__}: {e}")
        UNKEPT.append(1)
    seen = {}

    def done(f: str) -> set:  # the skipped session's rows a run may read; each file scanned once
        if f not in seen:
            same = skip_file and os.path.normcase(os.path.abspath(f)) == os.path.normcase(os.path.abspath(skip_file))
            seen[f] = judged(Path(f), skip_upto) if same and skip_upto >= 0 else set()
        return seen[f]
    todo = [m for m in todo if not skip or m.get("session") != skip or m["id"] in done(m["file"])]
    if not todo:
        return "no new messages"
    once_f = c / "once.json"
    once = json.loads(once_f.read_text(encoding="utf-8")) if once_f.is_file() else []
    # the single occasions grow between batches, up to ONCE_MAX; the reader also sees what sessions here load
    room = CHUNK - len(READER) - ONCE_MAX - len(loaded_text(mem, steps, d, top, c)) - 1000
    done, lines = 0, 0
    for part in chunks([fit(m) for m in todo], room):
        t0 = time.time()
        # the readings see short labels (m1, m2..., o1, o2...), not the transcripts' 36-character ids: on a
        # 662-message batch one reading invented 65 of 77 ids. Each label is mapped back to its id below.
        short, back = labels(part, once)
        spart = [dict(m, id=back[m["id"]]) for m in part]
        sonce = [dict(o, id=back[o.get("id")]) for o in once]
        times = {m["id"]: m["time"] for m in spart}
        said = {m["id"]: m["text"] for m in spart}
        for o in sonce:  # two occasions can come from one message: a quote may match either's words
            said[o["id"]] = said.get(o["id"], "") + "\n" + o.get("words", "")
        ids = set(times) | {o["id"] for o in sonce}
        times.update({o["id"]: o.get("time", "") for o in sonce})
        shas = {f.stem: sha_of(f) for f in (d / "active").glob("*.md")}  # before the text below is read from them
        loaded = loaded_text(mem, steps, d, top, c)
        body = READER + once_text(sonce) + messages_text(spart) + "\n\n# What sessions here load\n\n" + loaded
        if len(MERGE) + len(loaded) + 2 * READING_MAX > CHUNK:  # refused before any call, so a retry costs nothing
            raise RuntimeError(f"what sessions here load is {len(loaded)} characters: with two readings the merge "
                               f"could pass {CHUNK}; nothing was sent")
        raw = []
        for _ in "ab":  # one after another: the second can read the first's cache
            still(steps, d, key, snap)
            raw.append(claude(body, c.parent / "work"))
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H%M%SZ") + "-" + os.urandom(2).hex()
        for name, text in zip("ab", raw):
            write(c / "runs" / f"{stamp}-{name}.txt", text)
        readings = [parse(t, ids, False) for t in raw]
        if not any(r["lines"] or r.get("once") or r.get("changes") for r in readings):
            merged = {"lines": [], "once": [], "dropped": [], "changes": []}
        else:
            mbody = (MERGE + "# Reading A\n\n" + json.dumps(readings[0], ensure_ascii=False) + "\n\n# Reading B\n\n"
                     + json.dumps(readings[1], ensure_ascii=False) + "\n\n# What sessions here load or can use\n\n"
                     + loaded)
            cited = {q["id"] for r in readings for ch in r.get("changes", []) if ch.get("record") for q in ch["quotes"]}
            shown = [m for m in spart if m["id"] in cited]
            if shown:
                more = "\n\n# Messages the changes quote\n\n" + messages_text(shown)
                mbody, shown = (mbody + more, shown) if len(mbody) + len(more) <= CHUNK else (mbody, [])
            if len(mbody) > CHUNK:
                raise RuntimeError(f"the merge's input is {len(mbody)} characters, over {CHUNK}")
            still(steps, d, key, snap)
            text = claude(mbody, c.parent / "work")
            write(c / "runs" / f"{stamp}-merge.txt", text)
            merged = parse(text, ids, True)
            for ch in merged.get("changes", []):
                both = agreed(ch, readings, {m["id"] for m in shown if not m.get("cut")})
                ch["auto"] = {"sha": shas.get(ch["record"], ""), "ids": sorted(short[i] for i in both)} if both else None
        merged["lines"] = [clean(ln, said, times) for ln in merged["lines"]]
        changes = [dict({k: str(ch.get(k) or "") for k in ("record", "file", "line", "op", "text", "why")},
                        **({"auto": ch["auto"]} if ch.get("auto") else {}),
                        quotes=clean({"tier": 3, "instruction": "", "quotes": ch["quotes"]}, said, times)["quotes"])
                   for ch in merged.get("changes", [])]
        for ln in [*merged["lines"], *changes]:
            for q in ln["quotes"]:
                q["id"] = short[q["id"]]
        draft = {"key": key, "count": len(part), "first": part[0]["time"], "last": part[-1]["time"],
                 "lines": merged["lines"], "dropped": merged.get("dropped", []), "changes": changes}
        read_ids = [m["id"] for m in part]
        new_once = [{"id": short[o["id"]], "expectation": str(o.get("expectation", "")),
                     "words": clean({"tier": 3, "instruction": "", "quotes": [o]}, said, times)["quotes"][0]["words"],
                     "time": times.get(o["id"], "")} for o in merged.get("once", [])]
        quoted = {(q["id"], squash(q["words"])) for ln in merged["lines"] if not passes(ln) for q in ln["quotes"]
                  if UNMATCHED not in q["words"]}
        new_once += [{"id": q["id"], "expectation": ln["instruction"], "words": q["words"], "time": q.get("time", "")}
                     for ln in merged["lines"] if ln.get("tier") == 2 and passes(ln)
                     for q in ln["quotes"] if UNMATCHED not in q["words"]]
        with mem.Lock(d):
            still(steps, d, key, snap)
            once = [o for o in once if not any(i == o.get("id") and (w in squash(o.get("words", ""))
                                                                    or squash(o.get("words", "")) in w)
                                               for i, w in quoted)]  # only the occasion a saved line used
            once += [n for n in new_once if (n["id"], n["words"]) not in {(o.get("id"), o.get("words")) for o in once}]
            p = {"stamp": stamp, "draft": draft, "once": once, "read": read_ids}
            write(c / "pending.json", json.dumps(p, ensure_ascii=False))  # one write: the batch, whole or not at all
            finish(steps, d, key, c, p, None if tr["unreadable"] else {m["id"] for m in tr["messages"]})
            snap = snapshot(steps, d, key)
        log(c, "drafted", len(part), f"{len(draft['lines'])} line(s){' in ' + stamp + '.md' if draft['lines'] else ''} "
                                     f"in {int(time.time() - t0)}s")
        done += len(part)
        lines += len(draft["lines"]) + len(changes)
    return f"{done} message(s) read, {lines} line(s) drafted" + (f"; drafts in {c}" if lines else "")


def sha_of(f: Path) -> str:
    return hashlib.sha256(f.read_bytes()).hexdigest() if f.is_file() else ""


def agreed(ch: dict, readings: list, shown: set) -> set:
    """The messages (of those the merge was shown whole) that both readings and the merge quote for this update of a
    record, or none unless the merge is sure of it, each reading asks for this one change to the record, and the new
    text is one reading's own."""
    if ch.get("sure") is not True or ch.get("op") != "update" or not ch.get("record"):
        return set()
    same = [[x for x in r.get("changes", []) if x.get("record") == ch["record"]] for r in readings]
    if any(len(s) != 1 or s[0]["op"] != "update" for s in same) \
            or ch["text"].strip() not in {s[0]["text"].strip() for s in same}:
        return set()
    return shown.intersection(*({q["id"] for q in x["quotes"]} for x in (ch, *(s[0] for s in same))))


# a check that only asks the owner again: "owner confirms", "ask the owner", "the owner's latest word on oven jobs"
CONFIRMS = re.compile(r"(?:ask )?(?:the )?owner(?: confirms|['\u2019]s (?:latest|last) word(?: on "
                      r"(?![\w '\u2019-]*\b(?:or|and|in|from|with|against|by|via|per|then|plus|but|if|unless|see|check\w*|as)\b)"
                      r"(?:the )?([\w '\u2019-]+))?)? -> ", re.I)


def asks_owner(check: str, statement: str) -> bool:
    """Whether the check asks only the owner. A topic it names must stand word for word in the fact: any other wording can
    name a second source ("... on oven jobs alongside the dispatch log"), and a session has to look at that one."""
    m = CONFIRMS.match(check)
    return bool(m) and (not m[1] or bool(re.search(rf"(?<!\w){re.escape(m[1])}(?!\w)", statement, re.I)))


def written(mem, d: Path, c: dict) -> str:
    """Where the update `c` that a stopped run was making is, if it was made: "active", "archive" when the memory was
    changed or retired again since (a retirement puts its own name in "by"), else ""."""
    for sub, pat in (("active", f"{c['key']}.md"), ("archive", f"{c['key']}.rev*.md")):
        for f in (d / sub).glob(pat):
            r = mem.parse(f.read_text(encoding="utf-8"))
            if (r.get("rev"), r.get("source"), r.get("statement")) == (str(int(c["rev"]) + 1), c["source"], c["text"]) \
                    and (r.get("by") == "capture" or r.get("retired")):
                return sub
    return ""


def correct(mem, d: Path, f: Path, draft: dict, ch: dict, key: str) -> bool:
    """Under the store lock: make the update `ch` asks for without a session, where the readings agreed on it
    (agreed) and the record is a project fact the owner stated (kind design, for the whole project, checked only by asking them), the
    very file the readings saw, last written before the owner's message. False: a session settles it, as any other
    change. What is about to be written goes in the draft first, so the next run finishes a write that was made and
    decides again on one that wasn't."""
    import argparse
    import followup
    import settle
    steps, item = mem.onboarding_steps(), dict(source="capture", checkout=key, op="update", target=ch["record"],
                                               text=ch["text"], why=ch["why"], quotes=found(ch))
    c, today = ch.get("applying"), dt.date.today()
    at = written(mem, d, c) if c else ""
    if not at:
        ch.pop("applying", None)
        if ch.get("several"):
            return False
        a, p = ch.get("auto") or {}, d / "active" / f"{ch['record']}.md"
        qs = [q for q in found(ch) if q["id"] in (a.get("ids") or []) and steps.when(q["time"])]
        if not qs or not a.get("sha") or sha_of(p) != a["sha"]:
            return False
        rec = mem.parse(p.read_text(encoding="utf-8"))
        said = max(steps.when(q["time"]) for q in qs)
        if (rec.get("kind") != "design" or not mem.owners(rec) or any(rec.get(n) for n in ("scope", "conditions", "paths"))
                or rec.get("valid") != "until the owner changes it"
                or not asks_owner(rec.get("check") or "owner -> ", rec["statement"])
                or said <= dt.datetime.fromtimestamp(p.stat().st_mtime, dt.timezone.utc)):
            return False
        ids = {q["id"] for q in item["quotes"]}
        if any((it.get("settled") or {}).get("outcome") not in (None, "replaced")
               and (it.get("target") or ch["record"]) == ch["record"]
               and ids & {q.get("id") for q in it.get("quotes", [])} for it in followup.load(d)):
            return False  # a session settled something about this message before: the owner may have said no
        c = {"id": f"{f.stem}-{draft['changes'].index(ch)}", "op": "update", "key": ch["record"], "by": "capture",
             "before": rec["statement"], "text": ch["text"].strip(), "rev": rec.get("rev", "1"), "key_sha": a["sha"],
             "archive": mem.archive_path(d, ch["record"], rec.get("rev", "1")).as_posix(),
             "source": f"owner {max(q['time'] for q in qs)[:10]}", "words": [[q["time"][:10], q["words"]] for q in qs]}
        if rec.get("check"):
            c["check"] = f"{rec['check'].split(' -> ')[0]} -> {c['text']}"
        ch["applying"] = c
        write(f, json.dumps(draft, ensure_ascii=False, indent=1))
    archive, why = (c["archive"], "") if at == "archive" else settle.make(mem, d, c, today)
    if not archive:
        ch.pop("applying")
        ch.pop("auto", None)
        ch["left"] = why or "the memory changed since it was read"
        return False
    settle.corrected(d, dict(c, archive=archive, at=now()))
    # also a follow-up already settled: what a compaction marked in the same message isn't asked about again
    i = followup.add(mem, d, item)
    if not any(it["id"] == i and it.get("settled") for it in followup.load(d)):
        followup.settle(mem, d, i, "changed", "", "by capture itself: both readings agreed")
    ch["queued"], ch["applied"] = i, True
    return True


def found(ln: dict) -> list:
    """Its quotes that are in the owner's message."""
    return [q for q in ln["quotes"] if UNMATCHED not in q["words"] and q.get("time")]


def passes(ln: dict) -> str:
    """'' when a drafted line has the evidence to be saved, else why not. Only quotes found in their message
    count: tier 1 needs one, tier 2 needs them on two different days (the repeat is its evidence), tier 3 is
    never saved (its scope is unclear). A fact goes by the same tiers; the reader drafts facts as tier 1."""
    found = [q for q in ln.get("quotes", []) if UNMATCHED not in q.get("words", "")]
    if ln.get("tier") == 1:
        return "" if any(q.get("time") for q in found) else "no quote was found in the owner's messages"
    if ln.get("tier") == 2:
        days = {q.get("time", "")[:10] for q in found if q.get("time")}
        return "" if len(days) >= 2 else f"quotes found on {len(days)} day(s); a repeat needs two"
    return "its scope is unclear (tier 3)"


def key_for(mem, d: Path, text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.casefold())
    words = [w for w in words if w not in ("when", "the", "a", "an", "and", "or", "of", "to", "it", "is", "in", "on",
                                           "for", "owner", "owner's", "s", "do", "don", "t")][:6] or ["captured"]
    base = "-".join(words)[:56].strip("-")
    base = base if mem.KEY_RE.match(base) else f"captured-{base}".strip("-")[:56]
    key, n = base, 1
    while any((d / sub / f"{key}.md").exists() for sub in ("active", "quarantine")) \
            or any((d / "archive").glob(f"{key}.rev*.md")):
        n += 1
        key = f"{base}-{n}"
    return key


def save(mem, d: Path, key: str, c: Path) -> str:
    """The second step: each open drafted line no one has answered is checked (passes) and, when it passes,
    saved as a standing rule of this project (a fact: a design record until the owner changes it), sourced
    to the owner's latest quoted date. Each line records
    what happened; a file with every line settled moves to closed/. Returns a summary to append."""
    import argparse
    import followup
    saved, skipped, raised, updated = [], 0, 0, []
    today = dt.date.today()
    steps = mem.onboarding_steps()
    # holds only where a session will be shown them (a held line is not saved); a change is queued either way and
    # waits, unseen, until this checkout runs the follow-up hooks
    shown = mem.follow_ups_on(str(mem.checkout_top(key)))
    files = sorted((c / "open").glob("*.json"))
    asked = [ch["record"] for f in files for ch in json.loads(f.read_text(encoding="utf-8")).get("changes", [])
             if ch["record"] and not ch.get("queued") and not ch.get("skip")]
    for f in files:  # marked before any is settled, so a stopped run doesn't leave one of them looking alone
        draft = json.loads(f.read_text(encoding="utf-8"))
        several = [ch for ch in draft.get("changes", []) if ch["record"] and asked.count(ch["record"]) > 1]
        if several:
            for ch in several:
                ch["several"] = True
            write(f, json.dumps(draft, ensure_ascii=False, indent=1))
    for f in files:
        draft = json.loads(f.read_text(encoding="utf-8"))
        live = followup.by_key(mem, d)
        for ch in draft.get("changes", []):
            if ch.get("queued") or ch.get("skip"):
                continue
            qs = found(ch)
            if not qs:
                ch["skip"] = "no quote was found in the owner's messages"
            elif ch["record"] and ch["record"] not in live and not ch.get("applying"):
                ch["skip"] = f"no saved memory is called {ch['record']}"
            elif not ch["record"] and not rule_line_found(steps, Path(key), ch["file"], ch["line"]):
                ch["skip"] = f"{ch['file']} isn't a rule file sessions here load, or has no line \"{ch['line'][:80]}\""
            else:
                with mem.Lock(d):
                    # two waiting changes to one memory: a session puts them together
                    if ch["record"] and correct(mem, d, f, draft, ch, key):
                        updated.append(ch["record"])
                    else:
                        ch["queued"] = followup.add(mem, d, {
                            "source": "capture", "checkout": key, "op": ch["op"] if ch["record"] else "file",
                            "target": ch["record"] or f"{ch['file']}: {ch['line']}", "text": ch["text"],
                            "why": ch["why"], "quotes": qs})
                        raised += 1
            write(f, json.dumps(draft, ensure_ascii=False, indent=1))
        for ln in draft["lines"]:
            if ln.get("answer") or ln.get("saved") or ln.get("skip"):
                continue
            was = ln.get("saving")
            if was and saved_before(mem, d, was, ln["instruction"], ln.get("saving_id")):
                ln["saved"] = was  # added by a run that stopped before it wrote this: finished, not added again
                saved.append(was)
                write(f, json.dumps(draft, ensure_ascii=False, indent=1))
                continue
            why = passes(ln)
            if why:
                ln["skip"] = why
                skipped += 1
                continue
            near = held_by(ln, live) if shown else None  # held only where a session will be shown it
            if near:  # a near-copy of a saved memory would load beside it: a session settles the pair instead
                with mem.Lock(d):
                    ln["held"] = followup.add(mem, d, {
                        "source": "capture", "checkout": key, "op": "hold", "target": near,
                        "text": ln["instruction"], "why": ln.get("why", ""),
                        "quotes": [q for q in ln["quotes"] if UNMATCHED not in q["words"] and q.get("time")]})
                ln["skip"] = f"the saved memory {near} already says part of it: held for a session to settle"
                raised += 1
                write(f, json.dumps(draft, ensure_ascii=False, indent=1))
                continue
            day = max(q["time"][:10] for q in ln["quotes"] if UNMATCHED not in q["words"] and q.get("time"))
            k = key_for(mem, d, ln["instruction"])
            ln["saving"], ln["saving_id"] = k, mem.new_write_id()  # before the add: a run stopped after it finds
            write(f, json.dumps(draft, ensure_ascii=False, indent=1))  # this add in the store's log, not adding twice
            fact = ln.get("kind") == "fact"  # a project fact holds until the owner changes it, not as a rule
            a = argparse.Namespace(key=k, kind="design" if fact else "rule", source=f"owner {day}", verified=None,
                                   valid="until the owner changes it" if fact else "standing",
                                   check=f"owner confirms -> {ln['instruction']}" if fact else None,
                                   scope=None, conditions=None, paths=None, by="capture",
                                   statement=ln["instruction"], cwd=key, write_id=ln["saving_id"])
            try:
                mem.cmd_add(d, a, today)
            except mem.Refused as e:
                ln["skip"] = f"memgate refused it: {e}"
                skipped += 1
                continue
            ln["saved"] = k
            saved.append(k)
            write(f, json.dumps(draft, ensure_ascii=False, indent=1))
        write(f, json.dumps(draft, ensure_ascii=False, indent=1))
        write(f.with_suffix(".md"), render(f.stem, key, draft))
        if all(ln.get("saved") or ln.get("skip") or ln.get("answer") == "no"
               or (ln.get("answer") == "yes" and ln.get("applied")) for ln in draft["lines"]) \
                and all(ch.get("queued") or ch.get("skip") for ch in draft.get("changes", [])):
            for s in (".json", ".md"):
                os.replace(f.with_suffix(s), c / "closed" / f"{f.stem}{s}")
    if saved or skipped or raised or updated:
        log(c, "saved", len(saved), f"{', '.join(saved) or 'none'}; {skipped} not saved; {raised} for a session "
                                    "to settle" + (f"; updated {', '.join(updated)}" if updated else ""), cap=None)
    return (f"; {len(saved)} saved as rules, {skipped} not saved, {raised} for a session to settle"
            + (f", {len(updated)} updated" if updated else "")
            + ("" if shown or not raised else " (shown once this checkout runs the follow-up hooks)")
            if saved or skipped or raised or updated else "")


def saved_before(mem, d: Path, key: str, text: str, wid: str | None = None) -> bool:
    """True when a run stopped after its add: the store logged an add of `key` under the write id the draft named
    (so a later correction or retirement of that record isn't undone by adding it again, and another writer's
    record under the key isn't taken for it). Where that add's log is missing or only begun, the record itself
    decides: `key` as capture saved it with this text."""
    with mem.Lock(d):
        try:
            entry = json.loads((d / "provenance" / f"{wid}.json").read_text(encoding="utf-8")) if wid else None
        except (OSError, ValueError):
            entry = None
        if isinstance(entry, dict) and not entry.get("started"):
            return entry.get("op") == "add" and any(ch.get("key") == key for ch in entry.get("changes") or [])
        for sub in ("active", "quarantine"):
            f = d / sub / f"{key}.md"
            if f.is_file():
                try:
                    r = mem.parse(f.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001 - unreadable: not shown to be this line's
                    return False
                return r.get("statement") == text.strip() and r.get("by") == "capture"
    return False


def held_by(ln: dict, live: dict) -> str:
    """The saved memory a drafted line's "covered" names (the merge's note that it already says part of the
    line), or ''. Only memgate records: a line partly said by a rule file is saved as before."""
    cov = ln.get("covered") or ""
    for k in sorted(live, key=len, reverse=True):  # the longest key first, so a key inside another isn't taken
        if re.search(r"(?<![a-z0-9-])" + re.escape(k) + r"(?![a-z0-9-])", cov):
            return k
    return ""


def spawn(args: list, cwd: Path):
    """Start a run that outlives the hook and the session: its own process group, no window, outside
    Claude Code's job where the job allows it (CREATE_BREAKAWAY_FROM_JOB), else inside it. Returns True when it
    started outside the job (or in its own session, off Windows), False when inside it. Raises OSError if
    neither starts."""
    flags = 0x00000200 | NO_WINDOW  # CREATE_NEW_PROCESS_GROUP
    err = None
    for extra in (0x01000000, 0):
        try:
            subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             close_fds=True, cwd=str(cwd),
                             **({"creationflags": flags | extra} if os.name == "nt" else {"start_new_session": True}))
            return bool(extra) or os.name != "nt"
        except OSError as e:
            err = e
    raise err


def waiting(c: Path) -> tuple:
    """(lines not answered or answered later, files they are in)."""
    n, files = 0, 0
    for f in (c / "open").glob("*.json"):
        try:
            k = sum(1 for ln in json.loads(f.read_text(encoding="utf-8"))["lines"]
                    if ln.get("answer") in (None, "later") or (ln.get("answer") == "yes" and not ln.get("applied")))
        except (OSError, ValueError, KeyError, TypeError):
            k = 1
        n, files = n + k, files + (1 if k else 0)
    return n, files


def conversations(d: Path, cwd: str) -> str:
    """For hook.py session-start, after a compaction too: where this checkout's past conversations are (talks.py)."""
    _, steps = load()
    key = str(steps.checkout(cwd))
    if not (steps.load(d).get("capture", {}).get(key) or {}).get("on"):
        return ""
    import talks
    return talks.at_start(folder(d, key, False))


def at_start(d: Path, cwd: str, session: str = "", tell: list | None = None, transcript: str = "",
             done: list | None = None) -> str:
    """For hook.py session-start: where capture is on, start a run in the background (leaving the messages of
    `session`, when given, for a later start) and say, briefly, what waits and whether the last run failed. What was
    saved, and a stop, also go on `tell`, for the hook to show the owner directly; tell=None (a scripted session)
    leaves them for the next session that has one. Marking them told waits on `done`, for the hook to run once it
    has written them: a start that fails before then tells them again rather than not at all."""
    mem, steps = load()

    def mark(f: Path, v: str):
        if done is None:
            write(f, v)
        else:
            done.append(lambda: write(f, v))
    caps = steps.load(d).get("capture", {})
    if not any(v.get("on") for v in caps.values()):
        return ""
    key = str(steps.checkout(cwd))
    if not (caps.get(key) or {}).get("on"):
        return ""
    c = folder(d, key)
    row = last_log(c)
    since = str((caps.get(key) or {}).get("since") or "")
    n_failed, last_failed = failures(c, since)
    stopped = n_failed >= FAILS
    skip = ["--skip-session", session] if session else []
    if session and transcript:
        try:  # the transcript as it is now, before this compaction's boundary is written
            skip += ["--skip-file", transcript, "--skip-upto", str(os.path.getsize(transcript))]
        except OSError:
            pass
    if not stopped:
        try:
            spawn([sys.executable, "-I", str(HERE / "capture.py"), "--cwd", key, *skip],
                  d / "capture" / "work")
        except OSError as e:
            why = f"couldn't start a run: {e}"
            lock = take_lock(c / ".lock")
            if lock is not None:  # a run that couldn't start is a failed run; with a run going, it isn't counted
                try:
                    s = admitted(c, since)  # before its log row: a count taken from the log mustn't see it
                    log(c, "failed", 0, why)
                    ended(c, s, why)
                finally:
                    lock.close()
            else:
                log(c, "failed", 0, why)
            row = last_log(c)
    out = []
    seen = c / "saved-told.txt"
    told = seen.read_text(encoding="utf-8").strip() if seen.is_file() else ""
    new = [r for r in (ln.rstrip("\n").split("\t") for ln in
                       ((c / "log.tsv").read_text(encoding="utf-8").splitlines() if (c / "log.tsv").is_file() else []))
           if len(r) > 3 and r[1] == "saved" and r[0] > told]
    if new:
        keys = [k for r in new for k in r[3].split(";")[0].split(", ") if k and k != "none"]
        if keys:
            out.append(f"memgate capture saved {len(keys)} instruction(s) the owner gave in earlier sessions as records "
                       f"of this project: {', '.join(keys)}. " + ("This list was also sent to the owner as this session started; "
                       if tell is not None else "The owner is told at their next interactive session; ") +
                       f"the reasons and quotes are in {c / 'closed'}. To remove one: mem.py propose retire --key K "
                       "--reason R (the owner's box decides).")
        if tell is not None:
            if keys:
                tell.append(f"memgate saved {len(keys)} instruction(s) you gave in earlier sessions: {', '.join(keys)}. "
                            f"Quotes and reasons: {c / 'closed'}. To remove one, ask the session to retire it.")
            mark(seen, new[-1][0])
    n, files = waiting(c)
    if n:
        out.append(f"memgate capture: {n} drafted instruction line(s) from earlier sessions wait for the owner's "
                   f"answer, in {files} file(s) in {c / 'open'}. Tell the owner once, in one line; show the lines "
                   "when they ask (each file's .md).")
    if stopped:
        when, last = (last_failed + ["", ""])[:2]
        last = last[:200]
        out.append(f"memgate capture: stopped here after {FAILS} failed runs in a row (last: {when}: {last}). "
                   f"It doesn't run again until the owner switches it on again: "
                   f"{mem_command(f'onboarding-set --cwd {shlex.quote(key)} --capture on')} (the owner's box). "
                   f"Log: {c / 'log.tsv'}")
        told = c / "stop-told.txt"
        if tell is not None and (told.read_text(encoding="utf-8").strip() if told.is_file() else "") != when:
            tell.append(f"memgate capture failed {FAILS} times in a row here (last: {last}). It won't run again until "
                        f"you switch it on again: ask a session to run "
                        f"{mem_command(f'onboarding-set --cwd {shlex.quote(key)} --capture on')}")
            mark(told, when)
    elif row and len(row) > 1 and row[1] == "failed":
        out.append(f"memgate capture: the last run failed ({row[0]}: {(row[3] if len(row) > 3 else '')[:200]}); "
                   f"it tries again at each start, and stops after {FAILS} failures in a row. Log: {c / 'log.tsv'}")
    return "\n".join(out)


def answer(d: Path, cwd: str, name: str, line: int, ans: str, applied: bool) -> str:
    """Record the owner's answer to one drafted line; close the file when every line is no, or yes and applied."""
    _, steps = load()
    key = str(steps.checkout(cwd))
    c = folder(d, key)
    f = c / "open" / f"{name}.json"
    if not name or Path(name).name != name or not f.is_file():
        raise ValueError(f"no open drafts named {name} here (open: "
                         f"{', '.join(p.stem for p in sorted((c / 'open').glob('*.json'))) or 'none'})")
    if ans not in ("yes", "no", "later"):
        raise ValueError("the answer is yes, no or later")
    if applied and ans != "yes":
        raise ValueError("--applied goes with yes")
    draft = json.loads(f.read_text(encoding="utf-8"))
    if not 1 <= line <= len(draft["lines"]):
        raise ValueError(f"{name} has lines 1 to {len(draft['lines'])}")
    draft["lines"][line - 1].update(answer=ans, applied=applied, answered=now())
    write(f, json.dumps(draft, ensure_ascii=False, indent=1))
    write(f.with_suffix(".md"), render(name, key, draft))
    left = [i for i, ln in enumerate(draft["lines"], 1)
            if not (ln.get("saved") or ln.get("skip") or ln.get("answer") == "no"
                    or (ln.get("answer") == "yes" and ln.get("applied")))]
    if left:
        return f"{name} line {line}: {ans}{' (applied)' if applied else ''}; still open: {', '.join(map(str, left))}"
    for s in (".json", ".md"):
        os.replace(f.with_suffix(s), c / "closed" / f"{name}{s}")
    return f"{name} line {line}: {ans}{' (applied)' if applied else ''}; every line answered, file closed"


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(prog="capture.py")
    p.add_argument("--cwd", default=os.getcwd())
    p.add_argument("--skip-session", default="")
    p.add_argument("--skip-file", default="")
    p.add_argument("--skip-upto", type=int, default=-1)
    a = p.parse_args()
    print(run(a.cwd, a.skip_session, a.skip_file, a.skip_upto))
