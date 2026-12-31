"""The per-message memory pick (UserPromptSubmit).

At session start hook.py saves, for that session, the records the start list loaded (key, its list brackets, text,
sha256 of the file, read under the store lock: snapshot()) and which went out in full (start()). On each owner
message, on_prompt() scores the message against those records by keywords (BM25, Robertson and Zaragoza 2009, k1
1.5, b 0.75) and sends, of the top K, those the session hasn't had in full yet: not in full at start, not sent
earlier in this session. The text sent is read from the record's file, and only when that file is still the one
the start saw; otherwise the line points to the file (once). A SessionStart (new session, /clear, compaction,
resume) writes the state again, so a record sent before is sent again after it.

Replay (204 needed memories over four projects' past sessions): the start list
alone reached 176; with this pick, top 3, 197 (top 1: 192), sending 0.15 records per message. The replay counts a
picked key as delivered; it does not run the hook. Keywords on the record's own text scored the same as on
model-written expansions (197 vs 196), so none are written.

Plain Python, no mem.py import and no git call: it reads one state file and the picked records' files only.
Any failure sends nothing; the message goes on as without memgate."""
import hashlib, json, math, os, re
from collections import Counter
from datetime import date
from pathlib import Path

K = 3  # how many top-scoring records are considered per message (replay: 1 gave 192, 3 gave 197)
KEY = re.compile(r"[a-z0-9][a-z0-9-]{1,63}")  # mem.KEY_RE: a key names a file in the store, never a path
DATE = re.compile(r"\d{4}-\d\d-\d\d")
WEEK = 7 * 86400  # a session's state not written for this long is deleted
RECEIPT_SKEW = 2.0  # seconds: a later part's receipt may be stamped just before part 1 read its clock
CAP = 10000  # Claude Code's cap on a hook's additionalContext
STOP = set("the a an and or of to in on for is are was it this that be with as at by from not do i you we they "
           "me my your our what so if but can will just like okay ok yes no then there here have has had".split())
NL = "\n"


def tok(s: str) -> list:
    return [w for w in re.findall(r"[a-z0-9][a-z0-9_-]+", s.lower()) if w not in STOP]


def scores(docs: list, query: str) -> list:
    """BM25 score of each doc for the query; 0 when no query word is in the doc."""
    toks = [tok(d) for d in docs]
    n = len(docs)
    if not n:
        return []
    avg = sum(map(len, toks)) / n or 1
    df = Counter(w for t in toks for w in set(t))
    q = set(tok(query))
    out = []
    for t in toks:
        tf = Counter(t)
        out.append(sum(math.log(1 + (n - df[w] + .5) / (df[w] + .5)) * tf[w] * 2.5 / (tf[w] + 1.5 * (.25 + .75 * len(t) / avg))
                       for w in q if tf[w]))
    return out


def home() -> Path:  # as mem.home(), without importing mem.py
    return Path(os.environ.get("MEMGATE_HOME") or Path.home() / ".claude" / "memgate")


def state_file(home: Path, session: str) -> Path:
    return home / "sessions" / (hashlib.sha256(session.encode()).hexdigest()[:24] + ".json")


def _write(f: Path, data: dict):
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f"{f.stem}.{os.getpid()}.tmp")  # not tempfile: its import costs ~40 ms on each message
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, f)


def snapshot(store: Path, loaded) -> list:
    """This start's records, read while the caller holds the store lock, so each text and its file's sha256 are
    the same revision. loaded: (record, flags) pairs as mem.check gives. Kind and validity are read again from the
    file at delivery; only the check's flags (unverified, a changed source) come from here."""
    recs = []
    for r, flags in loaded:
        try:
            sha = hashlib.sha256((store / "active" / f"{r['key']}.md").read_bytes()).hexdigest()
        except OSError:
            continue
        recs.append({"key": r["key"], "statement": r["statement"].strip(), "sha": sha,
                     "flags": [x for x in flags if not x.startswith("event")]})
    return recs


def forget(home: Path, session: str):
    """Drop this session's state, so a start that then fails leaves none, never an earlier start's. If the file
    can't be deleted it is emptied; if it can't be replaced either, on_prompt can't save its own write (os.replace
    on the same file) and so sends nothing from it."""
    if session:
        f = state_file(home, session)
        try:
            f.unlink(missing_ok=True)
        except OSError:
            _write(f, {})


