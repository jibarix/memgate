"""The existing memories and rules closest to one just written, for the session to judge whether they
conflict. Shared uncommon words only rank them; they don't decide (a test on 17 real cases found the
right rule in the top 3 for 14, with no score that told a conflict from a near miss). Read-only."""
import datetime as dt
import math
import re
from pathlib import Path

SHOWN = 3
MIN_LEN = 15  # shorter rule-file text is a fragment; "Never push to main." (19) is kept
BULLET = re.compile(r"^(- |\* |\d+\. )")


def allowed(root: Path, files) -> list:
    """The files, without the project's own that are links to a file outside it: what is read here can be sent to
    the model. They stay in where the user let Claude Code load this project's outside imports (steps.outside_ok)."""
    out, ok = [], None
    for f in files:
        try:
            outside = f.is_relative_to(root) and not f.resolve().is_relative_to(root.resolve())
        except OSError:  # can't tell where it leads
            continue
        if outside:
            if ok is None:
                from onboarding import steps
                ok = steps.outside_ok(root)
            if not ok:
                continue
        out.append(f)
    return out


def agent_files(root: Path, home_skills: bool = True):
    """Subagent definitions and skills a session here can use: the checkout's, then the user's
    (code.claude.com/docs/en/sub-agents.md, skills.md). Nested folders and plugins' are left out.
    home_skills=False leaves out the user's own skills (~/.claude/skills), as the hint and upkeep do."""
    home = Path.home() / ".claude"
    return allowed(root, [
        *sorted((root / ".claude" / "agents").glob("*.md")), *sorted((home / "agents").glob("*.md")),
        *sorted((root / ".claude" / "skills").glob("*/SKILL.md")),
        *(sorted((home / "skills").glob("*/SKILL.md")) if home_skills else [])])


def rule_files(root: Path):
    """The instruction files a session in this project loads or can use: its own, the user's global one,
    then the subagent definitions and the project's skills. The user's own skills are left out: their lines
    took most of the three places per message from the records; capture's merge and
    memory-sort still read them."""
    return [*allowed(root, [root / "CLAUDE.md", root / "AGENTS.md", Path.home() / ".claude" / "CLAUDE.md"]),
            *agent_files(root, home_skills=False)]


def units(path: Path):
    """A rule file as (line number, text) per bullet or paragraph; headings and code fences left out."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    out, cur, start, fence = [], [], 0, False
    kind = path.name == "SKILL.md" or (path.parent.name == "agents" and path.parent.parent.name == ".claude")  # only these have frontmatter: settings, not rules
    front = (kind and bool(lines) and lines[0].strip() == "---"
             and any(x.strip() == "---" for x in lines[1:]))  # unclosed: an ordinary divider
    for i, line in enumerate(lines, 1):
        s = line.strip()
        if front:
            front = i == 1 or s != "---"
            continue
        if s.startswith(("```", "~~~")):
            fence = not fence
            continue
        if fence:
            continue
        if (not s or s.startswith("#") or BULLET.match(s)) and cur:
            out.append((start, " ".join(cur)))
            cur = []
        if s and not s.startswith(("#", "@")):
            if not cur:
                start = i
            cur.append(BULLET.sub("", s))
    if cur:
        out.append((start, " ".join(cur)))
    return [(n, t) for n, t in out if len(t) >= MIN_LEN]


def candidates(d: Path, root: Path, key: str, mem, today=None):
    """Every other active record a session would load, then every rule-file unit, as (label, whose, text).
    Whose comes from the record's source alone: an 'owner' source marks the owner's (not traced); any
    other source doesn't say who asked for it."""
    out = []
    today = today or dt.date.today()
    for f in sorted((d / "active").glob("*.md")):
        if f.stem == key:
            continue
        try:
            r = mem.parse(f.read_text(encoding="utf-8"))
        except (OSError, mem.Refused):
            continue
        valid = r.get("valid", "")
        if (r.get("_error") or r.get("key") != f.stem or mem.validate(r, today, at_write=False)
                or (valid.startswith("until ") and mem.DATE_RE.match(valid[6:].strip())
                    and (mem.real_date(valid[6:].strip()) or today) < today)):
            continue  # held at the next check, as the loader holds it
        src = r.get("source", "")
        who = (f"the owner's, by its source '{src}' (not traced)" if mem.OWNER_SRC_RE.match(src)
               else "its source doesn't say who asked for it")
        out.append((f"record {r.get('key', f.stem)}", who, f"{r.get('key', f.stem)}: {r.get('statement', '')}"))
    seen = set()
    for p in rule_files(root):
        try:
            rp = p.resolve()
        except OSError:
            continue
        if rp in seen:
            continue
        seen.add(rp)
        for n, t in units(p):
            out.append((f"rule {p.as_posix()}:{n}", "owner's file", t))
    return out


def closest(text: str, cands, words):
    """The SHOWN candidates sharing the most uncommon words with text (cosine over IDF weights)."""
    sets = [words(t) for _, _, t in cands]
    df = {}
    for s in sets:
        for w in s:
            df[w] = df.get(w, 0) + 1
    n = len(sets)

    def vec(ws):
        v = {w: math.log((n + 1) / (df.get(w, 0) + 0.5)) for w in ws}
        return v, math.sqrt(sum(x * x for x in v.values())) or 1.0

    q, qn = vec(words(text))
    scored = []
    for c, s in zip(cands, sets):
        v, vn = vec(s)
        sc = sum(q[w] * v[w] for w in q if w in v) / (qn * vn)
        if sc > 0:
            scored.append((sc, c))
    scored.sort(key=lambda x: -x[0])  # stable: ties keep records before rule lines
    return [c for _, c in scored[:SHOWN]]


def report(d: Path, root: Path, key: str, statement: str, mem, today=None) -> str:
    """The lines mem.py prints after a write; empty when nothing shares a word with it."""
    from universe import words  # imported here: universe imports mem
    near = closest(f"{key}: {statement}", candidates(d, root, key, mem, today), words)
    if not near:
        return ""
    out = ["", "Closest existing memories and rules (shared words rank them; they may not conflict):"]
    for i, (label, who, text) in enumerate(near, 1):
        out.append(f"{i}. {label} ({who}): {mem.summary(text, 200)}")
    out.append("If '" + key + "' conflicts with or repeats one of these: for a rule file, or a record the "
               "owner asked for (an 'owner' source, or as `history --key K` shows), ask the owner now whether "
               "to update theirs, keep theirs (then change or retire yours), or let yours apply this time "
               "only (then give yours an until date, or retire it when done); a record with an 'owner' "
               "source changes only through `mem.py propose update|retire`, which puts it in their approval "
               "box. For any other, update or retire the one that is wrong.")
    return "\n".join(out)
