"""memgate: memory records for Claude Code with rules enforced by code.

Store: $MEMGATE_HOME (default ~/.claude/memgate)/<project-id>/{active,archive,quarantine}/, INDEX.md.
Standard library only. Exit 0 = done, 1 = refused (reason on stderr), 2 = usage error.
"""
import argparse, contextlib, datetime as dt, functools, hashlib, json, os, re, shlex, shutil, string, subprocess, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from runner import command  # noqa: E402

CODE_VERSION = "1.16.0"  # equal to version.py, runner.py and hook.py: the hook checks they match

KINDS = ("rule", "lesson", "status", "pointer", "design", "approval")
# rule: the owner's rules, preferences and facts about the owner. lesson: learned from an incident or test.
# status: state, handoff, next step. pointer: where something lives / source of truth.
# design: a design or environment fact. approval: a one-time permission from the owner.
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
OWNER_SRC_RE = re.compile(r"^owner \d{4}-\d{2}-\d{2}$")
URL_RE = re.compile(r"^https?://\S+$")
FIELDS = ("held", "key", "kind", "source", "verified", "valid", "check", "scope", "conditions", "paths", "origin",
          "by", "rev", "superseded_by", "retired")
BY = ("upkeep", "capture")  # why a session says it made a change, when it says so (--by); declared, not verified
FOLLOW_UP_HOOKS = {"PreCompact": "pre-compact", "PostCompact": "post-compact", "Stop": "stop"}  # 1.8.0, per project
PLUGIN = "memgate@memgate"  # 1.11.0: the memory skills, a plugin loaded in place from memgate's folder, per project


def follow_ups_on(project: str) -> bool:
    """Whether this checkout runs all three hooks follow-ups need (to be found and to be shown)."""
    try:
        return all(hook_registered(project, e, m) for e, m in FOLLOW_UP_HOOKS.items())
    except Exception:  # noqa: BLE001
        return False
OWNER_HELD = "owner decides"  # held-line prefix: only the owner's decision loads or drops it
ANSWERS = {"load": "load it, so new sessions get it", "drop": "drop it to the archive",
           "leave": "leave it held"}


class Refused(Exception):
    pass


class AlreadyOn(Refused):
    """The settings file already has every setting memgate needs; data: its bytes as read for that decision."""
    def __init__(self, msg, data=None):
        super().__init__(msg)
        self.data = data


# ---------- locations ----------
def home() -> Path:
    return Path(os.environ.get("MEMGATE_HOME") or Path.home() / ".claude" / "memgate")


COMMAND_FILE = "mem-command.txt"  # mem.py's full command, for the memory skills: they live outside memgate


def note_command():
    """Write this mem.py's command to COMMAND_FILE in memgate's folder, only if that folder exists
    (a store was made) and the text differs: a skill reads it instead of searching the disk for mem.py.
    Called only by the SessionStart hook, so it names the copy Claude Code runs, not a dev or test copy."""
    h = home()
    if not h.is_dir():
        return
    text = command(Path(__file__).resolve().as_posix()) + "\n"
    f = h / COMMAND_FILE
    try:
        if not f.exists() or f.read_bytes() != text.encode("utf-8"):  # bytes: text that is not UTF-8 is replaced
            atomic_write(f, text)
    except OSError:  # a read-only or busy folder: the file stays as it is
        pass


ASKED = None  # hook.py makes it a dict: one hook call is short, so it asks git each question below once


def once(find):
    """find(cwd), or in a hook call the answer it already gave for this folder (starting git takes a while)."""
    @functools.wraps(find)
    def answer(cwd):
        if ASKED is None:
            return find(cwd)
        k = (find.__name__, str(cwd))
        if k not in ASKED:
            ASKED[k] = find(cwd)
        return ASKED[k]
    return answer


@once
def project_root(cwd: str) -> Path:
    """Git's common dir (shared by all worktrees) -> its repo folder; outside Git, cwd."""
    try:
        out = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             cwd=cwd, capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            common = Path(out.stdout.strip()).resolve()
            return common.parent if common.name.lower() == ".git" else common
    except (OSError, subprocess.SubprocessError):
        pass
    return Path(cwd).resolve()


def project_id(root: Path) -> str:
    text = str(root).replace("\\", "/").rstrip("/")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")[-60:]
    return f"{slug}-{hashlib.sha1(text.lower().encode()).hexdigest()[:8]}"


SUBDIRS = ("active", "archive", "quarantine")


def store_path(cwd: str) -> Path:
    """Where this project's store is, or would be. Creates nothing."""
    return home() / project_id(project_root(cwd))


def has_store(d: Path) -> bool:
    return d.is_dir()  # not just active/: a store missing a folder still has its other records and its log


def switched_on(cwd: str, event: str = "SessionStart", mode: str = "session-start") -> bool:
    """Whether this checkout's own Claude Code settings (.claude/settings.local.json or settings.json) run a
    memgate start hook: onboarded, by the box or by INSTALL.md steps 3-5. Hooks in the user settings alone
    don't count: there they only let a session onboard a project. Each worktree has its own settings.
    With event and mode, that hook instead (UserPromptSubmit, user-prompt-submit: the per-message pick is on)."""
    pat = re.compile(r"\bhook\.py[\"']?\s+" + re.escape(mode) + r"\b", re.I)
    return any(pat.search(c) for c in hook_commands(cwd, event))


START_PART = re.compile(r"\bhook\.py[\"']?\s+session-start\s+(\d+)\b", re.I)


def start_parts(cwd: str) -> int:
    """How many parts the start list has here: 1, plus each `hook.py session-start K` (K = 2, 3, ...) in this
    checkout's own settings, counted up to the first number missing. Claude Code caps each hook's output at
    10,000 characters, measured per hook even when several run for the same event
    (https://code.claude.com/docs/en/hooks), so each part has its own 10,000."""
    have = {int(m.group(1)) for c in hook_commands(cwd, "SessionStart") for m in [START_PART.search(c)] if m}
    n = 1
    while n + 1 in have:
        n += 1
    return n