def prune(home: Path, now: float = None):
    """Delete the session states (and leftover temp files) not written for a week: nothing reads a session's state
    after it ends, and a resumed session's start writes a new one."""
    import time
    now = time.time() if now is None else now
    d = home / "sessions"
    if d.is_symlink() or getattr(os.path, "isjunction", lambda p: False)(d):
        return  # it points somewhere else: never delete there
    for f in d.glob("*"):
        if not re.fullmatch(r"[0-9a-f]{24}(\.part\d+)?(\.json|\.\d+\.tmp)", f.name) or not f.name.endswith((".json", ".tmp")):
            continue  # only the files state_file() and _write() make
        try:
            if now - f.stat().st_mtime > WEEK:
                f.unlink()
        except OSError:
            pass


def start(home: Path, session: str, store: Path, recs: list, full: set, later: dict = None, t0: float = 0.0,
          source: str = ""):
    """Save this session's records (snapshot()) and the keys part 1 sent in full. No records: no state.
    later: {key: part} for the records part 1 left to parts 2, 3, ...; each counts as sent only once its part's
    receipt from this start is there (see receipt()). t0: when this start's part 1 began; source: the start's
    (startup, resume, clear, compact)."""
    if session and recs:
        _write(state_file(home, session), {"store": store.as_posix(), "records": recs, "sent": sorted(full),
                                           "pointed": [], "later": later or {}, "t0": t0, "source": source})


def receipt_file(home: Path, session: str, k: int) -> Path:
    f = state_file(home, session)
    return f.with_name(f"{f.stem}.part{k}.json")


def receipt(home: Path, session: str, k: int, sent: dict, source: str = ""):
    """Part k of a start sent these records in full: {key: sha256 of the file it read}. Written after its text;
    a part that fails or doesn't run leaves none from this start, so the pick can still send those records."""
    import time
    if session:
        _write(receipt_file(home, session, k), {"t": time.time(), "source": source, "keys": sent})