@once
def checkout_top(cwd: str) -> Path:
    """The checkout's top folder (each worktree has its own); outside Git, cwd."""
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True,
                             timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            return Path(out.stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    return Path(cwd).resolve()


def hook_commands(cwd: str, event: str) -> list:
    """The hook commands this checkout's own settings files run for one event."""
    top, found = checkout_top(cwd), []
    for name in ("settings.local.json", "settings.json"):
        try:
            cfg = json.loads((top / ".claude" / name).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        hooks = cfg.get("hooks") if isinstance(cfg, dict) else None
        groups = hooks.get(event) if isinstance(hooks, dict) else None
        for g in groups if isinstance(groups, list) else ():
            for h in (g.get("hooks") if isinstance(g, dict) and isinstance(g.get("hooks"), list) else ()):
                c = h.get("command") if isinstance(h, dict) else None
                if isinstance(c, str):
                    found.append(c)
    return found


def make_folders(d: Path):
    """The folders inside a store. Fails if the store itself is gone, so it can't bring one back."""
    for sub in SUBDIRS:
        (d / sub).mkdir(exist_ok=True)


def store_dir(cwd: str) -> Path:
    """This project's store, created and registered in projects.tsv if it wasn't."""
    root = project_root(cwd)
    d = home() / project_id(root)
    d.mkdir(parents=True, exist_ok=True)
    make_folders(d)
    mapping = home() / "projects.tsv"
    line = f"{d.name}\t{root}\n"
    if not mapping.exists() or line not in mapping.read_text(encoding="utf-8"):
        with open(mapping, "a", encoding="utf-8") as fh:
            fh.write(line)
    return d


# ---------- lock and atomic write ----------
class Lock:
    def __init__(self, d: Path, wait=15.0, stale=120.0, finish=True):
        """finish=False: don't finish this store's interrupted approved changes on entering (for a caller
        that only removes its own requests and can't show the notes)."""
        self.d, self.path, self.wait, self.finish = d, d / ".lock", wait, finish  # stale: unused since 1.14.6
        self.fh = None
        self.notes = []
        self.binds = []  # (write_id, call): bound after the lock is released, since binding reads a transcript

    def __enter__(self):
        """Held by this process's open file, as capture's run lock: the system releases it when the holder
        closes it or dies, so a slow writer keeps it however long it runs and a dead one leaves none behind.
        The file stays: removing it would let a waiter lock a file no one else opens."""
        end = time.time() + self.wait
        while True:
            fh = open(self.path, "a+b")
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
                if time.time() > end:
                    raise Refused(f"store is locked by another writer ({self.path})")
                time.sleep(0.1)
                continue
            self.fh = fh
            try:  # finish approved changes that were interrupted, before any other write
                self.notes = recover(self.d, self.binds) if self.finish else []
            except BaseException:
                self.release()
                raise
            return self

    def release(self):
        fh, self.fh = self.fh, None
        if fh is None:
            return
        try:  # unlocked before closing: the system's unlock at close may come late (LockFileEx docs)
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()

    def __exit__(self, *exc):
        self.release()
        binds, self.binds = self.binds, []
        for wid, call in binds:
            try:
                bind_call(self.d, wid, call, how=RELEASE_BINDING)
            except Exception:  # the write is done and logged; a binding that fails must not fail the command
                pass


def atomic_write(path: Path, text: str):
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


# ---------- provenance ----------
# Every write leaves provenance/<write_id>.json: what changed, when, and the session that ran mem.py (its
# CLAUDE_CODE_SESSION_ID, as mem.py saw it). The hook then binds the write to the tool call that printed
# its "memgate write" line: provenance/<write_id>.call.<tool_use_id>.json, with the transcript lines of
# that call and of the prompt it was answering. Each prompt's text is kept once, in prompts/<prompt_id>.json,
# so it outlives the transcript. One file per write and per binding: nothing is appended, nothing locked.
WRITE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
WRITE_LINE_RE = re.compile(r"memgate write ([A-Za-z0-9-]{1,80})/([0-9a-f]{32})")
PROMPT_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,128}$")


def file_hash(f: Path) -> str:
    h = hashlib.sha256()
    with open(f, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def sha256_file(f: Path) -> str:
    try:
        return file_hash(f)
    except OSError:
        return ""


def change(d: Path, key: str, f: Path, was=None) -> dict:
    """One record's change: the file written (relative to the store), its hash and rev, and where the
    previous revision went. Called after the write is made, so it never raises: what it can't read is left out."""
    c = {"key": key, "file": f.as_posix()}
    try:
        c["file"] = f.relative_to(d).as_posix()
        if was is not None:
            c["previous"] = was.relative_to(d).as_posix()
        c["sha256"] = sha256_file(f)
        if f.suffix == ".md" and f.exists():
            c["rev"] = parse(f.read_text(encoding="utf-8")).get("rev", "")
    except (Refused, UnicodeDecodeError, OSError, ValueError):
        pass
    return c


def planned(d: Path, key: str, f: Path, text: str, was=None) -> dict:
    """The change a write is about to make: like change(), but hashed from the text before it is written."""
    c = {"key": key, "file": f.as_posix(), "sha256": sha256(text)}
    try:
        c["file"] = f.relative_to(d).as_posix()
        if was is not None:
            c["previous"] = was.relative_to(d).as_posix()
        c["rev"] = parse(text).get("rev", "")
    except (Refused, ValueError):
        pass
    return c


STARTED = " (started, not confirmed: memgate stopped before logging the finished write)"


def new_write_id() -> str:
    import uuid
    return uuid.uuid4().hex


def log_write(d: Path, op: str, changes: list, wid: str = "", session_id=None, call=None, started=False,
              by: str = "") -> str:
    """Record a write. Returns the line mem.py prints, which the hook uses to bind it to its tool call.
    wid: an id chosen before the write, so logging it again (a retried release, an import that logs after
    each record) replaces the entry instead of adding one; the entry keeps the time, session and folder of
    its first logging. session_id: the session, when the caller knows it better than
    CLAUDE_CODE_SESSION_ID (the SessionStart hook). call: the approved tool call of a release, kept in the
    entry itself so it survives a stop before the separate binding is made. started: logged before the
    write, with planned() changes, under the write's own id; the finished write's log replaces it, so an
    entry still marked started is a write memgate began and didn't confirm."""
    if not changes:
        return ""
    wid = wid if WRITE_ID_RE.match(wid or "") else new_write_id()
    now = dt.datetime.now(dt.timezone.utc)
    entry = {"write_id": wid, "time": now.isoformat(timespec="seconds"), "epoch": now.timestamp(), "op": op,
             "changes": changes,
             "session_id": os.environ.get("CLAUDE_CODE_SESSION_ID", "") if session_id is None else str(session_id),
             "cwd": os.getcwd()}
    if isinstance(call, dict):
        entry["call"] = call
    if by:
        entry["declared_by"] = by  # the session's own account of why it made the change, not verified
    if started:
        entry["op"], entry["started"] = op + STARTED, True
    try:
        first = json.loads((d / "provenance" / f"{wid}.json").read_text(encoding="utf-8"))
        if isinstance(first, dict) and first.get("write_id") == wid:
            entry.update({k: first[k] for k in ("time", "epoch", "session_id", "cwd") if k in first})
    except (OSError, ValueError):
        pass
    try:  # the change is already made: a failed log is reported, never turned into a failed write
        (d / "provenance").mkdir(exist_ok=True)
        atomic_write(d / "provenance" / f"{wid}.json", json.dumps(entry, indent=1, ensure_ascii=False))
    except (OSError, ValueError) as e:
        return f"memgate: this write was made but not logged ({type(e).__name__}: {e})"
    return f"memgate write {d.name}/{wid}"


# How a binding was made. Only a release knows its own tool call; any other binding rests on the write
# line found in the call's output, checked against the call's time and session.
RELEASE_BINDING = "release: the approved tool call, recorded when its approval box was shown"
OUTPUT_BINDING = "unverified: matched by the write line in the call's output"


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") if b.get("type") == "text" else f"[{b.get('type', '?')}]"
                         for b in content if isinstance(b, dict))
    return ""


def find_rows(transcript: str, tool_use_id: str, prompt_id: str) -> dict:
    """The transcript lines of the tool call and of the user prompt it was answering: line number (from 1),
    row uuid, and the prompt's text. Only lines naming an id are parsed."""
    found = {}
    with open(transcript, encoding="utf-8", errors="replace") as fh:
        for n, line in enumerate(fh, 1):
            want_tool = "tool" not in found and tool_use_id and tool_use_id in line
            want_prompt = "prompt" not in found and prompt_id and prompt_id in line
            if not (want_tool or want_prompt):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or not isinstance(row.get("message") or {}, dict):
                continue
            content = (row.get("message") or {}).get("content")
            if want_tool and row.get("type") == "assistant" and isinstance(content, list) and any(
                    isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") == tool_use_id for b in content):
                found["tool"] = {"line": n, "uuid": row.get("uuid", "")}
            if want_prompt and row.get("type") == "user" and row.get("promptId") == prompt_id and not (
                    isinstance(content, list) and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)):
                found["prompt"] = {"line": n, "uuid": row.get("uuid", ""), "time": row.get("timestamp", ""),
                                   "text": _text(content)}
            if "tool" in found and "prompt" in found:
                break
    return found


def bind_call(d: Path, wid: str, call: dict, how: str = OUTPUT_BINDING) -> None:
    """Write provenance/<wid>.call.<tool_use_id>.json: the tool call, and where it and its prompt sit in the
    transcript. A second tool call claiming the same write gets its own file, so a forged claim shows up
    as two claims instead of replacing the real one."""
    tool_use_id, prompt_id = str(call.get("tool_use_id") or ""), str(call.get("prompt_id") or "")
    if not TOOL_USE_ID_RE.match(tool_use_id):
        return
    out = {"write_id": wid, "tool_use_id": tool_use_id, "prompt_id": prompt_id,
           "session_id": str(call.get("session_id") or ""), "transcript": str(call.get("transcript_path") or ""),
           "tool_name": str(call.get("tool_name") or ""), "command": str(call.get("command") or ""),
           "how": how, "bound": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
    try:
        rows = find_rows(out["transcript"], tool_use_id, prompt_id) if out["transcript"] else {}
    except (OSError, ValueError, TypeError, AttributeError) as e:  # an unexpected row shape loses the lines, not the binding
        rows, out["transcript_error"] = {}, f"{type(e).__name__}: {e}"
    _store_binding(d, wid, tool_use_id, out, rows)


def _store_binding(d: Path, wid: str, tool_use_id: str, out: dict, rows: dict) -> None:
    prompt_id = out["prompt_id"]
    out["tool_line"] = rows["tool"] if "tool" in rows else "not found when bound"
    prompt = rows.get("prompt")
    out["prompt_line"] = {k: v for k, v in prompt.items() if k != "text"} if prompt else "not found when bound"
    pdir = d / "provenance" / "prompts"
    if prompt and PROMPT_ID_RE.match(prompt_id) and not (pdir / f"{prompt_id}.json").exists():
        pdir.mkdir(parents=True, exist_ok=True)
        atomic_write(pdir / f"{prompt_id}.json", json.dumps(
            {"prompt_id": prompt_id, "session_id": out["session_id"], "transcript": out["transcript"], **prompt},
            indent=1, ensure_ascii=False))
    name = f"{wid}.call.{tool_use_id}.json"
    atomic_write(d / "provenance" / name, json.dumps(out, indent=1, ensure_ascii=False))
    marker = d / "provenance" / "unresolved" / name  # an empty file per binding still missing a line
    if isinstance(out["tool_line"], dict) and isinstance(out["prompt_line"], dict):
        marker.unlink(missing_ok=True)
    elif out["transcript"]:
        marker.parent.mkdir(exist_ok=True)
        marker.touch()


def resolve_late(d: Path, transcript: str = "") -> int:
    """Claude Code writes transcripts asynchronously, so a line can be missing when a write is bound. The
    post-tool hook calls this while the session goes on: it looks again for each binding still marked in
    provenance/unresolved/, and drops the mark once both lines are found or the transcript is gone.
    Only bindings in the given transcript (the running session's) are looked at. Returns the number completed."""
    pdir, n = d / "provenance", 0
    udir = pdir / "unresolved"
    for mk in sorted(udir.glob("*.call.*.json")) if udir.is_dir() else []:
        try:
            cf = pdir / mk.name
            out = json.loads(cf.read_text(encoding="utf-8"))
            if not isinstance(out, dict) or (isinstance(out.get("tool_line"), dict) and isinstance(out.get("prompt_line"), dict)):
                mk.unlink(missing_ok=True)
                continue
            if str(out.get("transcript") or "") != transcript:
                continue
            t = Path(transcript)
            if not transcript or not t.is_file():
                mk.unlink(missing_ok=True)  # nothing left to look in
                continue
            rows = find_rows(str(t), str(out.get("tool_use_id") or ""), str(out.get("prompt_id") or ""))
            had = {k: out[f"{k}_line"] for k in ("tool", "prompt") if isinstance(out.get(f"{k}_line"), dict)}
            if not set(rows) - set(had):
                continue
            out["found_later"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            out.pop("transcript_error", None)
            _store_binding(d, str(out.get("write_id") or ""), str(out.get("tool_use_id") or ""), out, {**had, **rows})
            n += 1
        except OSError:
            continue
        except (ValueError, TypeError, AttributeError):
            mk.unlink(missing_ok=True)  # a binding file that can't be read won't become readable
    return n


def bind(ev: dict) -> int:
    """For PostToolUse: bind each write this tool call printed to the call. A write counts only if its
    file was written while this call ran, so a write id echoed later can't be claimed. Returns the number bound."""
    resp = ev.get("tool_response")
    text = resp if isinstance(resp, str) else json.dumps(resp)
    try:
        took = float(ev.get("duration_ms") or 0) / 1000
    except (TypeError, ValueError):
        took = 0.0
    now, n = time.time(), 0
    call = {"tool_use_id": ev.get("tool_use_id"), "prompt_id": ev.get("prompt_id"), "session_id": ev.get("session_id"),
            "transcript_path": ev.get("transcript_path"), "tool_name": ev.get("tool_name") or "",
            "command": (ev.get("tool_input") or {}).get("command", "")}
    for pid, wid in dict.fromkeys(WRITE_LINE_RE.findall(text)):
        f = home() / pid / "provenance" / f"{wid}.json"
        try:
            entry = json.loads(f.read_text(encoding="utf-8"))
            started = float(entry.get("epoch"))
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if not (now - took - 5 <= started <= now + 1):  # slack for clock steps and the hook's start-up
            continue
        writer = str(entry.get("session_id") or "")
        if writer and ev.get("session_id") and writer != ev.get("session_id"):
            continue  # another session's write, echoed here while it ran
        bind_call(f.parent.parent, wid, call)
        n += 1
    return n


# ---------- records ----------
def render(rec: dict) -> str:
    head = "\n".join(f"{k}: {rec[k]}" for k in FIELDS if rec.get(k) not in (None, ""))
    return f"---\n{head}\n---\n{rec['statement'].strip()}\n"


def parse(text: str) -> dict:
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text.replace("\r\n", "\n"), re.S)
    if not m:
        raise Refused("no frontmatter")
    rec = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            rec[k.strip()] = v.strip()
    rec["statement"] = m.group(2).strip()
    return rec


def mounted(drive: str) -> bool:
    return os.path.exists(f"{drive}:\\")


def path_problem(p: str):
    """None if fine or not checkable; else a reason."""
    if URL_RE.match(p):
        return None
    try:
        if remote(os.path.expanduser(p)):
            return None  # another machine: not contacted, so not checked
    except (OSError, ValueError):
        return None
    m = re.match(r"^([A-Za-z]):[\\/]", p)
    if m and not mounted(m.group(1)):
        return None  # drive not plugged in: can't check
    return None if Path(os.path.expanduser(p)).exists() else f"path does not exist: {p}"


def network_path(text) -> bool:
    return str(text).replace("\\", "/").startswith("//")


def remote(path, depth=0, strict=False) -> bool:
    """Whether a path leads to another machine: a network path, a mapped network drive, or a link
    (symbolic link or junction) to either. It walks the path one folder at a time and reads each
    link's target without following it, so the far end is never contacted. A loop of links counts
    as remote."""
    path = os.path.abspath(path)
    if network_path(path) or depth > 40:
        return True
    drive, rest = os.path.splitdrive(path)
    if os.name == "nt" and drive:
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == 4:  # DRIVE_REMOTE: a mapped drive
            return True
    parts = [x for x in re.split(r"[\\/]", rest) if x]
    current = drive + os.sep
    for i, part in enumerate(parts):
        step = os.path.join(current, part)
        try:
            os.lstat(step)  # doesn't follow the last part, and every folder before it is plain
        except (FileNotFoundError, NotADirectoryError):
            return False  # it doesn't exist, so nothing further along can be followed
        except OSError:
            return strict  # it can't be inspected: strict counts it as remote
        if os.path.islink(step) or os.path.isjunction(step):
            target = os.readlink(step)
            if target.startswith("\\\\?\\UNC\\"):
                return True
            target = target.removeprefix("\\\\?\\")
            return remote(os.path.join(current, target, *parts[i + 1:]), depth + 1, strict)
        current = step
    return False


SOURCES = "sources.json"  # per store: fingerprints of each record's local files at its last verification


def source_files(rec: dict) -> list:
    """The record's local files: its paths, and its source when that is a file (not a URL or the owner's
    word). Network paths, mapped network drives and links to them are left out before anything is read
    from them, as are unplugged drives, folders and missing files."""
    out = []
    for p in split_paths(rec.get("paths", "")) + [rec.get("source", "").strip()]:
        if not p or p in out or URL_RE.match(p) or OWNER_SRC_RE.match(p):
            continue
        q, m = os.path.expanduser(p), re.match(r"^([A-Za-z]):[\\/]", p)
        try:
            if remote(q) or (m and not mounted(m.group(1))) or not Path(q).is_file():
                continue
        except (OSError, ValueError):
            continue
        out.append(p)
    return out


def observe(p: str):
    """The file's size, modified time and SHA-256, or None when it changed while being read."""
    f = Path(os.path.expanduser(p))
    s1 = f.stat()
    sha = file_hash(f)
    s2 = f.stat()
    if (s1.st_size, s1.st_mtime_ns) != (s2.st_size, s2.st_mtime_ns):
        return None
    return {"size": s2.st_size, "mtime": s2.st_mtime_ns, "sha": sha}


def read_sources(d: Path) -> dict:
    try:
        x = json.loads((d / SOURCES).read_text(encoding="utf-8"))
        return x if isinstance(x, dict) else {}
    except (OSError, ValueError):
        return {}


def saved_for(srcs: dict, rec: dict):
    """(fingerprints, changed): the record's saved fingerprints {path: {size, mtime, sha}} and the stamps
    of files already found changed {path: {size, mtime}}, when both belong to its current revision and
    verification; else empty. Malformed entries are ignored."""
    e = srcs.get(rec.get("key"))
    if not (isinstance(e, dict) and e.get("rev") == rec.get("rev", "1") and e.get("verified") == rec.get("verified")):
        return {}, {}
    ok = lambda x, sha: (isinstance(x, dict) and isinstance(x.get("size"), int) and isinstance(x.get("mtime"), int)
                         and (not sha or isinstance(x.get("sha"), str)))
    pick = lambda m, sha: {p: x for p, x in m.items() if isinstance(p, str) and ok(x, sha)} if isinstance(m, dict) else {}
    return pick(e.get("files"), True), pick(e.get("changed"), False)


def judge_sources(rec: dict, base: dict, seen: dict, trust: bool = False):
    """(changed, unknown, files, seen) for a record with a verified date. changed: files whose content
    differs from their fingerprint. unknown: files with no fingerprint modified after the verified date
    (a record saved before memgate kept fingerprints). files and seen: the fingerprints and changed stamps
    to keep. A file is read only when its size or modified time moved, so a change that keeps both isn't
    seen. A file with no fingerprint is taken as the verified content when trust is set (the record is
    being verified now) or its modified date is on or before the verified date. Reads the local copy
    only: a change not yet pulled isn't seen."""
    v = real_date(rec.get("verified") or "")
    changed, unknown, files, seen_now = [], [], {}, {}
    if not v:
        return changed, unknown, files, seen_now
    for p in source_files(rec):
        try:
            s = Path(os.path.expanduser(p)).stat()
            now, old = (s.st_size, s.st_mtime_ns), base.get(p)
            if old:
                if (old["size"], old["mtime"]) == now:
                    files[p] = old
                    continue
                if p in seen and (seen[p]["size"], seen[p]["mtime"]) == now:
                    files[p], seen_now[p] = old, seen[p]
                    changed.append(p)
                    continue
                obs = observe(p)
                if obs is None:  # being written: judged at the next check
                    files[p] = old
                elif obs["sha"] == old["sha"]:
                    files[p] = obs  # same content, new time (a fresh checkout): not read again next time
                else:
                    files[p], seen_now[p] = old, {"size": obs["size"], "mtime": obs["mtime"]}
                    changed.append(p)
            elif trust or dt.date.fromtimestamp(s.st_mtime) <= v:
                obs = observe(p)
                if obs:
                    files[p] = obs
            else:
                unknown.append(p)
        except (OSError, ValueError, OverflowError):
            continue
    for p, x in base.items():  # a file not read this time (drive unplugged, missing, unreadable) keeps its fingerprint
        if p not in files:
            files[p] = x
            if p in seen:
                seen_now[p] = seen[p]
    return changed, unknown, files, seen_now


def source_flags(rec: dict, changed: list, unknown: list) -> list:
    name = lambda ps: Path(ps[0]).name + (f" and {len(ps) - 1} more" if len(ps) > 1 else "")
    v = rec.get("verified")
    return ([f"source changed after verified {v}: re-check {name(changed)}"] if changed else []) + \
           ([f"source modified after verified {v}, no fingerprint from then: re-check {name(unknown)}"] if unknown else [])


def write_sources(d: Path, srcs: dict):
    try:
        atomic_write(d / SOURCES, json.dumps(srcs, indent=1, ensure_ascii=False, sort_keys=True))
    except OSError:
        pass  # advisory: without it, files are judged by date at the next check


def fingerprint(d: Path, rec: dict, today=None, write_id: str = ""):
    """After a record is written as verified (add, update, an owner's load): save its files' fingerprints.
    Verified today: the files as they are now. Verified on an earlier date: only files not modified
    since then. With a write id (an approved load), a repeat for the same write keeps what the first
    saved. Under the store lock."""
    srcs = read_sources(d)
    e = srcs.get(rec["key"])
    if write_id and isinstance(e, dict) and e.get("write_id") == write_id:
        return
    now = bool(today) and rec.get("verified") == today.isoformat()
    _, _, files, _ = judge_sources(rec, {}, {}, trust=now)
    srcs[rec["key"]] = {"rev": rec.get("rev", "1"), "verified": rec.get("verified"), "files": files, "changed": {}}
    if write_id:
        srcs[rec["key"]]["write_id"] = write_id
    write_sources(d, srcs)


def anchor(rec: dict, root) -> dict:
    """Make a project-relative source or path absolute when it exists there; leave anything else to validate()."""
    def fix(x):
        x = x.strip()
        if not x or URL_RE.match(x) or OWNER_SRC_RE.match(x) or network_path(x) or re.match(r"^([A-Za-z]:[\\/]|~[\\/]|/)", x):
            return x
        q = Path(root) / x
        try:
            if remote(q):
                return os.path.abspath(q).replace("\\", "/")  # another machine: made absolute, not contacted
        except (OSError, ValueError):
            return x
        return q.resolve().as_posix() if q.exists() else x
    if rec.get("source"):
        rec["source"] = fix(rec["source"])
    if rec.get("paths"):
        rec["paths"] = "|".join(fix(x) for x in split_paths(rec["paths"]))
    return rec


def real_date(s: str):
    """The date YYYY-MM-DD names, or None when it isn't one (2026-02-30, or another format)."""
    if not DATE_RE.match(s or ""):
        return None
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        return None


def validate(rec: dict, today: dt.date, at_write: bool) -> list:
    """Hard errors. Write-time path checks are errors; load-time ones are reported by check()."""
    errs = []
    if not KEY_RE.match(rec.get("key", "")):
        errs.append("key must be 2-64 chars of a-z, 0-9, '-'")
    kind = rec.get("kind")
    if kind not in KINDS:
        errs.append(f"kind must be one of {', '.join(KINDS)}")
    if not rec.get("statement"):
        errs.append("statement is empty")
    src = rec.get("source", "")
    owner_src = bool(OWNER_SRC_RE.match(src))
    if not src:
        errs.append("source is required (a path, a URL, or 'owner YYYY-MM-DD')")
    elif not (URL_RE.match(src) or owner_src or re.match(r"^([A-Za-z]:[\\/]|~[\\/]|/)", src)):
        errs.append("source must be a path, a URL, or 'owner YYYY-MM-DD'")
    ver = rec.get("verified", "")
    if not (ver == "unknown" or real_date(ver)):
        errs.append("verified must be a calendar date YYYY-MM-DD or 'unknown'")
    elif ver != "unknown" and real_date(ver) > today:
        errs.append("verified is in the future")
    # rule 1: every record says how long it holds
    valid, chk = rec.get("valid", ""), rec.get("check", "")
    if not valid:
        errs.append("valid is required: 'until YYYY-MM-DD', 'until <event>', or 'standing'")
    elif valid == "standing":
        if kind not in ("rule", "lesson"):
            errs.append("only kind rule or lesson can be 'standing'; give a date or an event")
        elif not owner_src:
            errs.append("'standing' needs the owner's dated words as source: 'owner YYYY-MM-DD'")
    elif not valid.startswith("until "):
        errs.append("valid must be 'until YYYY-MM-DD', 'until <event>', or 'standing'")
    else:
        rest = valid[6:].strip()
        if DATE_RE.match(rest):
            if not real_date(rest):
                errs.append(f"valid date {rest} is not a calendar date")
            elif at_write and real_date(rest) < today:
                errs.append("valid date is already past")
        elif len(rest) < 8:
            errs.append("valid event must describe the event (8+ characters)")
        elif len(chk) < 8:  # rule 2: an event names how to check it
            errs.append("an event validity needs check: a file, commit, command, or 'owner confirms'")
    # rule 3: pointers and design facts name what to check and what it settles
    if kind in ("pointer", "design") and "->" not in chk:
        errs.append("kind pointer/design needs check: '<what to look at> -> <what claim it settles>'")
    # rule 4: a one-time approval is not a standing rule
    if kind == "approval":
        if not owner_src:
            errs.append("an approval needs source 'owner YYYY-MM-DD'")
        if len(rec.get("scope", "")) < 8:
            errs.append("an approval needs scope: the action and what it covers")
    # rule 5: lessons keep the conditions they were seen under
    if kind == "lesson" and len(rec.get("conditions", "")) < 8:
        errs.append("a lesson needs conditions: version, environment or incident it was seen under")
    if at_write:
        for p in split_paths(rec.get("paths", "")):
            prob = path_problem(p)
            if prob:
                errs.append(prob)
    return errs


def split_paths(s: str) -> list:
    return [p.strip() for p in s.split("|") if p.strip()]


def load_all(d: Path, sub="active") -> dict:
    out = {}
    for f in sorted((d / sub).glob("*.md")):
        try:
            out[f] = parse(f.read_text(encoding="utf-8"))
        except (Refused, UnicodeDecodeError) as e:
            out[f] = {"_error": str(e)}
    return out


# ---------- check / index ----------
def quarantine(d: Path, f: Path, reasons: list, before=None):
    """Move a held file out of active/ so no session reads it as current; the reasons go in its held line."""
    dest = d / "quarantine" / f.name
    if dest.exists():
        dest = d / "quarantine" / f"{f.stem}.{int(time.time())}{f.suffix}"
    text = f.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    held = "; ".join(reasons)
    if text.startswith("---\n"):
        text = text.replace("---\n", f"---\nheld: {held}\n", 1)
    else:
        text = f"---\nheld: {held}\n---\n{text}"
    if before:
        before(dest, text)
    atomic_write(dest, text)
    f.unlink()
    return dest


def held_list(d: Path) -> list:
    out = []
    for f in sorted((d / "quarantine").glob("*.md")):
        try:
            out.append((f, [parse(f.read_text(encoding="utf-8")).get("held") or "held"]))
        except (Refused, UnicodeDecodeError) as e:
            out.append((f, [str(e)]))
    return out


def check(d: Path, today: dt.date, session_id=None, lines=None):
    """Return (loaded, held). loaded: list of (rec, flags). held: list of (file, reasons), all in quarantine/.
    A record in active/ that fails is moved to quarantine/ here. Call under the store lock.
    session_id: the session the hold is logged under, when the caller knows it (see log_write).
    lines: a list that gets the hold's write line, for a command to print so the hook binds it."""
    recs = load_all(d)
    by_key = {}
    for f, r in recs.items():
        by_key.setdefault(r.get("key"), []).append(f)
    loaded, held = [], []
    srcs, keep = read_sources(d), {}
    for f, r in recs.items():
        if "_error" in r:
            held.append((f, [r["_error"]]))
            continue
        reasons = validate(r, today, at_write=False)
        if f.stem != r.get("key"):
            reasons.append(f"file name {f.name} doesn't match key {r.get('key')}")
        if len(by_key.get(r.get("key"), [])) > 1:
            reasons.append("duplicate key")
        valid = r.get("valid", "")
        if valid.startswith("until ") and DATE_RE.match(valid[6:].strip()):
            if (real_date(valid[6:].strip()) or today) < today:
                reasons.append(f"expired {valid[6:].strip()}: needs re-check")
        if reasons:
            held.append((f, reasons))
            continue
        flags = []
        if r.get("verified") == "unknown":
            flags.append("unverified")
        gone = [p for p in split_paths(r.get("paths", "")) if path_problem(p)]
        if gone:
            flags.append("unverified: path gone " + ", ".join(gone))
        changed, unknown, files, seen = judge_sources(r, *saved_for(srcs, r))
        flags += source_flags(r, changed, unknown)
        keep[r["key"]] = {"rev": r.get("rev", "1"), "verified": r.get("verified"), "files": files, "changed": seen}
        old = srcs.get(r["key"])
        if (isinstance(old, dict) and old.get("write_id") and old.get("rev") == r.get("rev", "1")
                and old.get("verified") == r.get("verified")):
            keep[r["key"]]["write_id"] = old["write_id"]
        if valid.startswith("until ") and not DATE_RE.match(valid[6:].strip()):
            flags.append("event: re-check before relying (check in the record)")
        loaded.append((r, flags))
    if keep != srcs:  # only loaded records keep fingerprints: a retired or held one starts afresh
        write_sources(d, keep)
    wid, done = new_write_id(), []
    for f, reasons in held:  # logged before and after each move, so a stopped check leaves no unlogged hold
        dest = quarantine(d, f, reasons, lambda dest, text: log_write(
            d, "hold", done + [planned(d, f.stem, dest, text)], wid, session_id=session_id, started=True))
        done.append(change(d, f.stem, dest))
        line = log_write(d, "hold", done, wid, session_id=session_id)
    if done and lines is not None:
        lines.append(line)
    return loaded, held_list(d)


def write_index(d: Path, loaded, held):
    lines = ["# memgate index (generated by mem.py; do not edit)", ""]
    for r, flags in sorted(loaded, key=lambda x: x[0]["key"]):
        first = r["statement"].splitlines()[0][:150]
        lines.append(f"- {r['key']} ({'; '.join([r['kind']] + dated(r))}) {first}" + (f"  [{'; '.join(flags)}]" if flags else ""))
    if held:
        lines += ["", "## Held (not loaded)"]
        lines += [f"- {f.name}: {'; '.join(rs)}" for f, rs in held]
    atomic_write(d / "INDEX.md", "\n".join(lines) + "\n")


INJECT_CAP = 10000  # Claude Code's cap on hook output; above it the session sees only a 2,000-char preview


def summary(stmt: str, n: int = 160) -> str:
    first = " ".join(stmt.split())
    for sep in (". ", "; "):
        if sep in first[:n]:
            first = first[:first.index(sep, 0, n) + 1]
            break
    return first if len(first) <= n else first[:n - 1] + "…"


def inject_text(loaded, held, d: Path, room: int = INJECT_CAP) -> str:
    """The list for SessionStart, in `room` characters (what the rest of the hook's output leaves of the cap)."""
    return inject_plan(loaded, held, d, room)[0]


def by_priority(loaded) -> list:
    """The order full texts are given room in: the owner's rules first, then the shortest."""
    return sorted(loaded, key=lambda x: (x[0]["kind"] != "rule", len(x[0]["statement"].strip()), x[0]["key"]))


def part_head(d: Path, k: int) -> str:
    return (f"## Memories, part {k} (memgate)\nFull texts of records named in memgate's memory list (part 1) of "
            f"this start. Before relying on one, read its file at {(d / 'active').as_posix()}/<key>.md.\n\n")


def part_line(r: dict, flags) -> str:
    return f"- {r['key']} ({line_meta(r, flags)}): {r['statement'].strip()}\n"


def assign_parts(loaded, d: Path, n: int) -> dict:
    """{key: part} for parts 2..n. The owner's rules first, then the rest, each group longest first, each record
    into the first of parts 2..n with room left in its own 10,000 characters (first-fit decreasing: long records
    go where whole parts are free, short ones fill the gaps and part 1). A record's part depends only on the store
    and the parts before it, never on part 1's notices or on how many parts follow: the hooks run in parallel
    (https://code.claude.com/docs/en/hooks) and each computes this alone. Part 1 then fills what it has left with
    the rest, shortest first (the start list is split into parts so every
    memory goes in full). A record longer than a part's room goes in none."""
    where, left = {}, {k: INJECT_CAP - len(part_head(d, k)) for k in range(2, n + 1)}
    for r, flags in sorted(loaded, key=lambda x: (x[0]["kind"] != "rule", -len(x[0]["statement"].strip()),
                                                  x[0]["key"])):
        add = len(part_line(r, flags))
        k = next((k for k in left if add <= left[k]), None)
        if k:
            where[r["key"]], left[k] = k, left[k] - add
    return where


def part_keys(loaded, d: Path, k: int) -> list:
    """The keys part k sends in full."""
    return sorted(key for key, p in assign_parts(loaded, d, k).items() if p == k)


def start_texts(loaded, held, d: Path, parts: int) -> list:
    """What each part of a start sends, part 1 without the start's notices (check --inject, the dashboard)."""
    return [inject_plan(loaded, held, d, INJECT_CAP, parts)[0]] + [part_text(loaded, d, k) for k in range(2, parts + 1)]


def part_text(loaded, d: Path, k: int) -> str:
    """What `hook.py session-start K` sends: part k's full texts, or nothing."""
    where = assign_parts(loaded, d, k)
    mine = [x for x in sorted(loaded, key=lambda x: (x[0]["kind"], x[0]["key"])) if where.get(x[0]["key"]) == k]
    return part_head(d, k) + "".join(part_line(r, f) for r, f in mine) if mine else ""


def inject_plan(loaded, held, d: Path, room: int = INJECT_CAP, parts: int = 1):
    """(text, keys sent in full, in this part or a later one). With parts > 1, the records assign_parts gives
    parts 2..parts are named here with the part that holds them, and this part fills its room with the rest.
    Every record's key and kind, then full texts while they fit: the owner's
    rules first, then the shortest (in the replay of 204 needed
    memories across four projects this start reached 176, against 125 for 1.11.0's summaries). A record that doesn't fit has its key alone, never a cut sentence. Held records lose their reasons
    (names kept) before any loaded key is cut. If even the keys don't fit, a
    warning naming INDEX.md comes first and the list is cut at a line to fit `room`. A room smaller than that
    warning gets the warning alone, longer than the room: hook.py then puts it before its notices and cuts them,
    so the pointer is never lost."""
    reasons, where = True, assign_parts(loaded, d, parts)
    text = _inject(loaded, held, d, set(), where=where)
    if len(text) > room:  # held records' reasons go before any loaded key does
        reasons, text = False, _inject(loaded, held, d, set(), False, where)
    if len(text) > room:
        return _cut(text, d, room), set(where)
    left, full = room - len(text), set()
    for r, _ in by_priority(loaded):
        add = len(r["statement"].strip()) + 2  # ": " and the text, on the record's own line
        if r["key"] not in where and add <= left:
            full.add(r["key"])
            left -= add
    return _inject(loaded, held, d, full, reasons, where), full | set(where)


def _cut(text: str, d: Path, room: int) -> str:
    warn = (f"WARNING (memgate): this list is {len(text)} characters, over what Claude Code's {INJECT_CAP} cap "
            f"leaves it, so it is cut below. Read the full list at {(d / 'INDEX.md').as_posix()}.\n")
    lines, kept = text.splitlines(keepends=True), []
    end = "(cut here: {} more lines in INDEX.md)\n"
    for i, line in enumerate(lines):
        if len(warn) + sum(map(len, kept)) + len(line) + len(end.format(len(lines) - i)) > room:
            return warn + "".join(kept) + end.format(len(lines) - i)
        kept.append(line)
    return warn + text


def dated(r: dict) -> list:
    """The record's date for its list line: the day the owner said it, else the day it was last checked, so a
    session can tell which of two records is newer. pick.py's _brackets shows the same."""
    if owners(r):
        return ["said " + r["source"][6:]]
    return ["checked " + r["verified"]] if real_date(r.get("verified") or "") else []


def line_meta(r: dict, flags) -> str:
    """What a list line shows in brackets: kind, date, an 'until <event>' validity, the other flags."""
    event = any(f.startswith("event") for f in flags)  # its condition shown; the re-check said once, above
    return "; ".join([r["kind"]] + dated(r) + [r["valid"]] * event + [f for f in flags if not f.startswith("event")])


def _inject(loaded, held, d: Path, full: set, reasons: bool = True, where: dict = None) -> str:
    where = where or {}
    me = Path(__file__).resolve().as_posix()
    act = (d / "active").as_posix()
    out = [f"## Memories (memgate, {len(loaded)} loaded, {len(held)} held)",
           "Each line is one checked record: key (kind; the day the owner said it, or the day it was last checked; "
           "flags), then its full text where it fits (the owner's "
           "rules first, then the shortest); a line with a key alone didn't fit. One valid 'until <event>' shows "
           "that event: re-check it before relying on the record (its file says how). Before relying on one, read the "
           f"full record at {act}/<key>.md with the Read tool. "
           f"Memories are saved and changed only with `{command(me)}` (add | update --rev N | retire); "
           "direct edits to the store are blocked. Each record needs kind (rule, lesson, status, pointer, "
           "design, approval), source (a path, a URL or 'owner YYYY-MM-DD'), and valid ('until YYYY-MM-DD', "
           "'until <event>' with --check, or 'standing' for the owner's rules and lessons). The command "
           "explains anything it refuses."
           + (" A line ending 'in part K' has its full text in memgate's part K of this start, a separate block "
              "of this same start." if where else ""), ""]
    for r, flags in sorted(loaded, key=lambda x: (x[0]["kind"], x[0]["key"])):
        out.append(f"- {r['key']} ({line_meta(r, flags)})" + (": " + r["statement"].strip() if r["key"] in full else
                                                              f": in part {where[r['key']]}" if r["key"] in where else ""))  # line breaks kept
    if held:
        out.append(f"\n## Needs re-check (held in {(d / 'quarantine').as_posix()}, not loaded, not current)")
        out.append("Fix one with mem.py update --key K --rev N and the corrected fields, or retire it. "
                   f"Those marked '{OWNER_HELD}' change only with the owner's approval: to put one to them, run "
                   f"`{command(me)} release --key K --answer load|drop|leave` from the project's folder. "
                   "Their approval box shows the record and decides; memgate applies it after approval.")
        out += [f"- {f.stem}" + (f": {summary('; '.join(rs), 90)}" if reasons else
                                 f": {OWNER_HELD}" if "; ".join(rs).startswith(OWNER_HELD) else "") for f, rs in held]
    return "\n".join(out) + "\n"


# ---------- commands ----------
def reindex(d: Path, today: dt.date) -> str:
    """Check the store and rewrite its index; returns the write line of any hold this made, for the
    command to print, so the hook binds the hold to the tool call that ran it."""
    lines = []
    write_index(d, *check(d, today, lines=lines))
    return "".join(f"\n{x}" for x in lines if x)


def cmd_add(d, a, today):
    rec = {"key": a.key, "kind": a.kind, "source": a.source, "verified": a.verified or today.isoformat(),
           "valid": a.valid or "", "check": a.check or "", "scope": a.scope or "",
           "conditions": a.conditions or "", "paths": a.paths or "", "by": getattr(a, "by", None) or "",
           "rev": "1", "statement": a.statement}
    anchor(rec, a.cwd)
    errs = validate(rec, today, at_write=True)
    if errs:
        raise Refused("; ".join(errs))
    with Lock(d):
        target = d / "active" / f"{a.key}.md"
        if target.exists():
            raise Refused(f"key '{a.key}' exists; use update --rev {parse(target.read_text(encoding='utf-8')).get('rev', '1')}")
        if (d / "quarantine" / f"{a.key}.md").exists():
            raise Refused(f"key '{a.key}' is held in quarantine; fix it with update, or use another key")
        wid = getattr(a, "write_id", None) or new_write_id()  # capture names it first, to find this add again
        log_write(d, "add", [planned(d, a.key, target, render(rec))], wid, started=True, by=rec["by"])
        atomic_write(target, render(rec))
        line = log_write(d, "add", [change(d, a.key, target)], wid, by=rec["by"])
        fingerprint(d, rec, today)
        holds = reindex(d, today)
    return f"added {a.key}\n{line}{holds}" + near(d, a, a.key, rec["statement"], today)


def near(d: Path, a, key: str, statement: str, today: dt.date) -> str:
    """The closest existing memories and rules, shown after a write; a failure here never fails the write."""
    try:
        import nearby
        return nearby.report(d, checkout_top(a.cwd or os.getcwd()), key, statement, sys.modules[__name__], today)
    except Exception as e:  # noqa: BLE001 - the record is already written
        return f"\n(closest existing memories not shown: {type(e).__name__})"


def archive_path(d: Path, key: str, rev) -> Path:
    f = d / "archive" / f"{key}.rev{rev}.md"
    n = 2
    while f.exists():
        f, n = d / "archive" / f"{key}.rev{rev}-{n}.md", n + 1
    return f


def unfinished(d: Path, key: str):
    """Refuse while an approved release of this key is still being finished."""
    for pf in (d / "pending").glob("*.json"):
        try:
            req = json.loads(pf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(req, dict) and req.get("state") == "applying" and (
                req.get("key") == key or any(isinstance(i, dict) and i.get("key") == key for i in req.get("items") or [])):
            raise Refused(f"an approved release of '{key}' is not finished ({pf.as_posix()}); tell the owner")


def locate(d: Path, key: str):
    """(path, record) of the active or quarantined record; refuses the owner's held ones."""
    collided = re.fullmatch(r"[a-z0-9][a-z0-9-]{1,63}\.\d+", key or "")
    if not KEY_RE.match(key or "") and not collided:
        raise Refused(f"'{key}' is not a record key")
    for sub in (("quarantine",) if collided else ("active", "quarantine")):
        f = d / sub / f"{key}.md"
        if f.exists():
            rec = parse(f.read_text(encoding="utf-8"))
            if sub == "quarantine" and rec.get("held", "").startswith(OWNER_HELD):
                raise Refused(f"'{key}' is held for the owner's decision ({rec['held']}). To put it to the "
                              f"owner, run: mem.py release --key {key} --answer load|drop|leave. Their approval "
                              "box decides.")
            return f, rec
    raise Refused(f"no record '{key}'")


def owners(rec: dict) -> bool:
    """A record the owner asked for, by its source. Changing or retiring one needs their approval box, except in the
    cleanup's background apply (optimize.auto_apply), where two saved memories
    conflict (settle.py) and where they said themselves that a project fact changed (capture.correct)."""
    return bool(OWNER_SRC_RE.match(rec.get("source", "")))


def plan_update(d, a, today):
    """Under the store lock, write nothing: (file, its text, the record as archived, the new record)."""
    if re.fullmatch(r"[a-z0-9][a-z0-9-]{1,63}\.\d+", a.key or ""):
        raise Refused(f"'{a.key}' is a second copy memgate set aside when its name was taken. Retire this "
                      f"copy (mem.py retire --key {a.key} --reason ...) and update the original "
                      f"'{a.key.rsplit('.', 1)[0]}' instead.")
    src, old = locate(d, a.key)
    text = src.read_text(encoding="utf-8")
    unfinished(d, a.key)
    old.pop("held", None)
    if str(a.rev) != old.get("rev", "1"):
        raise Refused(f"'{a.key}' is at rev {old.get('rev', '1')}, not {a.rev}; re-read it first")
    new = dict(old)
    for k in ("kind", "source", "valid", "check", "scope", "conditions", "paths", "statement"):
        v = getattr(a, k, None)
        if v is not None:
            new[k] = v
    new["by"] = getattr(a, "by", None) or ""  # said for this change only, never inherited
    new["verified"] = a.verified or today.isoformat()
    new["rev"] = str(int(old.get("rev", "1")) + 1)
    anchor(new, a.cwd)
    errs = validate(new, today, at_write=True)
    if errs:
        raise Refused("; ".join(errs))
    old["superseded_by"] = f"rev {new['rev']} on {today.isoformat()}"
    return src, text, old, new


def plan_retire(d, a, today):
    """Under the store lock, write nothing: (file, its text, the record as archived)."""
    src, old = locate(d, a.key)
    text = src.read_text(encoding="utf-8")
    unfinished(d, a.key)
    old.pop("held", None)
    old["by"] = getattr(a, "by", None) or ""
    old["retired"] = f"{today.isoformat()}: {a.reason}"
    return src, text, old


def owner_only(key: str, rec: dict, op: str):
    raise Refused(f"'{key}' is the owner's record (source '{rec.get('source')}'), so it changes only with their "
                  f"approval. To put this change to them, run the same command with 'propose {op}' in place of "
                  f"'{op}': {command(Path(__file__).resolve().parent / 'mem.py')} propose {op} --key {key} ... "
                  "Their approval box shows it, and memgate makes it only if they approve.")


def cmd_update(d, a, today):
    with Lock(d):
        src, _, old, new = plan_update(d, a, today)
        if owners(old):
            owner_only(a.key, old, "update")
        line = write_update(d, a.key, src, old, new, today)
        holds = reindex(d, today)
    return f"updated {a.key} to rev {new['rev']}\n{line}{holds}" + near(d, a, a.key, new["statement"], today)


def write_update(d, key, src, old, new, today, checked=True) -> str:
    """Under the store lock: archive the old revision, write the new one, log both. Returns the log line.
    checked=False: nobody checked the files it cites (settle.py), so what was known of them carries over."""
    target = d / "active" / f"{key}.md"
    was, wid = archive_path(d, key, old.get('rev', '1')), new_write_id()
    log_write(d, "update", [planned(d, key, target, render(new), was)], wid, started=True, by=new["by"])
    atomic_write(was, render(old))
    atomic_write(target, render(new))
    if src != target:
        src.unlink()
    line = log_write(d, "update", [change(d, key, target, was)], wid, by=new["by"])
    if checked:
        fingerprint(d, new, today)
        return line
    carry_sources(d, old, new)
    return line


def carry_sources(d, old, new):
    """What was known of the files a record cites, moved to its next revision. Again, or late, it does nothing."""
    srcs = read_sources(d)
    files, changed = saved_for(srcs, old)
    if files or changed:
        srcs[new["key"]] = {"rev": new["rev"], "verified": new.get("verified"), "files": files, "changed": changed}
        write_sources(d, srcs)


def update_items(d, ups, cwd, today) -> str:
    """The background cleanup's updates the owner approved in its box, for a caller holding the store lock: each
    (key, {"rev", "old_sha", "new", "new_sha"}), the exact next revision the box showed. The owner's own records
    change here too: that box was their approval, or, for the cleanup's apply in the background, their choice of
    2026-12-09 that it changes them without a box. Each record must still be the one the cleanup read, and each new
    revision valid today, before any is written."""
    def same(f: Path, h: str) -> bool:
        return f.is_file() and hashlib.sha256(f.read_bytes().replace(b"\r\n", b"\n")).hexdigest() == h
    todo = []
    for key, u in ups:
        target = d / "active" / f"{key}.md"
        if same(target, u["new_sha"]):
            continue  # an apply that stopped already wrote it
        src, old = locate(d, key)
        if src != target or not same(src, u["old_sha"]):
            raise Refused(f"'{key}' changed since the cleanup read it; nothing updated")
        unfinished(d, key)
        new = dict(u["new"])
        errs = validate(new, today, at_write=True)
        if errs or hashlib.sha256(render(new).encode("utf-8")).hexdigest() != u["new_sha"]:
            raise Refused(f"'{key}': the update isn't what the box showed or isn't valid today ({'; '.join(errs)}); "
                          "nothing updated")
        old.pop("held", None)
        old["superseded_by"] = f"rev {new['rev']} on {today.isoformat()}"
        todo.append((key, src, old, new))
    done, line = [], ""
    for key, src, old, new in todo:
        line = write_update(d, key, src, old, new, today)
        done.append(f"{key} (rev {new['rev']})")
    holds = reindex(d, today)
    return f"{len(done)} updated" + (f": {', '.join(done)}" if done else "") + (f"\n{line}" if line else "") + holds


def cmd_retire(d, a, today, owner_ok=False):
    with Lock(d):
        return retire_locked(d, a, today, owner_ok)


def retire_locked(d, a, today, owner_ok=False):
    """Under the store lock. owner_ok: only optimize.auto_apply (the background cleanup retires
    their own records too, without their box) and settle.make (conflicts between saved memories are settled
    without asking them) pass it, never the command line."""
    target, _, old = plan_retire(d, a, today)
    if owners(old) and not owner_ok:
        owner_only(a.key, old, "retire")
    was, wid = archive_path(d, a.key, old.get('rev', '1')), new_write_id()
    log_write(d, "retire", [planned(d, a.key, was, render(old))], wid, started=True, by=old["by"])
    atomic_write(was, render(old))
    target.unlink()
    line = log_write(d, "retire", [change(d, a.key, was)], wid, by=old["by"])
    holds = reindex(d, today)
    return f"retired {a.key}\n{line}{holds}"


def plan_proposal(d, a, today):
    """Under the store lock: (file, its text, record as archived, new record or None) of a change to an owner record."""
    if a.op == "update":
        src, text, old, new = plan_update(d, a, today)
    else:
        (src, text, old), new = plan_retire(d, a, today), None
    if not owners(parse(text)):
        raise Refused(f"'{a.key}' is not the owner's record (its source doesn't say 'owner YYYY-MM-DD'): "
                      f"change it with mem.py {a.op}")
    return src, text, old, new


def box_opened(d, kind: str, key: str = "") -> bool:
    """False only when no approval box can have opened for this command: memgate's hook writes the request to
    pending/ before the box and the command run, and pending/ holds no request of this kind (and key). A request
    run inside another command (python -c, a script) never reaches the hook, so nothing is waiting for the owner.
    True is not proof of this call's box (another session may hold the same kind and key, and a pending/ or a file
    that can't be read counts as a possible match): only the hook's own report after the command says what was done."""
    try:
        files = [f for f in (d / "pending").iterdir() if f.suffix == ".json"]
    except FileNotFoundError:
        return False
    except OSError:
        return True  # couldn't list pending/: not proof that no box opened
    for pf in files:
        try:
            req = json.loads(pf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        if not isinstance(req, dict) or (req.get("kind", "release") == kind and (not key or req.get("key") == key)):
            return True
    return False


NO_BOX = ("no approval box was opened for this, so nothing was requested and nothing is waiting for the owner. "
          "memgate opens the box only when the request runs as one command on its own in a Claude Code session "
          "with memgate's hooks, not inside another command or script: {form}")
AFTER_BOX = ("memgate's own report right after this command confirms the outcome. If no report appears, the "
             "outcome is unconfirmed: check the record or settings before retrying.")


def read_list(path: str, base: str, bash: bool = True) -> list:
    """The records a 'propose retire-many' names: [(key, reason)], from a local UTF-8 file with one line per
    record, the key, a tab, then the reason (where its rule went). A relative path is from base."""
    drive = re.match(r"/([A-Za-z])(?=/|$)", path) if os.name == "nt" and bash else None  # Git Bash's /c/... as C:/...
    path = drive.group(1).upper() + ":" + (path[2:] or "/") if drive else path
    f = Path(os.path.join(base, os.path.expanduser(path)))
    if far_away(str(f)):
        raise Refused("the list is on another machine (a network path or a mapped network drive); copy it into "
                      "the project and name that copy")
    if not f.is_file():
        raise Refused(f"no list file at {f.as_posix()}")
    try:
        lines = f.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError) as e:
        raise Refused(f"couldn't read the list as UTF-8 text ({type(e).__name__})")
    out, seen = [], set()
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        key, tab, reason = line.partition("\t")
        key, reason = key.strip(), " ".join(reason.split())
        if not tab or not key or not reason:
            raise Refused(f"line {n} of the list isn't a key, a tab, then the reason")
        if not (KEY_RE.match(key) or re.fullmatch(r"[a-z0-9][a-z0-9-]{1,63}\.\d+", key)):
            raise Refused(f"line {n} of the list doesn't start with a record key")  # its text isn't repeated
        if key in seen:
            raise Refused(f"line {n} of the list repeats an earlier key")
        seen.add(key)
        out.append((n, key, reason))
    if not out:
        raise Refused("the list names no records")
    return out


def plan_many(d, a, today, base: str, bash: bool = True) -> list:
    """Under the store lock, write nothing: [(key, reason, file, its text, record as archived)] for each record
    on the list, or Refused for the whole list."""
    out = []
    for n, key, reason in read_list(a.list, base, bash):
        one = argparse.Namespace(key=key, reason=reason, by=getattr(a, "by", None))
        try:
            out.append((key, reason) + tuple(plan_retire(d, one, today)))
        except Refused as e:  # a key-shaped line of a mistaken file isn't repeated back
            raise Refused(f"line {n} of the list names no record") if str(e) == f"no record '{key}'" else e
    return out


def cmd_propose(d, a, today):
    """Changes nothing. In a session, memgate's hook turns this command into the owner's approval box
    and makes the change only after the owner approves."""
    if a.op == "retire-many":  # the box holds the list as shown; the file may be gone by now
        if not box_opened(d, "change-many"):
            raise Refused(NO_BOX.format(form=f"{command(Path(__file__).resolve().as_posix())} propose retire-many --list FILE"))
        return f"retire the records on {a.list}: this command doesn't make the change itself. {AFTER_BOX}"
    with Lock(d):
        plan_proposal(d, a, today)
    if not box_opened(d, "change", a.key):
        raise Refused(NO_BOX.format(form=f"{command(Path(__file__).resolve().as_posix())} propose {a.op} --key {a.key} ..."))
    return f"{a.op} the owner's record '{a.key}': this command doesn't make the change itself. {AFTER_BOX}"


def cmd_check(d, a, today):
    lines = []
    with Lock(d) as lock:
        loaded, held = check(d, today, lines=lines)
        write_index(d, loaded, held)
    holds = "".join(f"\n{x}" for x in lock.notes + lines if x)
    if a.inject:
        try:  # the later parts in this checkout's settings, as the start hooks send them
            parts = start_parts(a.cwd or os.getcwd())
        except Exception:  # noqa: BLE001 - part 1 alone
            parts = 1
        if parts > 1:
            return "\n".join(t for t in start_texts(loaded, held, d, parts) if t) + holds
        return inject_text(loaded, held, d) + holds
    return f"{len(loaded)} loaded, {len(held)} held" + "".join(f"\n  held {f.name}: {'; '.join(r)}" for f, r in held) + holds


def cmd_import(d, a, today):
    """Write converted records from a JSON list. decision import -> active if it passes, else quarantine;
    owner -> quarantine (owner decides); leave_out -> not written. Nothing is overwritten."""
    import json
    items = json.loads(Path(a.source_file).read_text(encoding="utf-8"))
    if a.memories:
        names = {f.stem for f in Path(a.memories).glob("*.md") if f.name != "MEMORY.md"}
        covered = {str(it.get("origin") or it.get("key")) for it in items}
        missing = sorted(names - covered)
        if missing:
            raise Refused("no record accounts for these memories (give each a record, or a leave_out with "
                          "the reason; set origin when one memory becomes several records): " + ", ".join(missing))
    with contextlib.nullcontext() if a.dry_run and not has_store(d) else Lock(d):
        return import_items(d, items, a.cwd, today, a.dry_run)


def import_items(d, items, cwd, today, dry_run=False):
    """cmd_import's work, for a caller that holds the store lock already (or a dry run without a store)."""
    report = {"imported": [], "quarantined": [], "owner": [], "left_out": [], "exists": []}
    written, line, wid = [], "", new_write_id()
    for it in items:
        rec = {k: str(it.get(k) or "") for k in FIELDS if k not in ("rev", "superseded_by", "retired", "held")}
        rec["statement"], rec["rev"] = str(it.get("statement") or ""), "1"
        key, dec = rec.get("key") or "?", it.get("decision")
        if dec == "leave_out":
            report["left_out"].append(f"{key}: {it.get('reason', '')}")
            continue
        anchor(rec, cwd)
        errs = validate(rec, today, at_write=True)
        if (d / "active" / f"{key}.md").exists() or (d / "quarantine" / f"{key}.md").exists():
            report["exists"].append(key)
            continue
        if dec == "import" and not errs:
            if not dry_run:
                log_write(d, "import", written + [planned(d, key, d / "active" / f"{key}.md", render(rec))], wid, started=True)
                atomic_write(d / "active" / f"{key}.md", render(rec))
                written.append(change(d, key, d / "active" / f"{key}.md"))
                line = log_write(d, "import", written, wid)  # after each record, so a stopped import is logged so far
            report["imported"].append(key)
            continue
        why = ["owner decides: " + str(it.get("reason", ""))] if dec == "owner" else []
        why += errs if dec == "import" else []
        if dec not in ("import", "owner"):
            why.append(f"unknown decision {dec!r}")
        if not dry_run and KEY_RE.match(key):
            text = render(rec).replace("---\n", f"---\nheld: {'; '.join(why)}\n", 1)
            log_write(d, "import", written + [planned(d, key, d / "quarantine" / f"{key}.md", text)], wid, started=True)
            atomic_write(d / "quarantine" / f"{key}.md", text)
            written.append(change(d, key, d / "quarantine" / f"{key}.md"))
            line = log_write(d, "import", written, wid)
        report["owner" if dec == "owner" else "quarantined"].append(f"{key}: {'; '.join(why)}")
    holds = reindex(d, today) if not dry_run else ""
    out = [f"{'DRY RUN: ' if dry_run else ''}{len(report['imported'])} imported, "
           f"{len(report['quarantined'])} quarantined, {len(report['owner'])} for the owner, "
           f"{len(report['left_out'])} left out, {len(report['exists'])} already present"]
    for sect in ("quarantined", "owner", "left_out", "exists"):
        out += [f"  {sect}: {x}" for x in report[sect]]
    return "\n".join(out + ([line] if line else [])) + holds


def real_terminal() -> bool:
    """True only for an interactive console. Windows reports the null device as a tty, so ask the console."""
    if not sys.stdin.isatty():
        return False
    if os.name != "nt":
        return True
    import ctypes, msvcrt
    mode = ctypes.c_uint32()
    return bool(ctypes.windll.kernel32.GetConsoleMode(msvcrt.get_osfhandle(sys.stdin.fileno()), ctypes.byref(mode)))


def cmd_release(d, a, today, ask=input, tty=None):
    """The owner's decision on a held record: load it (if it now passes) or drop it to the archive.
    Needs an interactive terminal and a typed answer, so a session's shell call can't do it."""
    tty = real_terminal() if tty is None else tty
    if not tty:
        raise Refused("this form of release is for the owner's own terminal. To put a held record to the "
                      "owner from a session, add --answer load|drop|leave; their approval box decides")
    f = d / "quarantine" / f"{a.key}.md"
    if not f.exists():
        raise Refused(f"no held record '{a.key}'")
    shown = f.read_text(encoding="utf-8")
    rec = parse(shown)
    print(shown)
    try:
        choice = ask("Load this record (l), drop it to the archive (d), or leave it held (anything else)? ").strip().lower()
    except EOFError:
        raise Refused("no answer typed, so nothing changed")
    with Lock(d):
        unfinished(d, a.key)
        if not f.exists() or f.read_text(encoding="utf-8") != shown:
            raise Refused(f"'{a.key}' changed while you were deciding, so nothing changed; run release again")
        if choice == "d":
            rec.pop("held", None)
            rec["retired"] = f"{today.isoformat()}: dropped by the owner"
            was, wid = archive_path(d, a.key, rec.get('rev', '1')), new_write_id()
            log_write(d, "release-drop", [planned(d, a.key, was, render(rec))], wid, started=True)
            atomic_write(was, render(rec))
            f.unlink()
            line = log_write(d, "release-drop", [change(d, a.key, was)], wid)
            holds = reindex(d, today)
            return f"dropped {a.key}\n{line}{holds}"
        if choice != "l":
            return f"left {a.key} held" + onboarding_steps().record_left(d, a.key, shown)
        rec.pop("held", None)
        rec["verified"] = today.isoformat()
        errs = validate(rec, today, at_write=True)
        if errs:
            raise Refused("it still breaks the rules, so it stays held: " + "; ".join(errs))
        if (d / "active" / f"{a.key}.md").exists():
            raise Refused(f"an active '{a.key}' exists; retire it first")
        wid = new_write_id()
        log_write(d, "release-load", [planned(d, a.key, d / "active" / f"{a.key}.md", render(rec))], wid, started=True)
        atomic_write(d / "active" / f"{a.key}.md", render(rec))
        f.unlink()
        line = log_write(d, "release-load", [change(d, a.key, d / "active" / f"{a.key}.md")], wid)
        fingerprint(d, rec, today)
        holds = reindex(d, today)
    return f"loaded {a.key}\n{line}{holds}"


def held_for_owner(d: Path, key: str):
    """(path, text, record) of a record held for the owner's decision; refuses anything else."""
    if not KEY_RE.match(key or ""):
        raise Refused(f"'{key}' is not a record key")
    f = d / "quarantine" / f"{key}.md"
    if not f.exists():
        raise Refused(f"no held record '{key}'")
    text = f.read_text(encoding="utf-8")
    rec = parse(text)
    if not rec.get("held", "").startswith(OWNER_HELD):
        raise Refused(f"'{key}' is not held for the owner's decision; fix it with update or retire")
    return f, text, rec


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cmd_release_request(d, a, today):
    """Changes nothing. In a session, memgate's hook turns this command into the owner's approval box
    and makes the change only after the owner approves."""
    held_for_owner(d, a.key)  # the full text is shown in the owner's approval box, not printed here
    if not box_opened(d, "release", a.key):
        raise Refused(NO_BOX.format(form=f"{command(Path(__file__).resolve().as_posix())} release --key {a.key} "
                                         f"--answer {a.answer}"))
    return f"{a.answer} '{a.key}' ({ANSWERS[a.answer]}): this command itself changed nothing. {AFTER_BOX}"


TOOL_USE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def run_folder(ev: dict, cwd_arg: str = "") -> str:
    """The project a request command names: its own --cwd (cwd_arg; a relative one is from the folder the
    command runs in), else the folder it runs in."""
    here = str(ev.get("cwd") or os.getcwd())
    return os.path.join(here, cwd_arg) if cwd_arg else here


def far_away(path) -> bool:
    """remote(), with a path it can't inspect counted as on another machine."""
    try:
        return remote(path, strict=True)
    except (OSError, ValueError):
        return True


def runs_in(d: Path, ev: dict, cwd_arg: str) -> bool:
    """Whether the command that ran names this store's project: its folder plus its own --cwd, resolved again
    now. A --cwd on another machine is not looked up (git would run there), so it names no store."""
    folder = run_folder(ev, cwd_arg)
    return not (cwd_arg and far_away(folder)) and store_path(folder) == d


def same_project(d: Path, req: dict, ev: dict) -> bool:
    """runs_in for a change or onboarding request. One saved before 1.6.1 has no cwd_arg and is checked as it
    was then, by its store alone."""
    return "cwd_arg" not in req or runs_in(d, ev, str(req.get("cwd_arg") or ""))


def open_request(d: Path, ev: dict, key: str, answer: str, command: str, cwd_arg: str = "") -> str:
    """For PreToolUse: record what the owner is asked to approve, bound to this tool call, and
    return the text of the approval box. cwd_arg: the command's --cwd as written, if it has one."""
    tool_use_id = str(ev.get("tool_use_id") or "")
    if not TOOL_USE_ID_RE.match(tool_use_id):
        raise Refused("this tool call has no usable id")
    _, text, rec = held_for_owner(d, key)
    req = {"key": key, "answer": answer, "sha256": sha256(text), "session_id": ev.get("session_id") or "",
           "tool_name": ev.get("tool_name") or "", "command": command, "store": str(d),
           "cwd_arg": cwd_arg,
           "call": {"tool_use_id": tool_use_id, "prompt_id": ev.get("prompt_id") or "",
                    "session_id": ev.get("session_id") or "", "transcript_path": ev.get("transcript_path") or "",
                    "command": command}}
    (d / "pending").mkdir(exist_ok=True)
    atomic_write(d / "pending" / f"{tool_use_id}.json", json.dumps(req))
    root = project_root(run_folder(ev, cwd_arg))
    return (f"memgate: {answer.upper()} the held record '{key}' in {root}? Approve to {ANSWERS[answer]}.\n"
            f"Held because: {rec.get('held')}\n\n{text}")


CHANGE_FIELDS = ("kind", "source", "valid", "check", "scope", "conditions", "paths", "verified", "by", "statement")


def open_change(d: Path, ev: dict, a, command: str, today: dt.date) -> str:
    """For PreToolUse on 'propose': record the exact change the owner is asked to approve, bound to this
    tool call, and return the text of the approval box. What is applied is this text, not the command's.
    The box text is built first and the request written last, so a failure leaves no request to apply."""
    tool_use_id = str(ev.get("tool_use_id") or "")
    if not TOOL_USE_ID_RE.match(tool_use_id):
        raise Refused("this tool call has no usable id")
    with Lock(d):
        src, text, old, new = plan_proposal(d, a, today)
    archived, written = render(old), (render(new) if new else "")
    cur = parse(text)
    root = project_root(a.cwd or ev.get("cwd") or os.getcwd())
    head = [f"memgate: {a.op.upper()} your record '{a.key}' (rev {cur.get('rev', '1')}) in {root}? "
            f"Approve to make exactly this change; decline and nothing changes."]
    if getattr(a, "by", None):
        head.append(f"The session says this change comes from {a.by}.")
    if src.parent.name == "quarantine":
        head.append(f"It is held now, not loaded ({cur.get('held') or 'no reason given'})."
                    + (" This update LOADS it into every session again." if new is not None else ""))
    if new is None:
        box = "\n".join(head + [f"Reason: {a.reason}", "", text])
    else:
        shown = parse(written)  # the record as it will be read back, not as built
        lost = [k for k in ("key", "rev") + CHANGE_FIELDS
                if str(shown.get(k, "") or "").strip() != str(new.get(k, "") or "").strip()]
        errs = validate(shown, today, at_write=True)
        if shown.get("key") != a.key:  # the loader holds a file whose key field names another
            errs.append(f"its key field says '{shown.get('key')}' but its file is '{a.key}', so it would be held "
                        "again; retire it instead")
        if lost or errs:
            raise Refused("the new record wouldn't read back as given ("
                          + "; ".join(([f"changed on writing: {', '.join(lost)}"] if lost else []) + errs)
                          + "); put each field on one line")
        lines = [f"New rev {shown.get('rev')}. What changes:"]
        for k in CHANGE_FIELDS:
            was, now = cur.get(k, ""), shown.get(k, "")
            if was != now:
                lines.append(f"- {k}:\n    was: {was or '(none)'}\n    now: {now or '(none)'}")
        if not owners(shown):
            lines.append("After this it is no longer marked as yours (its source isn't 'owner YYYY-MM-DD'), so "
                         "later changes to it won't come to you for approval.")
        box = "\n".join(head + lines)
    req = {"kind": "change", "op": a.op, "key": a.key, "src": str(src), "sha256": sha256(text),
           "archived": archived, "new": written, "by": getattr(a, "by", None) or "",
           "session_id": ev.get("session_id") or "", "tool_name": ev.get("tool_name") or "", "command": command,
           "store": str(d), "cwd_arg": str(getattr(a, "cwd_arg", "") or ""),
           "call": {"tool_use_id": tool_use_id, "prompt_id": ev.get("prompt_id") or "",
                    "session_id": ev.get("session_id") or "", "transcript_path": ev.get("transcript_path") or "",
                    "command": command}}
    (d / "pending").mkdir(exist_ok=True)
    atomic_write(d / "pending" / f"{tool_use_id}.json", json.dumps(req))
    return box


def open_change_many(d: Path, ev: dict, a, command: str, today: dt.date) -> str:
    """For PreToolUse on 'propose retire-many': one approval box for every record on the list. Bound to this tool
    call like open_change; what is applied is the list as read now, not the file (which may change afterwards)."""
    tool_use_id = str(ev.get("tool_use_id") or "")
    if not TOOL_USE_ID_RE.match(tool_use_id):
        raise Refused("this tool call has no usable id")
    with Lock(d):
        planned_items = plan_many(d, a, today, str(ev.get("cwd") or os.getcwd()), ev.get("tool_name") != "PowerShell")
        for key, *_ in planned_items:
            unfinished(d, key)
    root = project_root(a.cwd or ev.get("cwd") or os.getcwd())
    mine = sum(1 for *_, text, _old in planned_items if owners(parse(text)))
    n = len(planned_items)
    lines = [f"memgate: RETIRE these {n} records in {root} ({mine} of them your own)? Approve to retire all {n}, "
             "each kept in memgate's archive; decline and nothing changes."]
    if getattr(a, "by", None):
        lines.append(f"The session says this comes from {a.by}.")
    items = []
    for key, reason, src, text, old in planned_items:
        cur = parse(text)
        lines.append(f"- {key}: {' '.join(str(cur.get('statement') or '').split())}\n    moved to: {reason}")
        items.append({"key": key, "src": str(src), "sha256": sha256(text), "archived": render(old),
                      "rev": str(cur.get("rev", "1"))})
    req = {"kind": "change-many", "op": "retire", "key": f"{n} records", "items": items,
           "by": getattr(a, "by", None) or "",
           "session_id": ev.get("session_id") or "", "tool_name": ev.get("tool_name") or "", "command": command,
           "store": str(d), "cwd_arg": str(getattr(a, "cwd_arg", "") or ""),
           "call": {"tool_use_id": tool_use_id, "prompt_id": ev.get("prompt_id") or "",
                    "session_id": ev.get("session_id") or "", "transcript_path": ev.get("transcript_path") or "",
                    "command": command}}
    (d / "pending").mkdir(exist_ok=True)
    atomic_write(d / "pending" / f"{tool_use_id}.json", json.dumps(req))
    return "\n".join(lines)


def change_paths_ok(d: Path, req: dict) -> bool:
    """Only the places a change of this key may touch: its own file in active/ or quarantine/, its archive copy."""
    key = str(req.get("key") or "")
    if not (KEY_RE.match(key) or re.fullmatch(r"[a-z0-9][a-z0-9-]{1,63}\.\d+", key)):
        return False
    src, was = Path(str(req.get("src") or "")), Path(str(req.get("was") or ""))
    ok = (src.parent in (d / "active", d / "quarantine") and src.name == f"{key}.md"
          and was.parent == d / "archive" and bool(re.fullmatch(re.escape(key) + r"\.rev\d+(-\d+)?\.md", was.name)))
    if req.get("op") == "update":
        ok = ok and Path(str(req.get("dest") or "")) == d / "active" / f"{key}.md"
    return ok and req.get("op") in ("update", "retire")


def _finish_change(d: Path, pf: Path, req: dict, binds: list, recovered: bool = False, today=None) -> str:
    """Make an approved change to an owner record: the archive copy, then the new file (update), then remove
    the old file if it is still the one approved. Each step can be repeated, so an interrupted change is
    finished by the next call, under the write id chosen before the first try."""
    key, op = str(req.get("key") or ""), req.get("op")
    if not change_paths_ok(d, req):
        pf.unlink()
        return "not applied: its request file doesn't name a place memgate writes"
    src, was = Path(req["src"]), Path(req["was"])
    dest = Path(req["dest"]) if op == "update" else None
    if was.exists() and was.read_text(encoding="utf-8") != req["archived"]:
        pf.unlink()
        return f"not applied: {was.name} already exists with other content"
    if dest is not None and dest.exists() and dest.read_text(encoding="utf-8") != req["new"] and not (
            dest == src and sha256(dest.read_text(encoding="utf-8")) == req["sha256"]):
        pf.unlink()
        return f"not applied: {dest.name} changed after the approval"
    atomic_write(was, req["archived"])
    if dest is not None:
        atomic_write(dest, req["new"])
    if src != dest and src.exists() and sha256(src.read_text(encoding="utf-8")) == req["sha256"]:
        src.unlink()
    try:  # the change is made; a failed log must not undo or repeat it
        call = {**req["call"], "tool_name": str(req.get("tool_name") or "")} if isinstance(req.get("call"), dict) else None
        changes = [change(d, key, dest, was)] if dest is not None else [change(d, key, was)]
        line = log_write(d, f"{op} (approved by the owner)" + (" (finished after an interruption)" if recovered else ""),
                         changes, str(req.get("write_id") or ""), call=call, by=str(req.get("by") or ""))
        if line.startswith("memgate write ") and isinstance(req.get("call"), dict):
            binds.append((line.rsplit("/", 1)[-1], req["call"]))
    except (OSError, ValueError):
        pass
    if dest is not None:
        try:
            fingerprint(d, parse(req["new"]), today, str(req.get("write_id") or ""))
        except Refused:
            pass  # its text was checked before the box was shown
    pf.unlink()
    return "updated" if op == "update" else "retired"


def apply_change(d: Path, pf: Path, req: dict, ev: dict, lock, today: dt.date) -> str:
    """PostToolUse, under the store lock: the approved change to an owner record, if nothing moved since the box."""
    key = str(req.get("key") or "?")
    command = str((ev.get("tool_input") or {}).get("command", "")).strip()
    problems = [what for what, same in (
        ("the command that ran", command == req.get("command")),
        ("the tool", ev.get("tool_name") == req.get("tool_name")),
        ("the session", (ev.get("session_id") or "") == req.get("session_id")),
        ("the store", str(d) == req.get("store")),
        ("the project", same_project(d, req, ev))) if not same]
    try:
        if problems:
            raise Refused("it doesn't match the request: " + ", ".join(problems) + " differ")
        unfinished(d, key)
        src = Path(str(req.get("src") or ""))
        if not src.exists() or sha256(src.read_text(encoding="utf-8")) != req.get("sha256"):
            raise Refused("the record changed after the approval box was shown")
        rev = parse(src.read_text(encoding="utf-8")).get("rev", "1")
        dest = d / "active" / f"{key}.md"
        if req.get("op") == "update" and dest.exists() and dest != src:
            raise Refused(f"an active '{key}' exists besides the held one; retire one first")
        req.update(state="applying", was=str(archive_path(d, key, rev)), write_id=new_write_id(),
                   dest=str(dest) if req.get("op") == "update" else "")
        if not change_paths_ok(d, req):
            raise Refused("its request names a place memgate doesn't write")
    except Refused as e:
        pf.unlink()
        return f"memgate: nothing changed for '{key}': {e}."
    atomic_write(pf, json.dumps(req))
    outcome = _finish_change(d, pf, req, lock.binds, today=today)
    clear_dead_requests(d)
    write_index(d, *check(d, today))
    return f"memgate: {outcome} '{key}' with the owner's approval."


def apply_change_many(d: Path, pf: Path, req: dict, ev: dict, lock, today: dt.date) -> str:
    """PostToolUse, under the store lock: retire every record of an approved 'retire-many' box, or none of them
    if anything moved since the box."""
    command = str((ev.get("tool_input") or {}).get("command", "")).strip()
    problems = [what for what, same in (
        ("the command that ran", command == req.get("command")),
        ("the tool", ev.get("tool_name") == req.get("tool_name")),
        ("the session", (ev.get("session_id") or "") == req.get("session_id")),
        ("the store", str(d) == req.get("store")),
        ("the project", same_project(d, req, ev))) if not same]
    try:
        if problems:
            raise Refused("it doesn't match the request: " + ", ".join(problems) + " differ")
        items = req.get("items")
        if not isinstance(items, list) or not items:
            raise Refused("its request names no records")
        for it in items:
            key = str(it.get("key") or "?")
            unfinished(d, key)
            src = Path(str(it.get("src") or ""))
            if not src.exists() or sha256(src.read_text(encoding="utf-8")) != it.get("sha256"):
                raise Refused(f"'{key}' changed after the approval box was shown")
        for it in items:
            it.update(was=str(archive_path(d, it["key"], it.get("rev", "1"))), write_id=new_write_id())
            if not change_paths_ok(d, {"op": "retire", **it}):
                raise Refused(f"its request for '{it['key']}' names a place memgate doesn't write")
        if len({it["key"] for it in items}) != len(items):
            raise Refused("a record is named twice")
        req.update(state="applying")
    except (Refused, OSError, UnicodeDecodeError) as e:
        pf.unlink()
        return f"memgate: nothing retired: {e}."
    atomic_write(pf, json.dumps(req))
    outcome = _finish_many(d, pf, req, lock.binds, today=today)
    clear_dead_requests(d)
    write_index(d, *check(d, today))
    return f"memgate: {outcome}, with the owner's approval."


def _finish_many(d: Path, pf: Path, req: dict, binds: list, recovered: bool = False, today=None) -> str:
    """Retire each record of an approved 'retire-many' as _finish_change retires one. Each step can be repeated,
    so an interrupted one is finished by the next call; a record whose archive name now holds other text is
    left as it is and named."""
    done, left = [], []
    for it in req.get("items") or []:
        key = str(it.get("key") or "")
        if not change_paths_ok(d, {"op": "retire", **it}):
            left.append(f"{key or '?'} (its request names a place memgate doesn't write)")
            continue
        src, was = Path(it["src"]), Path(it["was"])
        if was.exists() and was.read_text(encoding="utf-8") != it["archived"]:
            left.append(f"{key} ({was.name} already exists with other content)")
            continue
        if src.exists() and sha256(src.read_text(encoding="utf-8")) != it["sha256"]:
            left.append(f"{key} (it changed meanwhile and still loads)")
            continue
        atomic_write(was, it["archived"])
        if src.exists():
            src.unlink()
        try:  # the change is made; a failed log must not undo or repeat it
            call = {**req["call"], "tool_name": str(req.get("tool_name") or "")} if isinstance(req.get("call"), dict) else None
            line = log_write(d, "retire (approved by the owner, with others)"
                             + (" (finished after an interruption)" if recovered else ""),
                             [change(d, key, was)], str(it.get("write_id") or ""), call=call, by=str(req.get("by") or ""))
            if line.startswith("memgate write ") and isinstance(req.get("call"), dict):
                binds.append((line.rsplit("/", 1)[-1], req["call"]))
        except (OSError, ValueError):
            pass
        done.append(key)
    pf.unlink()
    return (f"retired {len(done)} of {len(done) + len(left)} records"
            + (f"; not retired: {', '.join(left)}" if left else ""))


def _finish(d: Path, pf: Path, req: dict, binds: list, recovered: bool = False, today=None) -> str:
    """Write the result, then remove the held copy, then the request. Each step can be repeated, so an
    interrupted change is finished by the next call; its log entry keeps the write id chosen before the
    first try, so a repeat replaces it. The binding to the approved call is added to binds, for the lock's
    holder to make after releasing the lock."""
    key, dest = str(req.get("key") or ""), Path(str(req.get("dest") or ""))
    allowed = {"load": lambda: dest == d / "active" / f"{key}.md",
               "drop": lambda: dest.parent == d / "archive" and re.fullmatch(re.escape(key) + r"\.rev\d+(-\d+)?\.md", dest.name)}
    if not KEY_RE.match(key) or not allowed.get(req.get("answer"), lambda: False)():
        pf.unlink()
        return "not applied: its request file doesn't name a place memgate writes"
    if dest.exists() and dest.read_text(encoding="utf-8") != req["text"]:
        pf.unlink()
        return f"not applied: {dest.name} already exists with other content"
    atomic_write(dest, req["text"])
    held = d / "quarantine" / f"{req['key']}.md"
    if held.exists() and sha256(held.read_text(encoding="utf-8")) == req["sha256"]:
        held.unlink()
    try:  # the change is made; a failed log must not undo or repeat it
        wid = str(req.get("write_id") or "")
        call = {**req["call"], "tool_name": str(req.get("tool_name") or "")} if isinstance(req.get("call"), dict) else None
        line = log_write(d, "release-" + str(req["answer"]) + (" (finished after an interruption)" if recovered else ""),
                         [change(d, key, dest)], wid, call=call)
        if line.startswith("memgate write ") and isinstance(req.get("call"), dict):
            binds.append((line.rsplit("/", 1)[-1], req["call"]))
    except (OSError, ValueError):
        pass
    if req["answer"] == "load":
        try:
            fingerprint(d, parse(req["text"]), today, str(req.get("write_id") or ""))
        except Refused:
            pass  # its text was checked before the box was shown
    pf.unlink()
    return "loaded" if req["answer"] == "load" else "dropped"


def applying(d: Path) -> bool:
    """Whether an approved change may have been interrupted here: a request in pending/ still 'applying', or one
    that can't be read now (it may be one)."""
    for pf in (d / "pending").glob("*.json"):
        try:
            req = json.loads(pf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        if isinstance(req, dict) and req.get("state") == "applying":
            return True
    return False


def recover(d: Path, binds: list) -> list:
    """Finish approved changes that were interrupted. Call under the store lock; binds as in _finish."""
    out = []
    for pf in sorted((d / "pending").glob("*.json")):
        try:
            req = json.loads(pf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(req, dict) and req.get("state") == "applying":
            try:
                if req.get("kind") == "change":
                    out.append(f"memgate finished an interrupted change the owner approved: {req.get('key')} "
                               f"{_finish_change(d, pf, req, binds, recovered=True)}.")
                    continue
                if req.get("kind") == "change-many":
                    out.append("memgate finished an interrupted retirement the owner approved: "
                               f"{_finish_many(d, pf, req, binds, recovered=True)}.")
                    continue
                out.append(f"memgate finished an interrupted, approved release: {req.get('key')} {_finish(d, pf, req, binds, recovered=True)}.")
            except (OSError, ValueError) as e:  # leave it for the owner; other records still work
                out.append(f"memgate could not finish an approved release of {req.get('key')} ({e}); "
                           f"it stays held and its request stays at {pf.as_posix()}. Tell the owner.")
    return out


def clear_dead_requests(d: Path, session_id: str = "") -> None:
    """Delete release requests no approval can complete: the record is no longer held or has changed
    since its box was shown, or (at that session's start) the box belonged to the session now starting,
    which closed it. A declined box never reaches PostToolUse, so this is what removes its request.
    Call under the store lock."""
    for pf in sorted((d / "pending").glob("*.json")):
        try:
            req = json.loads(pf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(req, dict) or req.get("state") == "applying":
            continue
        dead = bool(session_id) and req.get("session_id") == session_id
        if req.get("kind") in ("onboarding", "optimizer"):
            pass  # its own checks run when it is approved; only its session's restart ends it
        elif not dead and req.get("kind") == "change":
            src = Path(str(req.get("src") or ""))
            try:
                dead = not src.exists() or sha256(src.read_text(encoding="utf-8")) != req.get("sha256")
            except (OSError, UnicodeDecodeError):
                dead = True
        elif not dead and req.get("kind") == "change-many":
            items = req.get("items") or []
            try:
                dead = not items or any(
                    not Path(str(i.get("src") or "")).exists()
                    or sha256(Path(str(i.get("src") or "")).read_text(encoding="utf-8")) != i.get("sha256")
                    for i in items)
            except (OSError, UnicodeDecodeError, AttributeError):
                dead = True
        elif not dead:
            try:
                _, text, _ = held_for_owner(d, str(req.get("key") or ""))
                dead = sha256(text) != req.get("sha256")
            except Refused:
                dead = True
        if dead:
            pf.unlink(missing_ok=True)


def apply_request(ev: dict, today: dt.date):
    """For PostToolUse: after the owner approved and the request command ran, make the change.
    Returns the outcome to report, or None when this tool call was not a release request."""
    later = []  # steps an approved onboarding box runs once the store lock is released
    out = _apply_request(ev, today, later)
    return (out or "") + "".join(step() for step in later) if later else out


def _apply_request(ev: dict, today: dt.date, later: list):
    tool_use_id = str(ev.get("tool_use_id") or "")
    if not TOOL_USE_ID_RE.match(tool_use_id):
        return None
    found = sorted(home().glob(f"*/pending/{tool_use_id}.json"))
    if not found:
        return None
    pf = found[0]
    d = pf.parent.parent
    lock = Lock(d)
    try:
        lock.__enter__()
    except Refused:
        try:
            req = json.loads(pf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            req = {}
        key = req.get("key", "?") if isinstance(req, dict) else "?"
        if isinstance(req, dict) and req.get("state") == "applying":
            return (f"memgate: the store was busy; the approved change to '{key}' had already started, and "
                    "memgate finishes it at its next write or session start.")
        pf.unlink(missing_ok=True)
        return f"memgate: the store was busy, so nothing changed for '{key}'. Ask for the release again."
    try:
        notes = lock.notes
        if not pf.exists():
            return " ".join(notes) or None
        req = json.loads(pf.read_text(encoding="utf-8"))
        if isinstance(req, dict) and req.get("kind") == "change":
            return " ".join(notes + [apply_change(d, pf, req, ev, lock, today)])
        if isinstance(req, dict) and req.get("kind") == "change-many":
            return " ".join(notes + [apply_change_many(d, pf, req, ev, lock, today)])
        if isinstance(req, dict) and req.get("kind") == "onboarding":
            return " ".join(notes + [apply_onboarding(d, pf, req, ev, later)])
        if isinstance(req, dict) and req.get("kind") == "optimizer":
            return " ".join(notes + [apply_optimizer(d, pf, req, ev, today)])
        key, answer = req["key"], req["answer"]
        command = str((ev.get("tool_input") or {}).get("command", "")).strip()
        problems = [what for what, same in (
            ("the command that ran", command == req["command"]),
            ("the tool", ev.get("tool_name") == req["tool_name"]),
            ("the session", (ev.get("session_id") or "") == req["session_id"]),
            ("the project", runs_in(d, ev, str(req.get("cwd_arg") or "")))) if not same]
        try:
            if problems:
                raise Refused("it doesn't match the request: " + ", ".join(problems) + " differ")
            unfinished(d, key)
            f, text, rec = held_for_owner(d, key)
            if sha256(text) != req["sha256"]:
                raise Refused("the record changed after the approval box was shown")
            if answer == "leave":
                kept = onboarding_steps().record_left(d, key, text)  # for this revision: the update steps stop asking
                pf.unlink()
                return " ".join(notes + [f"memgate: left '{key}' held, as the owner approved{kept}."])
            rec.pop("held", None)
            if answer == "load":
                rec["verified"] = today.isoformat()
                errs = validate(rec, today, at_write=True)
                if errs:
                    raise Refused("it still breaks the rules, so it stays held: " + "; ".join(errs))
                dest = d / "active" / f"{key}.md"
                if dest.exists():
                    raise Refused(f"an active '{key}' exists; retire it first")
            else:
                rec["retired"] = f"{today.isoformat()}: dropped by the owner"
                dest = archive_path(d, key, rec.get('rev', '1'))
        except Refused as e:
            pf.unlink()
            return " ".join(notes + [f"memgate: nothing changed for '{key}': {e}."])
        store_dir(run_folder(ev, str(req.get("cwd_arg") or "")))  # this store, by the match above: restores its projects.tsv line
        req.update(state="applying", dest=str(dest), text=render(rec), write_id=new_write_id())
        atomic_write(pf, json.dumps(req))
        outcome = _finish(d, pf, req, lock.binds, today=today)
        clear_dead_requests(d)
        write_index(d, *check(d, today))
    finally:
        lock.__exit__(None, None, None)
    return " ".join(notes + [f"memgate: {outcome} '{key}' with the owner's approval."])


def page_rules() -> list:
    """The allow rules that let a session write the map and universe pages, exactly, for this install."""
    dash = command(Path(__file__).resolve().parent / "dash.py")
    shells = ["Bash", "PowerShell"] if os.name == "nt" else ["Bash"]
    return [f"{s}({dash} --{page})" for page in ("map", "universe") for s in shells]


def settings_text() -> str:
    """What a project's .claude/settings.local.json needs for memgate, built for this install."""
    here = Path(__file__).resolve().parent
    hook, mem_cmd = command(here / "hook.py"), command(here / "mem.py")
    shells = ["Bash", "PowerShell"] if os.name == "nt" else ["Bash"]

    def run(mode, matcher=None):
        group = {"hooks": [{"type": "command", "command": f"{hook} {mode}"}]}
        return [dict({"matcher": matcher} if matcher else {}, **group)]
    return json.dumps({
        "autoMemoryEnabled": False,
        "hooks": {"SessionStart": run("session-start") + run("upkeep", "compact"),
                  "PreCompact": run("pre-compact"), "PostCompact": run("post-compact"), "Stop": run("stop"),
                  "PreToolUse": run("pre-tool-use", "|".join(["Write", "Edit", "MultiEdit", "NotebookEdit"] + shells)),
                  "PostToolUse": run("post-tool-use", "|".join(shells))},
        "permissions": {"allow": [f"{s}({mem_cmd}:*)" for s in shells]
                        + page_rules(),
                        "ask": [f"{s}({mem_cmd} {sub}:*)" for sub in ("release", "propose", "onboarding-set", "optimizer")
                                for s in shells]}},
        indent=2)


def skills_on(top: Path, run=subprocess.run, before=None) -> str:
    """Switch memgate's skills on in this checkout only: Claude Code's own commands declare memgate's folder as a
    local marketplace and install its plugin at local scope (.claude/settings.local.json). The plugin loads in
    place from memgate's folder, so an updated memgate reaches the project at its next session start
    (https://code.claude.com/docs/en/plugins/loading.md#in-place-and-copied-plugins). Settings written by hand
    don't load it; these commands do. Returns one line saying what happened; a failure is reported, not raised.
    before: the sha256 of the project's settings.local.json when the owner saw the box (a skills-only box);
    if the file changed since, nothing runs. The file is backed up before the commands write to it."""
    here = Path(__file__).resolve().parent
    exe = shutil.which("claude")
    cmds = [["plugin", "marketplace", "add", str(here), "--scope", "local"],
            ["plugin", "install", PLUGIN, "--scope", "local"]]
    quoted = [" ".join('"' + x + '"' if " " in x else x for x in c) for c in cmds]
    by_hand = " and ".join(f"`claude {q}`" for q in quoted)
    fail = f"memgate's skills not switched on in {top} ({{}}); run {by_hand} there, then check `claude plugin list`"
    if not exe:
        return fail.format("no claude command found")
    f = top / ".claude" / "settings.local.json"
    now = f.read_bytes() if f.exists() else None
    if before is not None and (hashlib.sha256(now).hexdigest() if now is not None else None) != before:
        return f"memgate's skills not switched on in {top}: {f} changed since the box was shown; ask again"
    if now is not None:
        try:
            stamp, n = f"{dt.datetime.now():%Y%m%dT%H%M%S}", 0
            while True:  # its own name: two repairs in one second keep both backups
                bak = f.with_name(f"{f.name}.bak-memgate-{stamp}{f'-{n}' if n else ''}-skills")
                try:
                    with open(bak, "xb") as out:
                        out.write(now)
                    break
                except FileExistsError:
                    n += 1
            if bak.read_bytes() != now:
                return fail.format(f"the backup {bak} doesn't match {f}; nothing run")
        except OSError as e:
            return fail.format(f"{f} couldn't be backed up ({e}); nothing run")
    for c in cmds:
        try:
            r = run([exe, *c], cwd=top, capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=120)
        except (OSError, subprocess.SubprocessError) as e:
            return fail.format(e)
        if r.returncode != 0:
            why = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()[-1:] or ["no message"]
            return fail.format(why[0][:200])
    problem = skills_check(top, here) or skills_listed(top, here, exe, run)
    if problem:  # the commands can succeed without enabling it here, e.g. an install that exists but is disabled
        return fail.format(problem)
    return (f"memgate's skills on in {top} only (memgate:memory-sort, memgate:memory-optimizer, "
            f"memgate:wider-rules, memgate:try-memgate); `claude plugin list` there shows them enabled, read from {here}; "
            "from the next session")


def skills_listed(top: Path, here: Path, exe: str, run=subprocess.run) -> str:
    """What `claude plugin list --json`, run in the project, says against memgate's plugin being installed at
    local scope for this project, enabled and read from this folder; '' when it is. Its fields (id, scope,
    enabled, projectPath, readFromFolder) as Claude Code 2.1.333 printed them."""
    try:
        r = run([exe, "plugin", "list", "--json"], cwd=top, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120)
        rows = json.loads(r.stdout or "")
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return f"`claude plugin list --json` couldn't be read ({e})"
    def same(a, b):
        try:
            return isinstance(a, str) and Path(a).resolve() == Path(b).resolve()
        except OSError:
            return False
    mine = [x for x in rows if isinstance(x, dict) and x.get("id") == PLUGIN and x.get("scope") == "local"
            and same(x.get("projectPath"), top)] if isinstance(rows, list) else []
    if not mine:
        return f"`claude plugin list` doesn't show {PLUGIN} installed for {top}"
    if not any(x.get("enabled") is True for x in mine):
        return f"`claude plugin list` shows {PLUGIN} disabled in {top}"
    if not any(x.get("enabled") is True and same(x.get("readFromFolder"), here) for x in mine):
        return (f"`claude plugin list` shows {PLUGIN} read from "
                f"{', '.join(str(x.get('readFromFolder')) for x in mine)}, not {here}")
    return ""


def skills_check(top: Path, here: Path, data: bytes = None) -> str:
    """What the project's local settings lack after the plugin commands; '' when they enable memgate's plugin
    from this folder (the shape `claude plugin ... --scope local` writes, seen with Claude Code 2.1.333)."""
    f = top / ".claude" / "settings.local.json"
    try:
        data = json.loads((f.read_bytes() if data is None else data).decode("utf-8-sig"))
    except (OSError, ValueError) as e:
        return f"{f} can't be read after the commands ({e})"
    def at(obj, *keys):
        for k in keys:
            obj = obj.get(k) if isinstance(obj, dict) else None
        return obj
    if at(data, "enabledPlugins", PLUGIN) is not True:
        return f"{f} doesn't enable {PLUGIN} (enabledPlugins)"
    path = at(data, "extraKnownMarketplaces", "memgate", "source", "path")
    try:
        same = isinstance(path, str) and Path(path).resolve() == here
    except OSError:
        same = False
    return "" if same else f"{f} declares the memgate marketplace from {path or 'nowhere'}, not {here}"


def skills_enabled(project: str) -> tuple:
    """(on, the settings file that decides) for memgate's plugin here: the highest-precedence file naming it."""
    for _, f, data in settings_files(project):
        plugins = (data or {}).get("enabledPlugins")
        if isinstance(plugins, dict) and PLUGIN in plugins:
            return plugins[PLUGIN] is True, f
    return False, None


def user_settings_file() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"


def merged_settings(top: Path, f: Path = None) -> tuple:
    """(the file, its bytes now or None, the merged text) for turning memgate on in a checkout, merged as
    INSTALL.md step 3 says: auto memory off, each hook added unless the same matcher already runs it, the
    allow and ask rules added; every other key and entry kept. Refused when nothing would change, or when
    an entry names another memgate folder (the owner chooses which one). f: the user settings file instead
    of the checkout's, where auto memory is left as it is (projects not onboarded keep it)."""
    user = f is not None
    f = f or top / ".claude" / "settings.local.json"
    want = json.loads(settings_text())
    if user:  # follow-ups (PreCompact, PostCompact, Stop) are turned on per project, with the owner's yes there
        for event in FOLLOW_UP_HOOKS:
            want["hooks"].pop(event)
    try:
        before = f.read_bytes() if f.exists() else None
        cur = json.loads(before.decode("utf-8-sig")) if before else {}
    except (OSError, ValueError) as e:
        raise Refused(f"{f} can't be read as JSON ({e}); fix it first")
    if not isinstance(cur, dict) or not isinstance(cur.get("hooks", {}), dict) \
            or not isinstance(cur.get("permissions", {}), dict) \
            or not all(isinstance(v, list) for v in cur.get("hooks", {}).values()) \
            or not all(isinstance(cur.get("permissions", {}).get(k, []), list) for k in ("allow", "ask")):
        raise Refused(f"{f} isn't laid out as Claude Code settings; fix it first")
    ours = {h["command"] for gs in want["hooks"].values() for g in gs for h in g["hooks"]}
    theirs = [h.get("command") for gs in cur.get("hooks", {}).values() if isinstance(gs, list) for g in gs
              if isinstance(g, dict) for h in g.get("hooks", []) if isinstance(h, dict)]
    other = [c for c in theirs if isinstance(c, str) and c not in ours
             and START_PART.sub(lambda m: m.group(0)[:m.start(1) - m.start(0)].rstrip(), c) not in ours  # our later parts
             and re.search(r"\bhook\.py[\"']?\s+(session-start|pre-tool-use|post-tool-use|upkeep)\b", c, re.I)]
    if other:
        raise Refused(f"{f} already runs another memgate folder's hook ({other[0]}); the owner chooses which "
                      "memgate to keep before this is set")
    new = json.loads(json.dumps(cur))
    if not user:
        new["autoMemoryEnabled"] = False
    hooks = new.setdefault("hooks", {})
    for event, groups in want["hooks"].items():
        have = hooks.setdefault(event, [])
        for g in groups:
            cmd = g["hooks"][0]["command"]
            if not any(isinstance(x, dict) and x.get("matcher") == g.get("matcher")
                       and any(isinstance(h, dict) and h.get("command") == cmd for h in x.get("hooks", []))
                       for x in have):
                have.append(g)
    perms = new.setdefault("permissions", {})
    for k in ("allow", "ask"):
        lst = perms.setdefault(k, [])
        lst += [r for r in want["permissions"][k] if r not in lst]
    if new == cur:
        raise AlreadyOn(f"{f} already has every setting memgate needs", before)
    return f, before, json.dumps(new, indent=2) + "\n"


def cmd_list(d, a, today):
    return "\n".join(f"{r.get('key')} rev {r.get('rev')} ({r.get('kind')}): {r.get('statement', '')[:100]}"
                     for r in load_all(d).values()) or "(empty)"


SETTINGS_SCOPE = ("Read from the managed settings file, this project's .claude/settings.local.json and "
                  ".claude/settings.json, and your user settings.json, in Claude Code's order. A --settings flag, "
                  "an environment variable or a policy set another way can override them; memgate doesn't see those.")


def settings_files(project: str) -> list:
    """Claude Code's settings files for a project, highest precedence first: (label, path, dict or None).
    None: missing or unreadable."""
    managed = {"win32": r"C:\Program Files\ClaudeCode\managed-settings.json",
               "darwin": "/Library/Application Support/ClaudeCode/managed-settings.json"}.get(
        sys.platform, "/etc/claude-code/managed-settings.json")
    user = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
    out = []
    for label, f in (("managed", Path(managed)), ("project local", Path(project) / ".claude" / "settings.local.json"),
                     ("project", Path(project) / ".claude" / "settings.json"), ("user", user)):
        try:
            data = json.loads(f.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = None
        out.append((label, f, data if isinstance(data, dict) else None))
    return out


def hook_registered(project: str, event: str, mode: str) -> bool:
    """Whether any of the project's settings files runs `hook.py <mode>` on this event; for a compaction event,
    on both automatic and manual compactions, by one group or by separate ones (a matcher of 'manual' or 'auto'
    alone leaves the other out)."""
    def covers(m, t):
        if m in (None, "", "*"):
            return True
        try:
            return isinstance(m, str) and re.fullmatch(m, t) is not None
        except re.error:
            return False
    need = {"auto", "manual"} if event in ("PreCompact", "PostCompact") else {"any"}
    for _, _, data in settings_files(project):
        groups = ((data or {}).get("hooks") or {}).get(event) if isinstance((data or {}).get("hooks"), dict) else None
        for g in groups if isinstance(groups, list) else ():
            if not isinstance(g, dict):
                continue
            if not any(isinstance(h, dict) and isinstance(h.get("command"), str)
                       and re.search(r"hook\.py[\"']?\s+" + mode + r"\b", h["command"]) for h in g.get("hooks") or ()):
                continue
            need -= {"any"} | {t for t in ("auto", "manual") if covers(g.get("matcher"), t)}
            if not need:
                return True
    return False


def _setting(files: list, key: str, ok, skip=()) -> tuple:
    """The first value of key that passes ok, in precedence order: (value, path) or (None, None)."""
    for label, f, data in files:
        if data is not None and label not in skip and key in data and ok(data[key]):
            return data[key], f
    return None, None


def transcript_retention(project: str) -> tuple:
    """How many days Claude Code keeps transcripts for this project: (days, where that comes from)."""
    days, f = _setting(settings_files(project), "cleanupPeriodDays",
                       lambda v: isinstance(v, int) and not isinstance(v, bool))
    return (days, str(f)) if f else (30, "Claude Code's default")


def claude_settings(project: str) -> list:
    """The Claude Code settings that change what memgate does in this project, each as
    (name, current value, where it comes from, what it means for memgate)."""
    files = settings_files(project)
    rows = []

    days, where = transcript_retention(project)
    rows.append(("Conversation transcripts (cleanupPeriodDays)", f"kept {days} days", where,
                 f"Claude Code deletes a conversation's transcript after {days} days. After that, a record loses "
                 "the conversation it came from: mem.py history still shows the prompt text memgate saved, but "
                 "the transcript lines it names are gone, and so is the conversation an imported auto memory "
                 "names in originSessionId."))

    env = os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY")
    enabled, f = _setting(files, "autoMemoryEnabled", lambda v: isinstance(v, bool))
    if env is not None:
        value, where = f"CLAUDE_CODE_DISABLE_AUTO_MEMORY={env}", "this terminal's environment (sessions may differ)"
        on = env.strip().lower() in ("0", "false", "no", "off", "")
    else:
        on = enabled is not False
        value, where = ("on" if on else "off"), (str(f) if f else "Claude Code's default (on)")
    rows.append(("Built-in auto memory (autoMemoryEnabled)", value, where,
                 "On: Claude Code also loads and writes its own memory files, unchecked, beside memgate's records. "
                 "memgate's settings turn it off." if on else
                 "Off, because memgate works in its place: sessions get only records that passed memgate's check, "
                 "every write is logged with the conversation and prompt it came from, and held records change "
                 "only with your approval."))

    folder, f = _setting(files, "autoMemoryDirectory", lambda v: isinstance(v, str) and v.strip(), skip=("project",))
    rows.append(("Auto memory folder (autoMemoryDirectory)", folder or "default", str(f) if f else "not set",
                 "The dashboard and map read old auto memories only from the default folder "
                 "(~/.claude/projects/<project>/memory), so they don't see memories kept here." if folder else
                 "Old auto memories are in ~/.claude/projects/<project>/memory, where the dashboard and the map "
                 "look for them."))

    off = [(k, f) for k in ("disableAllHooks", "allowManagedHooksOnly")
           for v, f in [_setting(files, k, lambda v: v is True)] if f]
    rows.append(("Hooks allowed (disableAllHooks, allowManagedHooksOnly)",
                 "restricted: " + ", ".join(k for k, _ in off) if off else "yes",
                 ", ".join(str(f) for _, f in off) if off else "neither is set",
                 ("memgate's hooks don't run" if any(k == "disableAllHooks" for k, _ in off) else
                  "memgate's hooks run only from the managed settings file; anywhere else they don't") +
                 ". Without them sessions get no records, the guard doesn't block store edits, and approved "
                 "releases aren't applied." if off else "memgate's hooks can run."))

    why = {"session-start": ("loads the checked records into each new session", "no records are loaded"),
           "pre-tool-use": ("is the guard that blocks direct store edits, and shows the approval box for a release",
                            "nothing blocks direct store edits"),
           "post-tool-use": ("applies an approved release and binds each write to its tool call",
                             "approved releases aren't applied and writes aren't bound to their tool call"),
           "upkeep": ("lists the owner's messages from the part a compaction summarized, with their closest "
                      "rules, for the session to judge", "nothing checks what the owner said before a compaction"),
           "pre-compact": ("asks the compaction summary to mark the owner's messages that change a loaded rule",
                           "compaction summaries mark nothing for memgate"),
           "post-compact": ("turns the marked messages into follow-ups", "marked messages are not followed up"),
           "stop": ("shows a session the open follow-ups once, at the end of its turn, to settle",
                    "follow-ups from capture and compaction wait unseen")}
    def runs_on_compact(event, g):
        """upkeep acts only on SessionStart after a compaction: its group must match the source 'compact'."""
        m = g.get("matcher") or ""
        if not isinstance(m, str):
            return False
        try:
            return event == "SessionStart" and (m in ("", "*") or re.fullmatch(m, "compact") is not None)
        except re.error:
            return False

    for mode, (does, lost) in why.items():
        found = []
        for label, f, data in files:
            hooks = (data or {}).get("hooks")
            for event, groups in (hooks.items() if isinstance(hooks, dict) else ()):
                for g in groups if isinstance(groups, list) else ():
                    if mode == "upkeep" and not (isinstance(g, dict) and runs_on_compact(event, g)):
                        continue
                    for h in (g.get("hooks") if isinstance(g, dict) else None) or ():
                        cmd = h.get("command") if isinstance(h, dict) else None
                        if isinstance(cmd, str) and re.search(r"hook\.py[\"']?\s+" + mode + r"\b", cmd):
                            found.append(str(f))
        rows.append((f"memgate hook: {mode}", "set" if found else "missing", ", ".join(dict.fromkeys(found)) or "-",
                     f"It {does}." if found else f"Missing: {lost}. mem.py settings prints the entry."))

    def rules(kind):
        out = []
        for label, f, data in files:
            perms = (data or {}).get("permissions")
            for r in (perms.get(kind) if isinstance(perms, dict) else None) or ():
                if isinstance(r, str) and "mem.py" in r:
                    out.append((r, f))
        return out
    release = re.compile(r"mem\.py[\"']?\s+release\b")  # the path is quoted when it has a space
    allow = [x for x in rules("allow") if not release.search(x[0])]
    ask = [x for x in rules("ask") if release.search(x[0])]
    rows.append(("Permission: mem.py allowed", "set" if allow else "missing",
                 ", ".join(dict.fromkeys(str(f) for _, f in allow)) or "-",
                 "Sessions save and change records without a prompt each time." if allow else
                 "Each mem.py command asks you first."))
    rows.append(("Permission: mem.py release asks", "set" if ask else "missing",
                 ", ".join(dict.fromkeys(str(f) for _, f in ask)) or "-",
                 "Every release shows you the approval box with the full record." if ask else
                 "Missing: mem.py settings prints the entry."))
    onb = [x for x in rules("ask") if re.search(r"mem\.py[\"']?\s+onboarding-set\b", x[0])]
    rows.append(("Permission: mem.py onboarding-set asks", "set" if onb else "missing",
                 ", ".join(dict.fromkeys(str(f) for _, f in onb)) or "-",
                 "Claude Code asks you before each onboarding answer is recorded, even if memgate's hook fails."
                 if onb else "Missing: mem.py settings prints the entry. Without it, the hook alone asks you."))
    want = page_rules()
    pages = [(r, f) for label, f, data in files
             for r in (((data or {}).get("permissions") or {}).get("allow") or ()
                       if isinstance((data or {}).get("permissions"), dict) else ())
             if r in want]
    lacking = [r for r in want if r not in {r for r, _ in pages}]
    rows.append(("Permission: map and universe pages", "missing" if lacking else "set",
                 ", ".join(dict.fromkeys(str(f) for _, f in pages)) or "-",
                 f"Not in these settings for this install: {', '.join(lacking)}. mem.py settings prints them."
                 if lacking else "All exact page allow rules for this install are present."))

    perms, f = _setting(files, "permissions", lambda v: isinstance(v, dict) and isinstance(v.get("defaultMode"), str))
    mode = perms["defaultMode"] if perms else "default"
    rows.append(("Default permission mode (permissions.defaultMode)", mode, str(f) if f else "not set",
                 "memgate refuses releases in this mode, since it shows no approval box." if mode in
                 ("bypassPermissions", "dontAsk") else "Releases show you the approval box."))
    return rows


def onboarding_steps():
    """onboarding/steps.py: what an earlier onboarding left in a project, checked against today's."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    from onboarding import steps
    if ASKED is not None:
        steps.checkout = checkout_top  # the same answer, asked once
    return steps


def cmd_onboarding(d, a, today):
    return onboarding_steps().report(a.cwd, d)


def plan_onboarding(d, a, today) -> tuple:
    """(the answers to record, the text the owner approves). Checks them now; records nothing."""
    steps = onboarding_steps()
    top = steps.checkout(a.cwd)
    steps.load(d)  # a damaged answers file is refused here, before the owner is asked
    changes, lines = {}, []
    if a.history:
        value = steps.NAMES[a.history]
        changes["history"] = {"value": value, "date": today.isoformat()}
        lines.append(f"Cleanup history of this project: {steps.LABEL[value]}"
                     + (" (its old memories were cleaned up: the update steps apply, and the background cleanup "
                        "won't run here)" if value == "onboarded" else " (its old memories were never cleaned up: "
                        "the background cleanup can run here, no update steps)"))
        lines.append(f"Now: {steps.old_memories(project_root(str(top)), str(top))}.")
    if a.clients is not None:
        cs = [c.strip() for c in a.clients.split(",") if c.strip()]
        bad = [c for c in cs if c not in steps.CLIENTS]
        if bad or not cs:
            raise Refused(f"clients are a comma-separated list of {', '.join(steps.CLIENTS)}")
        changes["clients"] = {"folder": str(top), "list": cs}
        left = [c for c in steps.CLIENTS if c not in cs]
        lines.append(f"Clients you use in {top}: {', '.join(cs)}"
                     + (f" (no load check will be asked for {', '.join(left)})" if left else ""))
    checks = a.load_check or []  # several in one command, so onboarding needs one box
    if checks:
        if not a.outcome or not a.tasks:
            raise Refused("a load check needs --outcome pass|fail and --tasks FILE (the tasks it ran)")
        if not a.inputs:
            raise Refused("a load check needs --inputs: the inputs value mem.py onboarding showed for this "
                          "client before the check ran")
        if len(set(checks)) != len(checks) or not len(checks) == len(a.outcome) == len(a.tasks) == len(a.inputs):
            raise Refused("each --load-check needs its own --outcome, --tasks and --inputs, in the same order, "
                          "one check per client")
        changes["checks"] = []
    for client, outcome, tasks_f, shown in zip(checks, a.outcome or [], a.tasks or [], a.inputs or []):
        if not Path(tasks_f).is_file():
            raise Refused(f"no tasks file {tasks_f}")
        h, files, cant = steps.inputs_hash(top, client, d)
        if not h.startswith(shown.lower()) or len(shown) < 12:
            raise Refused(f"the {client} rule inputs here are now {h[:12]}, not {shown}: they changed "
                          "during or after the check, so its result can't stand for them; run it again")
        if cant:
            raise Refused("some rule files can't be read from here (" + ", ".join(cant) + "), so no result can "
                          "stand for them")
        tasks = Path(tasks_f).resolve()
        data = tasks.read_bytes()  # one read: what the box shows is what is hashed and rechecked
        changes["checks"].append({
            "folder": str(top), "client": client, "outcome": outcome, "inputs": h,
            "files": [str(f) for f in files], "cant_verify": cant, "tasks": str(tasks),
            "tasks_sha256": hashlib.sha256(data).hexdigest(), "date": today.isoformat()})
        lines.append(f"Load check for {client} in {top}: {outcome.upper()}, as the session reports it "
                     f"(memgate didn't watch the run). Rule files it stands for: {len(files)}. "
                     f"Tasks it says it ran ({tasks}), in full:\n{data.decode('utf-8', errors='replace')}")
    if a.agent_files:
        shown = a.agent_inputs or (a.inputs[0] if a.inputs and not checks else None)
        if checks and not a.agent_inputs:
            raise Refused("with load checks in the same command, give the agent-files inputs value as --agent-inputs")
        h, fs = steps.agent_hash(top)
        if not fs:
            raise Refused("no subagent definitions or skills in this project (.claude/agents, .claude/skills)")
        if not shown or len(shown) < 12 or not h.startswith(shown.lower()):
            raise Refused(f"--agent-files needs --inputs, the value mem.py onboarding showed before the check; "
                          f"this project's subagent definitions and skills are now {h[:12]}: if that differs, they "
                          "changed during or after the check, so check them again")
        changes["agents"] = {"folder": str(top), "inputs": h, "date": today.isoformat()}
        lines.append(f"Subagent definitions and skills in {top} checked against its memories and rules, as the "
                     "session reports it (memgate didn't watch the check): "
                     + ", ".join(f.relative_to(top).as_posix() for f in fs))
    if a.unsaved_from:
        start = steps.when(a.unsaved_from)
        if not start or start > dt.datetime.now(dt.timezone.utc):
            raise Refused("--unsaved-from is a past date or time, YYYY-MM-DD or YYYY-MM-DDTHH:MM (local time)")
        changes["unsaved_from"] = {"folder": str(top), "from": start.isoformat(timespec="seconds")}
        lines.append(f"Read the owner's messages in {top} from {a.unsaved_from} on ({start:%Y-%m-%d %H:%M} UTC) "
                     "for instructions nothing saved")
    if a.capture:
        on = a.capture == "on"
        if on and not a.unsaved_from and not steps.load(d).get("unsaved", {}).get(str(top), {}).get("from"):
            raise Refused("capture reads from the unsaved-instructions start: give --unsaved-from first, or with it")
        changes["capture"] = {"folder": str(top), "on": on}
        lines.append(
            f"Capture in {top}: ON. At each Claude Code session start in this checkout, memgate starts a "
            "background run, one at a time, that reads the owner's messages in this checkout's Claude Code "
            "transcripts not read yet, from the start recorded here on, each with the end of the agent turn it "
            "answered. Per batch (up to about 1.6 million characters) it makes three claude -p calls: two "
            "readings, then a merge, with no tools, MCP servers, hooks or saved session, on your Claude Code "
            "plan. They go to the provider your claude command is set up for: Anthropic, unless your settings "
            "point it at another provider or a gateway. Besides the messages, the readings get the expectations "
            "you voiced once in messages read earlier, and all three calls get this project's rule files, "
            "~/.claude/CLAUDE.md, the full statements of memgate's records here (active, held and retired), the "
            "full text of your subagent definitions and skills and this project's, and earlier drafted lines with your "
            "answers. When the saved memories changed since the last check, up to four more such calls look for two that "
            "conflict, with the memories and your messages quoted when capture saved them (from any worktree of this "
            "project); a conflict your words settle is settled without asking you, your own rules included (the old "
            "text is archived), and your next session start says what changed. "
            "Then each drafted line is checked against your messages: a line stated as lasting with a quote "
            "found in your message, or repeated with quotes found on two different days, is saved as a "
            "standing rule of this project with no further question, and a fact you stated about the project (its "
            "purpose, data sources, choices you settled) with a quote found is saved as a design record that "
            "holds until you change it; the rest are not saved. When a message of yours changes such a saved fact, and "
            "both readings and the merge agree on it, the fact is updated without asking you (the old text is "
            "archived), and your next session start says what changed. Any other message that changes a saved memory, "
            "or a rule file line, changes nothing itself: it is left for a session here to settle with you (a follow-up), "
            "shown once this checkout's settings run memgate's PreCompact, PostCompact and Stop hooks; where they "
            "run, a line a saved memory already says in part is left the same way instead of saved. "
            "It also keeps a copy of your messages here from that start on, each with the last 1,200 characters of "
            "what the agent said before it, in the store's capture folder, for sessions here to search; the copy "
            "stays after Claude Code deletes its transcripts, and turning capture off doesn't delete it. Drafts and "
            "the reasons stay in the store's "
            "capture folder, and the next session start sends you a Claude Code notice listing what was saved. "
            "Turning it off stops a run before its next call; a call already sent can't be recalled. "
            f"Off: mem.py onboarding-set --cwd {top} --capture off." if on else
            f"Capture in {top}: OFF. No more background runs here; a run going stops before its next call; "
            "drafts already written stay in the store.")
    skills_line = ("memgate's skills (memgate:memory-sort, memgate:memory-optimizer, memgate:wider-rules, memgate:try-memgate) are "
                   "switched on in this project only, by Claude Code's commands `claude plugin marketplace add "
                   f"{Path(__file__).resolve().parent} --scope local` and `claude plugin install {PLUGIN} --scope "
                   "local` run there; they load from memgate's folder, so a memgate update reaches them at the next "
                   "session start. ")
    skills_undo = (f"`claude plugin uninstall {PLUGIN} --scope local` run there (and `claude plugin marketplace "
                   "remove memgate` once no project uses it)")
    settings_on = False
    if a.settings:
        try:
            f, before, after = merged_settings(top)
            settings_on = True
        except AlreadyOn as e:  # memgate's settings are there; are its skills? (a failed or older onboarding)
            here, exe = Path(__file__).resolve().parent, shutil.which("claude")
            if not (skills_check(top, here, e.data) or (skills_listed(top, here, exe) if exe else "no claude")):
                raise
            seen = e.data  # the bytes both decisions used; the plan is bound to them
        changes["skills"] = {"folder": str(top), "plugin": PLUGIN, "source": str(Path(__file__).resolve().parent),
                             "scope": "local"}
        if not settings_on:  # if the file changes before the yes, nothing runs
            changes["skills"]["before"] = hashlib.sha256(seen).hexdigest() if seen is not None else None
            lines.append(f"Switch memgate's skills on in {top}; its settings are already there. "
                         + skills_line + f"Sessions open now don't change. Undo: {skills_undo}.")
    if settings_on:
        changes["settings"] = {"folder": str(top), "file": str(f), "after": after,
                               "before": hashlib.sha256(before).hexdigest() if before is not None else None}
        lines.append(
            f"Turn memgate on in {top}: " + (f"merge its settings into {f}, keeping everything else there (a "
                                             "backup is made beside it)" if before is not None else f"create {f}")
            + ". From the next session started there: at each start memgate loads this project's checked "
            "records; before each Write, Edit, Bash or PowerShell call its guard blocks direct edits to the "
            "store; after Bash and PowerShell calls it applies approved changes and links writes to their call; "
            "before a compaction it asks the summary to mark your messages that change a loaded rule, and after "
            "it files each mark that matches a message you typed as a follow-up; when a session ends its turn "
            "with follow-ups it hasn't shown, it continues once to settle them (a memory you saved changes only "
            "through your approval box; a rule file line, only after asking you); "
            "Claude Code's built-in auto memory is off there; sessions run mem.py, and write a fresh map or "
            "universe page, without a prompt, except mem.py release, propose, onboarding-set and optimizer, "
            "which open this kind of box; if the project qualifies, its memory is also cleaned up in the background: "
            "what the cleanup reads is sent to Claude, and the changes that pass its checks are applied without "
            "asking, your own rules included. " + skills_line + "Sessions open now don't change. "
            f"Undo: {skills_undo}, then " + ("restore the backup." if before is not None else "delete the file."))
    if a.global_on:
        f, before, after = merged_settings(top, user_settings_file())
        changes["user_settings"] = {"folder": "every project", "file": str(f), "after": after,
                                    "before": hashlib.sha256(before).hexdigest() if before is not None else None}
        lines.append(
            f"Add memgate's hooks and permissions (mem.py, and the map and universe pages) to your Claude Code "
            f"user settings, {f}"
            + (", keeping everything else there (a backup is made beside it)" if before is not None else "")
            + ". From the next session started anywhere, memgate's hooks run in every project. In a project "
            "not onboarded (its own settings don't run memgate's start hook) they load nothing and save nothing, and Claude Code's built-in auto memory "
            "there stays as it is; what they add is this box, so any session can onboard a project. Projects "
            "already onboarded don't change: Claude Code runs a hook found in two settings files once. "
            "Undo: " + ("restore the backup." if before is not None else "delete the file."))
    if not changes:
        raise Refused("nothing to record: give --history, --clients, --load-check, --agent-files, --unsaved-from, "
                      "--capture, --settings or --global")
    root = project_root(a.cwd or os.getcwd())
    return changes, (f"memgate: record these onboarding answers for {root}? Approve to record exactly this; "
                     "decline and nothing is recorded.\n" + "\n".join(f"- {l}" for l in lines))


def save_onboarding(d: Path, changes: dict) -> str:
    """Record approved answers. Call under the store lock. A load check is refused if its rule inputs or
    its tasks file changed since the owner saw it."""
    steps = onboarding_steps()
    state, done = steps.load(d), []
    cs = changes.get("checks") or ([changes["check"]] if changes.get("check") else [])  # "check": before 1.14.7
    for c in cs:  # every one checked before anything is written
        h, _, _ = steps.inputs_hash(Path(c["folder"]), c["client"], d)
        if h != c["inputs"]:
            raise Refused(f"the {c['client']} rule inputs changed since the box was shown")
        if hashlib.sha256(Path(c["tasks"]).read_bytes()).hexdigest() != c["tasks_sha256"]:
            raise Refused("the tasks file changed since the box was shown")
    ag = changes.get("agents")
    if ag and steps.agent_hash(Path(ag["folder"]))[0] != ag["inputs"]:
        raise Refused("the subagent definitions or skills changed since the box was shown")
    if changes.get("history"):
        state["history"] = dict(changes["history"],  # when it was recorded, to the second, as imports are logged
                                time=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))
        done.append(f"cleanup history: {onboarding_steps().LABEL[changes['history']['value']]}")
    if changes.get("clients"):
        state.setdefault("clients", {})[changes["clients"]["folder"]] = changes["clients"]["list"]
        done.append(f"clients used in {changes['clients']['folder']}: {', '.join(changes['clients']['list'])}")
    for c in cs:
        state.setdefault("checks", []).append(c)
        done.append(f"load check {c['client']} in {c['folder']}: {c['outcome']}")
    if ag:
        state.setdefault("agents", {})[ag["folder"]] = {"inputs": ag["inputs"], "date": ag["date"]}
        done.append(f"subagent definitions and skills in {ag['folder']}: checked")
    u = changes.get("unsaved_from")
    if u:
        state.setdefault("unsaved", {}).setdefault(u["folder"], {})["from"] = u["from"]
        done.append(f"unsaved instructions in {u['folder']} read from {u['from'][:16]} UTC")
    sts = list(filter(None, (changes.get("settings"), changes.get("user_settings"))))
    cap = changes.get("capture")
    if cap and cap["on"] and not state.get("unsaved", {}).get(cap["folder"], {}).get("from"):
        raise Refused("where to start reading isn't recorded")
    for st in sts:  # every file checked before any is written
        f = Path(st["file"])
        now = f.read_bytes() if f.exists() else None
        if (hashlib.sha256(now).hexdigest() if now is not None else None) != st["before"]:
            raise Refused(f"{f} changed since the box was shown")
    for st in sts:
        f = Path(st["file"])
        now = f.read_bytes() if f.exists() else None
        if now is not None:
            bak = f.with_name(f"{f.name}.bak-memgate-{dt.datetime.now():%Y%m%dT%H%M%S}")
            bak.write_bytes(now)
            if bak.read_bytes() != now:
                raise Refused(f"the backup {bak} doesn't match {f}; nothing written")
        f.parent.mkdir(exist_ok=True)
        atomic_write(f, st["after"])
        json.loads(f.read_text(encoding="utf-8"))
        done.append(f"memgate on in {st['folder']} ({f}" + (f"; backup {bak.name}" if now is not None else "")
                    + "), from the next session")
    if cap:
        state.setdefault("capture", {})[cap["folder"]] = {
            "on": cap["on"], "since": dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")}
        done.append(f"capture in {cap['folder']}: {'on' if cap['on'] else 'off'}")
    steps.save(d, state)
    return "recorded: " + ("; ".join(done) or "no answers or settings to write")


def cmd_onboarding_set(d, a, today, ask=input, tty=None):
    """Record what the owner says (cleanup history, the clients they use here) or a load check's result,
    only with the owner's yes: typed in their own terminal, or their approval box in a session (memgate's
    hook opens it and records after approval). Run any other way, it records nothing."""
    changes, box = plan_onboarding(d, a, today)
    tty = real_terminal() if tty is None else tty
    if not tty:
        if not box_opened(d, "onboarding"):
            raise Refused(NO_BOX.format(form=f"{command(Path(__file__).resolve().as_posix())} onboarding-set ...")
                          + "; outside a session, the owner runs it in their own terminal")
        return f"This command itself recorded nothing. {AFTER_BOX}"
    print(box)
    if ask("Record this? Type y to record, anything else to cancel: ").strip().lower() != "y":
        return "nothing recorded"
    with Lock(d):
        said = save_onboarding(d, changes)
    extra = skills_after(changes)
    return said + (f"; {extra}" if extra else "")


def skills_after(changes: dict) -> str:
    """The plugin step of an approved box, run after the store lock is released (the commands can take longer
    than the lock's 120 seconds) and after memgate's own settings write, since they add keys to the same file.
    Only a plan that names it: an approval shown by an earlier memgate never switches skills on."""
    s = changes.get("skills")
    if not isinstance(s, dict) or s.get("plugin") != PLUGIN or s.get("scope") != "local":
        return ""
    if s.get("source") != str(Path(__file__).resolve().parent):
        return f"memgate's skills not switched on: the box named {s.get('source')}, but this is another memgate"
    return skills_on(Path(s["folder"]), before=s.get("before"))


def open_onboarding(d: Path, ev: dict, a, command: str, today: dt.date) -> str:
    """For PreToolUse on 'onboarding-set': record the answers the owner is asked to approve, bound to this
    tool call, and return the box text. What is recorded is this, not the command's later output."""
    tool_use_id = str(ev.get("tool_use_id") or "")
    if not TOOL_USE_ID_RE.match(tool_use_id):
        raise Refused("this tool call has no usable id")
    if any(home().glob(f"*/pending/{tool_use_id}.json")):
        raise Refused("a request with this tool call's id is already open")
    changes, box = plan_onboarding(d, a, today)
    req = {"kind": "onboarding", "key": "onboarding answers", "changes": changes, "store": str(d),
           "cwd_arg": str(getattr(a, "cwd_arg", "") or ""), "session_id": ev.get("session_id") or "", "tool_name": ev.get("tool_name") or "", "command": command}
    (d / "pending").mkdir(exist_ok=True)
    atomic_write(d / "pending" / f"{tool_use_id}.json", json.dumps(req))
    return box


def apply_onboarding(d: Path, pf: Path, req: dict, ev: dict, later: list = None) -> str:
    """PostToolUse, under the store lock: record the approved onboarding answers, if nothing moved since the box."""
    command = str((ev.get("tool_input") or {}).get("command", "")).strip()
    problems = [what for what, same in (
        ("the command that ran", command == req.get("command")),
        ("the tool", ev.get("tool_name") == req.get("tool_name")),
        ("the session", (ev.get("session_id") or "") == req.get("session_id")),
        ("the store", str(d) == req.get("store")),
        ("the project", same_project(d, req, ev))) if not same]
    try:
        if problems:
            raise Refused("it doesn't match the request: " + ", ".join(problems) + " differ")
        said = "memgate: " + save_onboarding(d, req.get("changes") or {}) + ", with the owner's approval."
        if later is not None:
            later.append(lambda: (lambda x: f" memgate: {x}." if x else "")(skills_after(req.get("changes") or {})))
        return said
    except (Refused, KeyError, TypeError) as e:
        return f"memgate: nothing recorded: {e}."
    finally:
        pf.unlink(missing_ok=True)


# ---------- the background optimizer (optimize.py): show, then apply, decline or retry through the owner's box ----------
def optimizer_mod():
    onboarding_steps()  # puts memgate's folder on sys.path
    import optimize
    return optimize


OPT_FORM = "optimizer [--cwd PROJECT] --apply RUN | --decline RUN | --retry"


def cmd_show_optimizer(d, a, today):
    """Read-only: the drafted run, for the owner to see before they answer."""
    try:
        return optimizer_mod().show(d, a.cwd)
    except ValueError as e:
        raise Refused(str(e))


def optimizer_plan(d, a) -> tuple:
    op = "apply" if a.apply else "decline" if a.decline else "retry"
    try:
        return optimizer_mod().plan_text(d, a.cwd, a.apply or a.decline or "", op)
    except ValueError as e:
        raise Refused(str(e))


def cmd_optimizer(d, a, today):
    """Changes nothing itself: in a session, memgate's hook shows the owner's approval box with each change and
    makes them only after the owner approves."""
    optimizer_plan(d, a)
    if not box_opened(d, "optimizer"):
        raise Refused(NO_BOX.format(form=f"{command(Path(__file__).resolve().as_posix())} {OPT_FORM}"))
    return f"This command itself changed nothing. {AFTER_BOX}"


def open_optimizer(d: Path, ev: dict, a, command: str, today: dt.date) -> str:
    """For PreToolUse on 'optimizer': bind the plan the owner is shown to this tool call; return the box text."""
    tool_use_id = str(ev.get("tool_use_id") or "")
    if not TOOL_USE_ID_RE.match(tool_use_id):
        raise Refused("this tool call has no usable id")
    if any(home().glob(f"*/pending/{tool_use_id}.json")):
        raise Refused("a request with this tool call's id is already open")
    box, plan = optimizer_plan(d, a)
    req = {"kind": "optimizer", "key": f"optimizer {plan['op']}", "plan": plan, "cwd": a.cwd, "store": str(d),
           "cwd_arg": str(getattr(a, "cwd_arg", "") or ""), "session_id": ev.get("session_id") or "",
           "tool_name": ev.get("tool_name") or "", "command": command}
    (d / "pending").mkdir(exist_ok=True)
    atomic_write(d / "pending" / f"{tool_use_id}.json", json.dumps(req))
    return box


def apply_optimizer(d: Path, pf: Path, req: dict, ev: dict, today: dt.date) -> str:
    """PostToolUse, under the store lock: do what the owner approved, if the plan is still the one they saw."""
    command = str((ev.get("tool_input") or {}).get("command", "")).strip()
    problems = [what for what, same in (
        ("the command that ran", command == req.get("command")),
        ("the tool", ev.get("tool_name") == req.get("tool_name")),
        ("the session", (ev.get("session_id") or "") == req.get("session_id")),
        ("the store", str(d) == req.get("store")),
        ("the project", same_project(d, req, ev))) if not same]
    try:
        if problems:
            raise Refused("it doesn't match the request: " + ", ".join(problems) + " differ")
        opt, plan = optimizer_mod(), req["plan"]
        _, now = opt.plan_text(d, req["cwd"], plan.get("run", ""), plan["op"])
        if json.loads(json.dumps(now)) != plan:
            raise Refused("the drafted run changed since the owner's box; ask again")
        if plan["op"] == "retry":
            return "memgate: " + opt.retry(d, req["cwd"]) + ", with the owner's approval."
        if plan["op"] == "decline":
            return "memgate: " + opt.decline(d, req["cwd"], plan["run"]) + ", with the owner's approval."
        return "memgate: " + opt.apply(d, req["cwd"], plan, today, import_items, update_items) + "\n(with the owner's approval)"
    except (Refused, ValueError, KeyError, TypeError, OSError) as e:
        return f"memgate: nothing more done: {e}."
    finally:
        pf.unlink(missing_ok=True)


def cmd_status(d, a, today):
    project = str(project_root(a.cwd or os.getcwd()))
    out = [f"Claude Code settings that change what memgate does in {project}", SETTINGS_SCOPE, ""]
    for name, value, where, why in claude_settings(project):
        out += [f"{name}: {value}", f"  from: {where}", f"  {why}", ""]
    d = store_path(project)
    if has_store(d):  # every run of capture, upkeep and the compaction and Stop hooks (runs.py)
        import runs
        import settle
        out += runs.status_lines(d) + runs.usage_lines(d) + settle.status_lines(d) + [""]
    return "\n".join(out + size_lines(Path(project))).rstrip()


def size_lines(top: Path) -> list:
    """This project's instruction files and skills against the size limits their makers publish (sizes.py)."""
    steps = onboarding_steps()  # also puts memgate's folder on sys.path
    import sizes
    claude, cant = steps.rule_inputs(top, "claude")
    codex, cant2 = steps.rule_inputs(top, "codex")
    if any(f.name == "AGENTS.override.md" for f in codex):  # Codex reads it in place of AGENTS.md
        codex = [f for f in codex if f.name == "AGENTS.override.md"]
    cant = cant + [c for c in cant2 if c not in cant]
    found = []
    for d in (top / ".claude" / "skills", top / ".agents" / "skills"):
        if steps.is_remote(str(d)):
            cant.append(str(d))
            continue
        try:
            subs = sorted(d.iterdir()) if d.is_dir() else []
        except OSError as e:
            cant.append(f"{d} ({e.strerror or e})")
            continue
        for sub in subs:  # each folder checked before it is entered
            f = sub / "SKILL.md"
            if steps.is_remote(str(f)):
                cant.append(str(f))
            elif f.is_file():
                found.append(f)
    files = claude + [f for f in codex if f not in claude]
    found_all = sizes.rules(claude, codex) + [p for f in found for p in sizes.skill(f)]
    problems = [p for p in found_all if "can't read" not in p]
    cant += [p for p in found_all if "can't read" in p]
    return ([f"Sizes: {len(files)} instruction file(s) and {len(found)} skill(s) checked against their makers' limits "
             f"(sizes.py)"] + [f"  over: {p}" for p in problems]
            + [f"  not checked (remote or unreadable): {c}" for c in cant] + ([] if problems else ["  none over"]))


def entry_calls(pdir: Path, wid: str, entry: dict) -> list:
    """The tool calls bound to a logged write. A release's approved call is also in its entry; if its
    binding was never made (memgate stopped first), the entry's copy stands in, without transcript lines."""
    calls = []
    for cf in sorted(pdir.glob(f"{wid}.call.*.json")):
        try:
            call = json.loads(cf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(call, dict):
            calls.append(call)
    own = entry.get("call")
    if isinstance(own, dict) and TOOL_USE_ID_RE.match(str(own.get("tool_use_id") or "")) \
            and not any(c.get("tool_use_id") == own["tool_use_id"] for c in calls):
        missing = "not bound: memgate stopped before reading the transcript; the call is from the write's log entry"
        calls.append({"write_id": wid, "tool_use_id": own["tool_use_id"], "prompt_id": str(own.get("prompt_id") or ""),
                      "session_id": str(own.get("session_id") or ""), "transcript": str(own.get("transcript_path") or ""),
                      "tool_name": str(own.get("tool_name") or ""), "command": str(own.get("command") or ""),
                      "how": RELEASE_BINDING, "tool_line": missing, "prompt_line": missing})
    return calls


def history(d: Path, key: str) -> list:
    """The logged writes that touched key, oldest first: (entry, [call bindings], {prompt_id: prompt})."""
    pdir, out = d / "provenance", []
    for f in sorted(pdir.glob("*.json")) if pdir.is_dir() else []:
        if not WRITE_ID_RE.match(f.stem):
            continue
        try:
            entry = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(entry, dict) or not any(isinstance(c, dict) and c.get("key") == key for c in entry.get("changes") or []):
            continue
        calls, prompts = entry_calls(pdir, f.stem, entry), {}
        for call in calls:
            pid = str(call.get("prompt_id") or "")
            if PROMPT_ID_RE.match(pid) and (pdir / "prompts" / f"{pid}.json").exists():
                try:
                    prompts[pid] = json.loads((pdir / "prompts" / f"{pid}.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
        out.append((entry, calls, prompts))
    def when(x):
        try:
            return float(x[0].get("epoch"))
        except (TypeError, ValueError):
            return 0.0
    return sorted(out, key=when)


AUDIT_STATES = (("traced", "traced: bound to its approved release"),
                ("traced-unverified", "traced, unverified: bound by the write line in a tool call's output"),
                ("logged-unbound", "logged, tool call not linked"),
                ("changed-outside", "changed outside memgate since its last logged write"),
                ("before-logging", "written before memgate logged writes (1.3)"))


def audit(d: Path) -> dict:
    """Read-only: for every file in active/ and quarantine/, how far its trail goes. Returns {"rows": [(file,
    state, note, transcript)], "unreadable": n, "writes": {file: (entry, calls)}}, where transcript is "",
    "gone, prompt kept" or "gone, prompt lost", and writes holds the logged write each file still matches."""
    pdir, latest, first, unreadable = d / "provenance", {}, None, 0
    for f in sorted(pdir.glob("*.json")) if pdir.is_dir() else []:
        if not WRITE_ID_RE.match(f.stem):
            continue
        try:
            entry = json.loads(f.read_text(encoding="utf-8"))
            epoch = float(entry.get("epoch"))
        except (OSError, ValueError, TypeError, AttributeError):
            unreadable += 1
            continue
        first = epoch if first is None else min(first, epoch)
        for c in entry.get("changes") or []:
            if isinstance(c, dict) and isinstance(c.get("file"), str):
                latest.setdefault(c["file"], []).append((epoch, c, entry, f.stem))
    rows, writes = [], {}
    for sub in ("active", "quarantine"):
        for f in sorted((d / sub).glob("*.md")):
            rel, current = f"{sub}/{f.name}", sha256_file(f)
            # the latest logged write of this file; one only started counts if the file is what it was to write
            seen = [x for x in sorted(latest.get(rel, []), key=lambda x: x[0], reverse=True)
                    if not x[2].get("started") or x[1].get("sha256") == current][:1]
            if not seen:
                try:
                    before = first is None or f.stat().st_mtime < first
                except OSError:
                    before = False
                rows.append((rel, "before-logging" if before else "changed-outside",
                             "no logged write" if before else "no logged write, and the file is newer than the log", ""))
                continue
            epoch, c, entry, wid = seen[0]
            when = f"{entry.get('op')} {entry.get('time')}"
            if c.get("sha256") != current:
                rows.append((rel, "changed-outside", f"differs from its last logged write ({when})", ""))
                continue
            calls = entry_calls(pdir, wid, entry)
            writes[rel] = (entry, calls)
            if not calls:
                rows.append((rel, "logged-unbound", when, ""))
                continue
            release = any(call.get("how") == RELEASE_BINDING for call in calls)
            transcript = ""
            for call in calls:
                t = str(call.get("transcript") or "")
                if t and not Path(t).is_file():
                    pid = str(call.get("prompt_id") or "")
                    kept = PROMPT_ID_RE.match(pid) and (pdir / "prompts" / f"{pid}.json").is_file()
                    transcript = "gone, prompt kept" if kept else "gone, prompt lost"
            rows.append((rel, "traced" if release else "traced-unverified", when, transcript))
    return {"rows": rows, "unreadable": unreadable, "writes": writes}


def audit_text(d: Path) -> str:
    r = audit(d)
    rows = r["rows"]
    out = [f"{d.name}: {len(rows)} record files (active and held)"]
    for state, label in AUDIT_STATES:
        out.append(f"  {sum(1 for x in rows if x[1] == state):4d}  {label}")
    for t in ("gone, prompt kept", "gone, prompt lost"):
        n = sum(1 for x in rows if x[3] == t)
        if n:
            out.append(f"  {n:4d}  of those traced: transcript {t}")
    if r["unreadable"]:
        out.append(f"  {r['unreadable']:4d}  log entries that could not be read")
    rest = [x for x in rows if x[1] not in ("traced", "before-logging") or x[3]]  # older records: counted, not listed
    if rest:
        out.append("  Not fully traced (records older than the log are counted above, not listed):")
        out += [f"    {rel}: {state}; {note}" + (f"; transcript {t}" if t else "") for rel, state, note, t in rest]
    return "\n".join(out)


def cmd_audit(d, a, today):
    if not a.all:
        return audit_text(d)
    stores = [x for x in sorted(home().iterdir()) if any((x / s).is_dir() for s in SUBDIRS)] if home().is_dir() else []
    return "\n\n".join(audit_text(x) for x in stores) or "no memgate stores"

def cmd_history(d, a, today):
    rows = history(d, a.key)
    days, where = transcript_retention(str(project_root(a.cwd or os.getcwd())))
    out = [f"Claude Code keeps transcripts {days} days here (cleanupPeriodDays, from {where}; mem.py status "
           "says what else can override it). memgate keeps each prompt's text after that.", ""]
    if not rows:
        return "\n".join(out + [f"no logged writes of '{a.key}'. Writes are logged from memgate 1.3 on; an imported "
                                "record's first conversation is the originSessionId in its origin file."])
    for entry, calls, prompts in rows:
        c = next(c for c in entry["changes"] if c.get("key") == a.key)
        out.append(f"{entry.get('time')}  {entry.get('op')}  {c.get('file')}" + (f" (rev {c['rev']})" if c.get("rev") else ""))
        if entry.get("declared_by"):
            out.append(f"  why, as the session declared it (not verified): {entry['declared_by']}")
        out.append(f"  session (as mem.py saw it): {entry.get('session_id') or 'unknown (CLAUDE_CODE_SESSION_ID was not set)'}")
        if not calls:
            out.append("  tool call: not bound (run outside a session, or the hook didn't see its output)")
        if len(calls) > 1:
            out.append(f"  {len(calls)} tool calls claim this write; only one ran it")
        for call in calls:
            out.append(f"  {call.get('tool_name') or 'tool'} call {call.get('tool_use_id')} in session {call.get('session_id')}")
            out.append(f"    bound by {call.get('how') or OUTPUT_BINDING}")
            if call.get("command"):
                out.append(f"    command: {call.get('command')}")
            tl, pl = call.get("tool_line"), call.get("prompt_line")
            t = str(call.get("transcript") or "")
            out.append(f"  transcript: {t or 'not given'}" + ("" if not t else " (on disk)" if Path(t).is_file() else " (gone)"))
            row = lambda x: f"line {x['line']}" + (f" (row {x['uuid']})" if x.get("uuid") else "")
            out.append(f"    tool call at {row(tl)}" if isinstance(tl, dict) else f"    tool call: {tl}")
            out.append(f"    answering the prompt at {row(pl)}" if isinstance(pl, dict) else f"    prompt: {pl}")
            p = prompts.get(str(call.get("prompt_id") or ""))
            if p:
                text = str(p.get("text", "")) if a.full else " ".join(str(p.get("text", "")).split())
                cut = not a.full and len(text) > 300
                out.append(f"    prompt text ({p.get('time', '')}): {text if a.full else text[:300]}"
                           + ("… (--full shows all of it)" if cut else ""))
    return "\n".join(out)


def cmd_capture_answer(d, a, today):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import capture
    try:
        with Lock(d):
            return capture.answer(d, a.cwd or os.getcwd(), a.name, a.line, a.answer, a.applied)
    except (ValueError, OSError) as e:
        raise Refused(str(e))


def cmd_settle(d, a, today):
    """Close one follow-up (followup.py) with what the session did about it."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import followup
    if not re.fullmatch(r"[0-9a-f]{12}", a.id or "") or not (followup.folder(d) / f"{a.id}.json").is_file():
        raise Refused(f"no follow-up {a.id} here")
    with Lock(d):
        it = json.loads((followup.folder(d) / f"{a.id}.json").read_text(encoding="utf-8"))
        here = str(onboarding_steps().checkout(a.cwd or os.getcwd()))
        if it.get("checkout") != here:
            raise Refused(f"follow-up {a.id} belongs to {it.get('checkout')}, not {here}: settle it from there")
        try:
            it = followup.settle(sys.modules[__name__], d, a.id, a.outcome,
                                 os.environ.get("CLAUDE_SESSION_ID", ""), a.note or "")
        except ValueError as e:
            raise Refused(str(e))
    return f"follow-up {a.id} ({it['op']}) settled: {a.outcome}"


def cmd_count_run(d, a, today):
    """One run of the memory-optimizer skill, counted in runs.tsv (runs.py) as the hooks count theirs: --start
    when it begins (prints the run's id), then --id ID --outcome O when it ends. A start with no end shows in
    status as a run that didn't finish; the same --id twice counts once. Outcomes are a fixed set, so no
    memory's text reaches status; the reasons stay in the optimizer's ledger."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import runs
    here = str(onboarding_steps().checkout(a.cwd or os.getcwd()))
    if a.start:
        if a.id or a.outcome:
            raise Refused("--start takes neither --id nor --outcome")
        rid = runs.start(d, a.component)
        if not rid:
            raise Refused("the run couldn't be recorded")
        return f"run started: {a.component}, id {rid}. At its end: count-run --cwd PROJECT --component " \
               f"{a.component} --id {rid} --outcome applied|unchanged|declined|stopped|failed"
    if not re.fullmatch(r"[0-9a-f]{12}", a.id or "") or not a.outcome:
        raise Refused("give --start, or --id (the id --start printed) and --outcome")
    if not runs.record(d, a.component, a.outcome, checkout=here, rid=a.id):
        raise Refused("the run couldn't be recorded")
    return f"run counted: {a.component} {a.id}: {a.outcome}"


def parser() -> argparse.ArgumentParser:
    """mem.py's command line; the hook reads a 'propose' command with it."""
    p = argparse.ArgumentParser(prog="mem.py")
    p.add_argument("--cwd", default=os.getcwd())
    p.add_argument("--today", help=argparse.SUPPRESS)
    sp = p.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("add")
    for f in ("key", "kind", "statement", "source", "valid"):
        s.add_argument(f"--{f}", required=True)
    for f in ("verified", "check", "scope", "conditions", "paths"):
        s.add_argument(f"--{f}")
    s.add_argument("--by", choices=BY, help="why the session made this change, when it says so; not verified")

    def update_args(s):
        s.add_argument("--key", required=True)
        s.add_argument("--rev", required=True)
        for f in ("kind", "statement", "source", "verified", "valid", "check", "scope", "conditions", "paths"):
            s.add_argument(f"--{f}")
        s.add_argument("--by", choices=BY)

    def retire_args(s):
        s.add_argument("--key", required=True)
        s.add_argument("--reason", required=True)
        s.add_argument("--by", choices=BY)
    update_args(sp.add_parser("update"))
    retire_args(sp.add_parser("retire"))
    s = sp.add_parser("propose", help="ask the owner's approval box to update or retire one of their records; "
                                      "changes nothing itself")
    here = "the project (after the subcommand, so the settings' ask rule matches)"
    s.add_argument("--cwd", default=argparse.SUPPRESS, help=here)
    ops = s.add_subparsers(dest="op", required=True)
    def many_args(s):
        s.add_argument("--list", required=True, help="a UTF-8 file, one line per record: key, a tab, the reason")
        s.add_argument("--by", choices=BY)
    for op, add in (("update", update_args), ("retire", retire_args), ("retire-many", many_args)):
        o = ops.add_parser(op)
        add(o)
        o.add_argument("--cwd", default=argparse.SUPPRESS, help=here)
    s = sp.add_parser("check")
    s.add_argument("--inject", action="store_true")
    s = sp.add_parser("import")
    s.add_argument("--from", dest="source_file", required=True)
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--memories", help="the auto-memory folder converted; every memory in it must be accounted for")
    s = sp.add_parser("release")
    s.add_argument("--cwd", default=argparse.SUPPRESS, help=here)
    s.add_argument("--key", required=True)
    s.add_argument("--answer", choices=tuple(ANSWERS))
    sp.add_parser("list")
    s = sp.add_parser("history", help="every logged write of a record: when, which session, tool call, prompt and transcript lines")
    s.add_argument("--key", required=True)
    s.add_argument("--full", action="store_true", help="show each prompt's whole text")
    s = sp.add_parser("audit", help="how far each record's trail goes: traced, unverified, unlinked, changed outside memgate, or older than the log; changes nothing")
    s.add_argument("--all", action="store_true", help="every memgate store, not only this project's")
    sp.add_parser("settings", help="print the settings a project needs for memgate; changes nothing")
    sp.add_parser("status", help="the Claude Code settings that change what memgate does here, and why; changes nothing")
    s = sp.add_parser("capture-answer", help="record the owner's answer to one line capture drafted; the file "
                                             "closes when every line is no, or yes and applied")
    s.add_argument("--cwd", default=argparse.SUPPRESS, help=here)
    s.add_argument("name", help="the drafts file's name, without .md or .json")
    s.add_argument("line", type=int, help="the line's number in the file")
    s.add_argument("answer", choices=("yes", "no", "later"))
    s.add_argument("--applied", action="store_true", help="with yes: the line has been applied")
    s = sp.add_parser("settle", help="close a follow-up memgate raised at the end of a turn, with what was done")
    s.add_argument("--cwd", default=argparse.SUPPRESS, help=here)
    s.add_argument("--id", required=True)
    s.add_argument("--outcome", required=True, choices=("changed", "proposed", "asked", "unchanged"))
    s.add_argument("--note", help="one line: why, or what changed")
    s = sp.add_parser("count-run", help="count one run of the memory-optimizer skill: --start when it begins, "
                                        "--id and --outcome when it ends; mem.py status shows the count")
    s.add_argument("--cwd", default=argparse.SUPPRESS, help=here)
    s.add_argument("--component", required=True, choices=("optimizer",))
    s.add_argument("--start", action="store_true", help="the run begins: prints its id")
    s.add_argument("--id", help="the id --start printed")
    s.add_argument("--outcome", choices=("applied", "unchanged", "declined", "stopped", "failed"))
    s = sp.add_parser("show-optimizer", help="show the background memory cleanup's drafted run: counts, diffs, "
                                             "records, what the review blocks; changes nothing")
    s.add_argument("--cwd", default=argparse.SUPPRESS, help=here)
    s = sp.add_parser("optimizer", help="the owner's answer to the background memory cleanup's drafted run, through "
                                        "their approval box: --apply RUN writes it, --decline RUN keeps only the "
                                        "proof; --retry starts runs again after failures or a decline")
    s.add_argument("--cwd", default=argparse.SUPPRESS, help=here)
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--apply", metavar="RUN")
    g.add_argument("--decline", metavar="RUN")
    g.add_argument("--retry", action="store_true")
    sp.add_parser("onboarding", help="what an earlier onboarding left here that today's onboarding does differently; "
                                     "changes nothing and creates no store")
    s = sp.add_parser("onboarding-set", help="record the owner's answer (cleanup history, clients used here) or a "
                                             "load check's result, for the onboarding steps")
    s.add_argument("--cwd", default=argparse.SUPPRESS, help=here)
    s.add_argument("--history", choices=("cleaned-up", "not-cleaned-up", "onboarded", "first"),
                   help="were this project's old memories cleaned up (onboarded and first: the old names)")
    s.add_argument("--clients", help="comma-separated: claude, codex")
    s.add_argument("--load-check", choices=("claude", "codex"), action="append",
                   help="once per client checked, each with its own --outcome, --tasks and --inputs, in order")
    s.add_argument("--outcome", choices=("pass", "fail"), action="append")
    s.add_argument("--tasks", action="append", help="the file with the tasks the load check ran")
    s.add_argument("--inputs", action="append", help="the inputs value mem.py onboarding showed for this client "
                                                     "(or for the agent-files step) before the check")
    s.add_argument("--agent-inputs", help="the agent-files step's inputs value, when load checks are in the same "
                                          "command")
    s.add_argument("--agent-files", choices=("checked",), help="the project's subagent definitions and skills were "
                                                              "checked against its memories and rules")
    s.add_argument("--unsaved-from", help="where capture starts reading the owner's messages "
                                          "(YYYY-MM-DD or YYYY-MM-DDTHH:MM, local time): the owner's answer")
    s.add_argument("--capture", choices=("on", "off"), help="read the owner's messages at each session start, in "
                                                             "the background, and save the instructions they "
                                                             "stated as lasting or repeated as rules")
    s.add_argument("--global", dest="global_on", choices=("on",),
                   help="add memgate's hooks to the user settings, so any session can onboard a project")
    s.add_argument("--settings", choices=("on",), help="turn memgate on in this checkout: merge its settings into "
                                                        ".claude/settings.local.json")
    return p


def main(argv=None):
    for s_ in (sys.stdout, sys.stderr):  # Windows pipes default to cp1252; records may hold any text
        if hasattr(s_, "reconfigure"):
            s_.reconfigure(encoding="utf-8")
    a = parser().parse_args(argv)
    if a.cmd == "settings":
        print(settings_text())
        return 0
    if a.cmd == "status":
        print(cmd_status(None, a, None))
        return 0
    today = dt.date.fromisoformat(a.today) if a.today else dt.date.today()
    if a.cmd in ("propose", "release", "onboarding-set", "optimizer") and a.cwd != os.getcwd() and far_away(a.cwd):
        print("memgate: a project on another machine (a network path or a mapped network drive) isn't checked "
              "from here, so nothing was contacted; ask from a session there.", file=sys.stderr)
        return 1
    # Only a command that writes a new record makes the store; the rest find it or say there is none.
    if (a.cmd == "add" or a.cmd == "import" and not a.dry_run) and not switched_on(a.cwd):
        # not onboarded: sessions there load no records, so a save would go nowhere
        top = str(checkout_top(a.cwd)).replace("\\", "/")
        print(f"refused: memgate isn't switched on in {top} (its own Claude Code settings don't run memgate's "
              f"start hook), so nothing was saved: sessions there load no memgate records. To switch it on, "
              f"with the owner's approval: {command(Path(__file__).resolve())} onboarding-set --cwd "
              f"{shlex.quote(top)} --settings on", file=sys.stderr)  # hook.py reads it back with shlex
        return 1
    if a.cmd == "add" or (a.cmd == "import" and not a.dry_run):
        d = store_dir(a.cwd)
    else:
        d = store_path(a.cwd)
        if a.cmd in ("update", "retire", "release") and has_store(d) and not getattr(a, "answer", None):
            # release --answer only requests; the rest write
            d = store_dir(a.cwd)  # restores a missing folder or projects.tsv line
        elif a.cmd in ("check", "import") and has_store(d):
            try:  # they can hold a record or finish an approved release; not registered
                make_folders(d)
            except FileNotFoundError:  # the store was removed just now: there is none, as checked below
                pass
        none = f"no memgate store for {project_root(a.cwd)}"
        if a.cmd == "onboarding-set" and not has_store(d) and (
                getattr(a, "settings", None) or getattr(a, "global_on", None) and switched_on(a.cwd)):
            d = store_dir(a.cwd)  # memgate's first session start there would make it too
        if not has_store(d) and a.cmd in ("update", "retire", "release", "propose", "onboarding-set", "capture-answer", "settle",
                                           "count-run", "show-optimizer", "optimizer"):
            print(f"refused: {none}", file=sys.stderr)
            return 1
        if not has_store(d) and (a.cmd in ("check", "list", "history") or a.cmd == "audit" and not a.all):
            print(none)
            return 0
    fn = {"add": cmd_add, "update": cmd_update, "retire": cmd_retire, "check": cmd_check, "list": cmd_list,
          "import": cmd_import, "release": cmd_release, "history": cmd_history,
          "audit": cmd_audit, "propose": cmd_propose, "onboarding": cmd_onboarding,
          "onboarding-set": cmd_onboarding_set, "capture-answer": cmd_capture_answer, "settle": cmd_settle,
          "count-run": cmd_count_run, "show-optimizer": cmd_show_optimizer, "optimizer": cmd_optimizer}[a.cmd]
    if a.cmd == "release" and a.answer:
        fn = cmd_release_request
    try:
        print(fn(d, a, today))
        return 0
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