def delivered(home: Path, session: str, st: dict) -> set:
    """The keys later parts of this start sent: from receipts of the same kind of start (source), written after
    part 1 began (RECEIPT_SKEW for clocks read by two processes started together), each only for a record part 1
    left to that part and only for the revision this state holds (same file hash). Anything uncertain stays
    eligible for the pick."""
    later, out = st.get("later") or {}, set()
    shas = {r.get("key"): r.get("sha") for r in st.get("records") or [] if isinstance(r, dict)}
    for k in set(later.values()):
        try:
            rec = json.loads(receipt_file(home, session, int(k)).read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if (not isinstance(rec, dict) or not isinstance(rec.get("keys"), dict)
                or rec.get("source") != st.get("source", "")
                or float(rec.get("t") or 0) < float(st.get("t0") or 0) - RECEIPT_SKEW):
            continue
        out |= {x for x, sha in rec["keys"].items() if later.get(x) == k and sha and sha == shas.get(x)}
    return out


def _parse(data: bytes) -> tuple:
    """(frontmatter fields, statement) of a record file, as mem.parse reads them."""
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", data.decode("utf-8").replace("\r\n", NL), re.S)
    if not m:
        return {}, ""
    head = dict((k.strip(), v.strip()) for k, v in (x.split(":", 1) for x in m.group(1).splitlines() if ":" in x))
    return head, m.group(2).strip()


def _brackets(head: dict, flags) -> str:
    """The start list's brackets (mem.line_meta): kind, date, an 'until <event>' validity, the flags. All but the
    flags come from the record file; a flag shows only in a shape mem.check writes, on one line."""
    valid, out = head.get("valid", ""), [head.get("kind", "")]
    src, ver = head.get("source", ""), head.get("verified", "")
    out.append("said " + src[6:] if src.startswith("owner ") and DATE.fullmatch(src[6:]) else
               "checked " + ver if DATE.fullmatch(ver) else "")
    if valid.startswith("until ") and not DATE.fullmatch(valid[6:].strip()):
        out.append(valid)
    for x in flags if isinstance(flags, list) else []:  # memgate's own words, never the saved text
        x = x if isinstance(x, str) else ""
        say = ("unverified: a path it names is gone" if x.startswith("unverified: path gone") else
               "unverified" if x.startswith("unverified") else
               "source changed since verified: re-check" if x.startswith("source changed") else
               "source may have changed since verified: re-check" if x.startswith("source modified") else "")
        if say and say not in out:
            out.append(say)
    return "; ".join(x for x in out if x)


def on_prompt(home: Path, session: str, prompt: str, k: int = K) -> str:
    """The context to add for this message, or "" (no state for this session, nothing new among the top k)."""
    if not session or not prompt.strip():
        return ""
    f = state_file(home, session)
    try:
        st = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    recs = st.get("records") or []
    s = scores([f"{r['key'].replace('-', ' ')}: {r['statement']}" for r in recs], prompt)
    top = [i for i in sorted(range(len(recs)), key=lambda i: -s[i]) if s[i] > 0][:k]
    sent, pointed = set(st.get("sent") or []), set(st.get("pointed") or [])  # pointed: "key why", each said once
    sent |= delivered(home, session, st)
    act = Path(st["store"]) / "active"

    def moved(r: dict) -> bool:  # one this session was shown and that changed since (capture runs while it is open)
        if not KEY.fullmatch(str(r["key"])):
            return False
        try:
            sha = hashlib.sha256((act / f"{r['key']}.md").read_bytes()).hexdigest()
        except FileNotFoundError:
            return f"{r['key']} gone" not in pointed
        except OSError:
            return False
        return sha != r.get("sha") and f"{r['key']} changed {sha[:12]}" not in pointed
    new = [recs[i] for i in top if recs[i]["key"] not in sent or moved(recs[i])]
    if not new:
        return ""
    head = ("## Memories that may apply to this message (memgate, by keywords; not shown earlier in this session, or changed since)" + NL
            + f"Before relying on one, read its full record at {act.as_posix()}/<key>.md." + NL)
    out, today = head, date.today().isoformat()
    for r in new:
        key = str(r.get("key") or "")
        if not KEY.fullmatch(key):
            continue
        p = act / f"{key}.md"
        try:
            data = p.read_bytes()
        except FileNotFoundError:
            data = None
        except OSError:
            data = b""
        why, line = "", ""
        if data is None:
            why, line = "gone", f"- {key}: no longer in the store since this session started."
        elif not data:
            why, line = "unreadable", f"- {key}: couldn't be read just now; read {p.as_posix()}."
        elif hashlib.sha256(data).hexdigest() != r.get("sha"):
            why = f"changed {hashlib.sha256(data).hexdigest()[:12]}"  # each new text of it is pointed to
            line = f"- {key}: changed since this session started; read {p.as_posix()}."
        else:  # kind, validity and text come from the file the start saw (same sha), not from the state file
            fm, text = _parse(data)
            tag, valid = f"- {key} ({_brackets(fm, r.get('flags'))})", fm.get("valid", "")
            until = valid[6:].strip() if valid.startswith("until ") else ""
            if DATE.fullmatch(until) and until < today:
                why, line = "expired", f"{tag}: expired {until} during this session (needs re-check); read {p.as_posix()}."
            else:
                line = f"{tag}: {text}"
                if len(out) + len(line) + 1 > CAP:
                    why, line = "long", f"{tag}: too long to show here; read {p.as_posix()}."
        if len(out) + len(line) + 1 > CAP:  # even the pointer doesn't fit with its brackets: the short one,
            line, why = f"- {key}: read {p.as_posix()}.", "short"  # which says no reason: that stays unsaid
        if not line or len(out) + len(line) + 1 > CAP:
            continue  # no room left for this one; a later, shorter match may still fit
        if not why:
            sent.add(key)
        elif f"{key} {why}" in pointed:
            continue  # this pointer was given; still not sent, so a later message with room gets the text
        else:
            pointed.add(f"{key} {why}")
        out += line + NL
    st["sent"], st["pointed"] = sorted(sent), sorted(pointed)
    _write(f, st)
    return out if out != head else ""
