"""What an onboarding produced in a project, checked against how onboarding works now.

An update reaches memgate's code, each project's settings and the installed skills, but not what an
earlier onboarding left in a project (where its rules live, the old auto-memory folder, held records,
whether a load check ran). Each change to that ships here as a step: an id, the version that added it,
the scenario it fixes, a check that reads the project's current state (locally, no model call) and
where the work is done. `mem.py --cwd PROJECT onboarding` prints the checks; it changes nothing.

A check compares the project with how onboarding works NOW, not with what its own version did. A
release that changes what an existing step checks for updates or retires that step in the same
release (see REVIEWED and its test), so an old step never pushes a project back to an older layout.

The only write here is save(), for decisions the owner states (`mem.py onboarding-set`) and load-check
results; mem.py calls it under the store lock.
"""
import hashlib, json, os, re, shlex, subprocess
from pathlib import Path

STATE = "onboarding.json"  # per store
CLIENTS = ("claude", "codex")
HISTORY = ("onboarded", "first")  # the stored answers, kept as they were so older versions still read them
# what the owner sees and types: "onboarded" was read as "memgate is on here" when it means the old memories were
# cleaned up, and an owner's yes to it switched one project's background cleanup off (2026-12-09)
LABEL = {"onboarded": "cleaned up", "first": "not cleaned up", "unknown": "unknown"}
NAMES = {"cleaned-up": "onboarded", "not-cleaned-up": "first", "onboarded": "onboarded", "first": "first"}
NEEDED, DONE, LEFT, NA, CANT = "needed", "done", "left by the owner", "not applicable", "can't read"

# The files onboarding's behaviour comes from, as reviewed for the steps below (LF line endings).
# test_mem.py fails when one changes and this doesn't: then add, update or retire a step, or, when the
# change needs none, update the hash and say "Onboarding steps: none needed" in that version's CHANGELOG.
# Either way set "version" to the release and name reviewed_token() in its entry ("Cleanup files reviewed: ...").
REVIEWED = {"version": "1.16.3", "files": {
    "skills/memory-optimizer/SKILL.md": "2a8ce05eef7980af4eff6dd1437c237dfb9f3b4ef5f73cd2c654482fd5185f2b",
    "skills/memory-optimizer/check_ledger.py": "56be5e75d6825029ef10239b5729ba3bbf5238509411a387966e471d3e15f82d",
    "skills/memory-sort/SKILL.md": "aa06e34bc70ae777a3a7ca12d80595bc40fb8d9c85f4f52a48d69f7a924170a7",
    "skills/memory-sort/owner_messages.py": "8ffec90f982f8d37dae20399f03ae2cd79cabe29cccd1ef15c71547182361635",
}}


def reviewed_token() -> str:
    """Names this set of reviewed hashes; the CHANGELOG entry for REVIEWED's version must name it."""
    return hashlib.sha256(json.dumps(REVIEWED, sort_keys=True).encode()).hexdigest()[:12]


def file_sha(f: Path) -> str:
    return hashlib.sha256(f.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


# ---------- reading the project ----------
def git(folder: Path, *args):
    try:
        r = subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True, timeout=10)
        return r.returncode, r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None, ""


def checkout(cwd) -> Path:
    """The checkout's top folder (each worktree has its own); outside Git, cwd."""
    import mem
    return mem.checkout_top(str(cwd))  # asked once per hook call


def git_state(top: Path, name: str) -> str:
    """tracked, ignored (and by which file), or untracked; 'not in git' outside a repository."""
    code, _ = git(top, "rev-parse", "--git-dir")
    if code != 0:
        return "not in git"
    code, _ = git(top, "ls-files", "--error-unmatch", "--", name)
    if code == 0:
        return "tracked"
    code, out = git(top, "check-ignore", "-v", "--", name)
    if code == 0 and out:
        src = out.split(":", 1)[0].replace("\\", "/")
        return "excluded (.git/info/exclude)" if src.endswith("info/exclude") else f"ignored ({src})"
    return "untracked"


IMPORT_RE = re.compile(r"(?<![\w`@])@([a-zA-Z][a-zA-Z0-9+.-]*://\S+|(?:~|\.{1,2}|[A-Za-z]:)?[/\\]?(?:\\ |[\w.\-/\\~])+)")


def imports(f: Path, text: str) -> list:
    """`@path` imports in a Claude instruction file, outside code fences and inline code. As in Claude Code, a space
    is written `\\ ` and a path with any other backslash isn't imported."""
    out, fence = [], ""
    for line in text.splitlines():
        mark = re.match(r"\s*(`{3,}(?=[^`]*$)|~{3,})(.*)", line)
        if fence:  # closed by the same character, at least as many, with nothing after
            if mark and mark[1].startswith(fence) and not mark[2].strip():
                fence = ""
        elif mark:
            fence = mark[1]
        else:
            line = re.sub(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)", "", line)  # a code span ends at as many backticks
            out += [p for m in IMPORT_RE.finditer(line) if "\\" not in (p := m.group(1).replace("\\ ", " "))]
    return out


def is_remote(p: str) -> bool:
    import mem
    if re.match(r"^[a-z][a-z0-9+.-]*://", p, re.I):
        return True
    try:
        return mem.remote(p)
    except (OSError, ValueError):
        return True  # can't tell without touching it: treated as not verifiable


def outside_ok(top: Path) -> bool:
    """Whether the user let Claude Code load this folder's CLAUDE.md imports from outside it. Claude Code asks the
    first time (code.claude.com/docs/en/memory) and leaves them out until then. Its answer is read from its own
    state file, whose layout isn't documented: anything unexpected there means no."""
    try:
        f = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json"
        projects = json.loads(f.read_text(encoding="utf-8"))["projects"]
        want = os.path.normcase(str(top))
        return any(os.path.normcase(os.path.normpath(p)) == want and v["hasClaudeMdExternalIncludesApproved"] is True
                   for p, v in projects.items())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


CLAUDE_FILES = ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md")
AGENTS_FILES = ("AGENTS.md", ".claude/AGENTS.md")  # what Claude Code reads itself when none of CLAUDE_FILES is there
HOPS = 4  # imports of imports Claude Code follows (code.claude.com/docs/en/memory#import-additional-files)


def path_key(f) -> str:
    return os.path.normcase(os.path.normpath(str(f)))


def present(f: Path, drafts=None) -> bool:
    """Whether f is there: drafted, a file, or a link to another machine, which is never followed."""
    return path_key(f) in (drafts or {}) or (is_remote(str(f)) and not is_remote(str(f.anchor))) or f.is_file()


def hides_agents_md(folder: Path, drafts=None, above=True):
    """The file that keeps Claude Code from reading AGENTS.md on its own: any of CLAUDE_FILES in this folder or (above)
    one over it, the user's ~/.claude/CLAUDE.md aside; None when there is none. Claude Code's default, from
    v2.1.277 (code.claude.com/docs/en/memory#agentsmd); an older version or its Project instructions setting can
    differ, which the load check shows."""
    own = path_key(Path.home() / ".claude" / "CLAUDE.md")
    for at in (folder, *(folder.parents if above else ())):
        for n in CLAUDE_FILES:
            if path_key(at / n) != own and present(at / n, drafts):
                return at / n
    return None


def rule_inputs(top: Path, client: str) -> tuple:
    """(files read, files that can't be verified) for one client in one checkout. Claude: CLAUDE_FILES, or
    AGENTS_FILES when nothing hides them, and the files they import, followed as far as Claude Code does; Codex:
    AGENTS.md and AGENTS.override.md.
    Instruction files in subfolders and the user's global files are not included. Nor is a file outside the
    checkout, whatever link or import leads there, unless the user let Claude Code load those (outside_ok): what
    is read here can be sent to the model, and a cloned repository's CLAUDE.md can name any file."""
    if client != "claude":
        names = ("AGENTS.md", "AGENTS.override.md")
    else:
        names = CLAUDE_FILES if hides_agents_md(top) else AGENTS_FILES
    return follow(top, [top / n for n in names], client == "claude")


def follow(top: Path, starts: list, with_imports: bool, drafts=None) -> tuple:
    """rule_inputs for these files. drafts: path_key -> the draft read in that file's place."""
    drafts = drafts or {}
    todo = [(f, 0) for f in starts]  # in order of hops, so a file reached twice counts at its shortest
    seen, cant, done, base, outside = [], [], set(), top.resolve(), None
    while todo:
        f, hops = todo.pop(0)
        if is_remote(str(f)):
            cant.append(str(f))
            continue
        f = Path(os.path.normpath(f))
        try:  # the file itself, whatever name reached it (../ chains, links), so a cycle ends
            real = f.resolve()
        except OSError:
            real = f
        key = os.path.normcase(str(real))
        if key in done:
            continue
        done.add(key)
        if not real.is_relative_to(base):
            outside = outside_ok(top) if outside is None else outside
            if not outside:
                continue
        src = drafts.get(path_key(f), f)
        if not src.is_file():
            continue
        seen.append(f)
        if with_imports and hops < HOPS:
            try:
                text = src.read_text(encoding="utf-8", errors="replace")
            except OSError:
                cant.append(str(f))
                continue
            for p in imports(f, text):
                p = os.path.expanduser(p)
                if re.match(r"^[a-z][a-z0-9+.-]*://", p, re.I) or str(p).replace("\\", "/").startswith("//"):
                    cant.append(p)
                    continue
                todo.append((Path(p) if os.path.isabs(p) else (f.parent / p), hops + 1))
    return seen, cant


def unloaded_agents(top: Path, folder: Path, drafts=None) -> list:
    """The AGENTS_FILES in a folder of the checkout that Claude Code doesn't load: one of CLAUDE_FILES is read in
    their place, and neither it nor what the top folder loads imports them. In a subfolder only its own files hide them."""
    there = [folder / n for n in AGENTS_FILES if present(folder / n, drafts)]
    if not there or not hides_agents_md(folder, drafts, above=path_key(folder) == path_key(top)):
        return []
    first = CLAUDE_FILES if hides_agents_md(top, drafts) else AGENTS_FILES
    starts = [top / n for n in first] + [folder / n for n in CLAUDE_FILES]
    real = lambda f: path_key(f if is_remote(str(f)) else f.resolve())  # a CLAUDE.md linked to AGENTS.md loads it
    loaded = {real(f) for f in follow(top, starts, True, drafts)[0]}
    return [f for f in there if real(f) not in loaded]


def inputs_hash(top: Path, client: str) -> tuple:
    """(hash, files, can't verify) of the client's rule files. The store's records don't count: capture and
    the background cleanup change them on their own, so counting them kept putting passes out of date."""
    files, cant = rule_inputs(top, client)
    # Marked for Claude, so no result saved before 1.16.1 matches: with an empty store its hash was the same as
    # one without records, and an old pass would hide a later failure whose hash counted them.
    h = hashlib.sha256(b"rule files only\0" if client == "claude" else b"")
    for f in files:
        h.update(str(f.relative_to(top) if f.is_relative_to(top) else f).replace("\\", "/").encode() + b"\0")
        h.update(f.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return h.hexdigest(), files, cant


def old_memory_folder(root: Path, project: str) -> tuple:
    """(Claude Code's auto-memory folder for the project, the settings file that set it or None):
    autoMemoryDirectory if set (not from the project's shared settings, which Claude Code ignores for
    it), else <config>/projects/<slug>/memory. A folder set by a setting may serve other projects too."""
    import mem
    folder, f = mem._setting(mem.settings_files(project), "autoMemoryDirectory",
                             lambda v: isinstance(v, str) and v.strip(), skip=("project",))
    if folder:
        return Path(os.path.expanduser(folder)), f
    cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return cfg / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(root)) / "memory", None


def old_memories(root: Path, project: str) -> str:
    """What the old auto-memory folder holds, for the cleanup-history question: the answer can be checked against it."""
    folder, _ = old_memory_folder(root, project)
    if not folder.is_dir():
        return f"the old memory folder {folder} doesn't exist"
    n = sum(1 for f in folder.rglob("*.md") if f.name != "MEMORY.md" and not f.is_symlink())
    return f"the old memory folder {folder} holds {n} memory file(s)"


def auto_memory_on(project: str) -> bool:
    """As mem.py status decides it: CLAUDE_CODE_DISABLE_AUTO_MEMORY in this environment, else the setting."""
    import mem
    env = os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY")
    if env is not None:
        return env.strip().lower() in ("0", "false", "no", "off", "")
    v, _ = mem._setting(mem.settings_files(project), "autoMemoryEnabled", lambda v: isinstance(v, bool))
    return v is not False  # Claude Code's default is on


# ---------- state ----------
SHAPE = {"history": dict, "clients": dict, "checks": list, "left": dict, "unsaved": dict, "capture": dict,
         "agents": dict}


def load(d: Path) -> dict:
    """The saved answers and results; {} when there are none. A file that can't be read or has the wrong
    shape raises mem.Refused rather than reading as empty, so a later save can't erase what it holds."""
    import mem
    f = d / STATE
    if not f.exists():
        return {}
    try:
        s = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise mem.Refused(f"can't read {f} ({e}); nothing in it was changed")
    if not isinstance(s, dict):
        bad = ["not an object"]
    else:
        bad = [k for k, t in SHAPE.items() if k in s and not isinstance(s[k], t)]
        if not bad:
            bad = (["checks"] if any(not isinstance(r, dict) for r in s.get("checks", [])) else []) + (
                ["clients"] if any(not isinstance(v, list) for v in s.get("clients", {}).values()) else []) + (
                ["unsaved"] if not all(unsaved_ok(v) for v in s.get("unsaved", {}).values()) else []) + (
                ["capture"] if any(not isinstance(v, dict) or not isinstance(v.get("on"), bool)
                                   for v in s.get("capture", {}).values()) else [])
    if bad:
        raise mem.Refused(f"{f} has the wrong shape ({', '.join(bad)}); nothing in it was changed")
    return s


def unsaved_ok(u) -> bool:
    """One checkout's unsaved-instructions state: {"from": the owner's start, "reviewed": [ids of messages
    read]}. Keys 1.7.0's manual step kept (lines, batches) are left alone and not used."""
    return (isinstance(u, dict) and isinstance(u.get("from", ""), str)
            and isinstance(u.get("reviewed", []), list) and all(isinstance(i, str) for i in u.get("reviewed", [])))


def record_left(d: Path, key: str, text: str) -> str:
    """The owner chose to leave a held record held: keep that for this revision. Returns a note if it
    couldn't be saved (the leave itself stands; the update steps will ask about it again)."""
    import mem
    try:
        state = load(d)
        state.setdefault("left", {})[key] = mem.sha256(text)
        save(d, state)
        return ""
    except (mem.Refused, OSError) as e:
        return f" (not saved for the update steps, which will ask again: {e})"


def save(d: Path, state: dict):
    import mem
    mem.atomic_write(d / STATE, json.dumps(state, indent=1, sort_keys=True) + "\n")


def logged_imports(d: Path) -> tuple:
    """(dates of imports mem.py logged as finished, imports it began and didn't confirm, unreadable log entries)."""
    import mem
    done, unconfirmed, bad = [], 0, 0
    for f in (d / "provenance").glob("*.json") if (d / "provenance").is_dir() else []:
        try:
            e = json.loads(f.read_text(encoding="utf-8"))
            op = e.get("op")
        except (OSError, ValueError, AttributeError):
            bad += 1
            continue
        if op == "import":
            done.append(str(e.get("time", "")))
        elif op == "import" + mem.STARTED:
            unconfirmed += 1
    return done, unconfirmed, bad


def history(d: Path, state: dict) -> tuple:
    """(onboarded | first | unknown, evidence). An import logged by mem.py means a cleanup ran; nothing
    at all means a first onboarding; anything between is for the owner to say once. An import logged
    after the owner said "first" means the cleanup has since run."""
    said = state.get("history", {})
    done, unconfirmed, bad = logged_imports(d) if d.is_dir() else ([], 0, 0)
    if unconfirmed or bad:
        return "unknown", (f"{unconfirmed} import(s) begun and not confirmed, {bad} unreadable log entries: "
                           "check with mem.py check and audit")
    if said.get("value") == "onboarded" or (said.get("value") == "first" and not any(
            t > str(said.get("time") or said.get("date", "")) for t in done)):  # an import after the answer
        return said["value"], f"the owner said so ({said.get('date', '?')})"
    if not d.is_dir():
        return "first", "no memgate store"
    if done:
        return "onboarded", f"{len(done)} import(s) logged by mem.py, the last {max(done)[:10]}"
    retired = len(list((d / "archive").glob("*.md"))) if (d / "archive").is_dir() else 0
    records = sum(len(list((d / s).glob("*.md"))) for s in ("active", "quarantine") if (d / s).is_dir())
    if not retired and not records:
        return "first", "an empty store"
    return "unknown", (f"{records} record(s), {retired} retired, no import logged (a cleanup from before "
                       "memgate logged imports, rules moved by hand, or records added one by one)")


# ---------- the steps ----------
def step_rules(ctx):
    top = ctx["top"]
    claude = [n for n in (*CLAUDE_FILES, ".claude/AGENTS.md") if present(top / n)]  # read by Claude, not by Codex
    agents = present(top / "AGENTS.md")
    if not claude and not agents:
        return NA, "no CLAUDE.md or AGENTS.md here"
    where = "; ".join(f"{n} {git_state(top, n)}" for n in claude + (["AGENTS.md"] if agents else []))
    if not agents:
        read = {path_key(f) for f in rule_inputs(top, "claude")[0]}  # a link elsewhere isn't opened to count its lines
        lines = [f"the {len((top / n).read_text(encoding='utf-8', errors='replace').splitlines())} lines in {n}"
                 if path_key(top / n) in read else n for n in claude]
        return NEEDED, f"{where}; no AGENTS.md, so Codex doesn't load {', '.join(lines)}"
    if (top / "AGENTS.override.md").is_file():
        where += "; AGENTS.override.md is here, and Codex reads it in place of AGENTS.md"
    if path_key(top / "AGENTS.md") not in {path_key(f) for f in rule_inputs(top, "codex")[0]}:
        return CANT, f"{where}; AGENTS.md is a link that leads outside this project, so it isn't opened"
    hider = hides_agents_md(top)
    if top / "AGENTS.md" in unloaded_agents(top, top):
        return NEEDED, (f"{where}; Claude Code doesn't load AGENTS.md here: {hider} is read in its place and doesn't "
                        "import it. A CLAUDE.md in this project with the line @AGENTS.md loads it")
    if not (top / "AGENTS.md").read_text(encoding="utf-8", errors="replace").strip():
        return NEEDED, f"{where}; AGENTS.md is empty"
    how = "Claude Code loads AGENTS.md through an import" if hider else "Claude Code (2.1.277 or later) reads AGENTS.md itself"
    return DONE, f"{where}; {how} (whether every moved rule arrived is the load check's to show)"


def step_held(ctx):
    import mem
    d, state = ctx["store"], ctx["state"]
    if not (d / "quarantine").is_dir():
        return NA, "no held records"
    waiting, left = [], []
    for f in sorted((d / "quarantine").glob("*.md")):
        try:
            text = f.read_text(encoding="utf-8")
            held = mem.parse(text).get("held", "")
        except (OSError, UnicodeDecodeError, mem.Refused):
            return CANT, f"can't read {f.name}"
        if not held.startswith(mem.OWNER_HELD):
            continue  # a validation hold: fixed with update or retire, in the dashboard's usual way
        (left if state.get("left", {}).get(f.stem) == mem.sha256(text) else waiting).append(f.stem)
    if waiting:
        return NEEDED, f"held for the owner: {', '.join(waiting)}"
    if left:
        return LEFT, f"left held at this revision: {', '.join(left)}"
    return DONE, "none held for the owner"


def step_folder(ctx):
    old, set_by = ctx["old_folder"]
    if is_remote(str(old)):
        return CANT, f"{old} is on another machine; not opened"
    if not old.is_dir():
        return DONE, f"no old memory folder ({old})"
    files, errors = [], []
    for base, _, names in os.walk(old, onerror=errors.append):
        files += [Path(base) / n for n in names]
    if errors:
        return CANT, f"can't list all of {old}: {errors[0]}"
    if not files:
        return DONE, f"{old} is empty"
    if ctx["auto_on"]:
        return NA, f"{len(files)} files in {old}, but built-in auto memory is still on here, so it's in use"
    other = [f.name for f in files if f.suffix.lower() != ".md"]
    if set_by:  # one project's checks can't show that the others sharing it are done with it
        return CANT, (f"{len(files)} files in {old}, set by autoMemoryDirectory in {set_by}, which other projects "
                      "may also use; memgate can't tell which, so it isn't offered for disposal: check by hand")
    blocked = [c for c, (st, _) in ctx["load"].items() if st != DONE] if ctx["load"] else ["the clients used here (not recorded)"]
    return NEEDED, (f"{len(files)} files in {old}" + (f" ({len(other)} not .md: {', '.join(other[:5])})" if other else "")
                    + (f"; before disposal, a passing load check for: {', '.join(blocked)}" if blocked else ""))


def when(t: str):
    """An ISO time as an aware UTC datetime (a time without a zone is local); None if it isn't one."""
    import datetime as dt
    try:
        x = dt.datetime.fromisoformat(str(t).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (x if x.tzinfo else x.astimezone()).astimezone(dt.timezone.utc)


def unsaved(ctx) -> tuple:
    """(this checkout's state for the step, its transcripts, the messages not read yet: from the owner's start
    on, and not read by a capture run; None before the owner gives a start). Only sessions started in this
    checkout count: another worktree's are its own."""
    from onboarding import messages
    mine = ctx["state"].get("unsaved", {}).get(ctx["folder_key"], {})
    top = Path(ctx["top"]).resolve()
    tr = messages.read(top)
    mine_files, tops = set(), {}
    for f in tr["files"]:
        try:
            start = messages.first_cwd(Path(f))
        except OSError as e:  # gone since read() listed it (retention), or unreadable now
            tr["unreadable"].append((str(f), str(e)))
            continue
        if start not in tops:
            tops[start] = start if start is None or start == top or not start.is_dir() else checkout(start)
        if start is not None and tops[start] == top:
            mine_files.add(f)
    tr = dict(tr, files={f: t for f, t in tr["files"].items() if f in mine_files},
              messages=[m for m in tr["messages"] if m["file"] in mine_files])
    start = when(mine.get("from", ""))
    if not start:
        return mine, tr, None
    done = set(mine.get("reviewed", []))
    return mine, tr, [m for m in tr["messages"] if m["id"] not in done and (when(m["time"]) or start) >= start]


def step_unsaved(ctx):
    import datetime as dt, mem
    mine, tr, todo = unsaved(ctx)
    days, where = mem.transcript_retention(str(ctx["top"]))
    ms = tr["messages"]
    cover = (f"{len(tr['files'])} Claude Code transcript(s) of this project, kept {days} days ({where}); "
             "Codex sessions aren't read")
    if tr["unplaced"] or tr["unreadable"] or tr["unidentified"]:
        cover += (f"; not read: {len(tr['unplaced'])} transcript(s) that record no folder, {len(tr['unreadable'])} "
                  f"unreadable" + (f" ({tr['unreadable'][0][1]})" if tr["unreadable"] else "")
                  + f", {tr['unidentified']} owner message(s) with no row id or time")
    M = "%Y-%m-%dT%H:%M"
    # every time this row shows is local, as --unsaved-from takes it; the logs keep UTC
    def here(t):  # local datetime, or None for a missing, damaged or out-of-range time
        try:
            w = when(t) if t else None
            return w.astimezone() if w else None
        except (OSError, OverflowError, ValueError):
            return None

    def local(t, f="%Y-%m-%dT%H:%M:%S"):
        return "none" if not t else f"{here(t):{f}}" if here(t) else "unknown time"
    oldest = min((m["time"] for m in ms if here(m["time"])), key=here, default="")  # by time; damaged ones skipped
    if todo is None:
        done, _, _ = logged_imports(ctx["store"])
        last = max((here(t) for t in done if here(t)), default=None)  # a damaged entry never reaches the command
        first = here(oldest)
        start = f"{last or first:%Y-%m-%dT%H:%M:%S}" if (last or first) else dt.date.today().isoformat()
        return NEEDED, (f"where to start isn't recorded. The oldest message left is {local(oldest)}"
                        + (f"; the last import mem.py logged, {last:%Y-%m-%dT%H:%M:%S}" if last else "")
                        + "; times are local. Start from the last import, or with none the oldest message, or with "
                          f"neither today: mem.py onboarding-set --cwd {ctx['top']} --unsaved-from {start}. "
                          f"Covers: {cover}")
    gap = ""
    first = when(oldest) if oldest else None
    if first is None or when(mine["from"]) < first:
        gap = (f"; nothing from {local(mine['from'], M)} to {local(oldest, M) if oldest else 'now'} is left to check (deleted after "
               f"{days} days, or none was written)")
    import capture
    cs = ctx["state"].get("capture", {}).get(ctx["folder_key"]) or {}
    on = cs.get("on")
    c = capture.folder(ctx["store"], ctx["folder_key"], make=False)
    n, files = capture.waiting(c)
    row = capture.last_log(c)
    stopped = on and capture.failures(c, str(cs.get("since") or ""))[0] >= capture.FAILS
    cap = (f"capture is stopped after {capture.FAILS} failed runs in a row: "
           f"{capture.mem_command('onboarding-set --cwd ' + shlex.quote(str(ctx['top'])) + ' --capture on')} "
           "starts it again (the owner's approval box)" if stopped else
           "capture is on" if on else f"capture is off: mem.py onboarding-set --cwd {ctx['top']} --capture on "
                                      "(the owner's approval box)") + (
        f"; {n} drafted line(s) wait for the owner's answer in {c / 'open'}" if n else "") + (
        f"; the last run failed ({local(row[0], M)}: {row[3][:150] if len(row) > 3 else ''})"
        if len(row) > 1 and row[1] == "failed" else "")
    state = NEEDED if (not on or n or (len(row) > 1 and row[1] == "failed")) else DONE
    if not todo:
        return state, (f"no messages left to read since {local(mine['from'], M)} in what was checked; {cap}{gap}; "
                       f"times are local. Covers: {cover}")
    f0 = todo[0]["file"]
    due = when(tr["files"][f0]) + dt.timedelta(days=days)
    due = here(due.isoformat()) or due  # the local date, as the rest of the row
    size = sum(len(m["text"]) + len(m["prev"]) for m in todo) // 4
    return state, (f"{len(todo)} owner message(s) not read yet, {local(todo[0]['time'], M)} to {local(todo[-1]['time'], M)}, "
                   f"about {size} tokens with the agent turns they answered; the oldest one's transcript "
                   f"({Path(f0).name}) is due to be deleted about {due.date()} (an estimate: the file's last change "
                   f"+ {days} days); {cap}{gap}; times are local. Covers: {cover}")


def load_check(ctx, clients=None) -> dict:
    """Per client the owner uses here (or the clients given): (status, evidence)."""
    clients = clients or ctx["state"].get("clients", {}).get(ctx["folder_key"])
    if not clients:
        return {}
    out = {}
    for c in clients:
        h, files, cant = inputs_hash(ctx["top"], c)
        runs = [r for r in ctx["state"].get("checks", []) if r.get("folder") == ctx["folder_key"] and r.get("client") == c]
        names = ", ".join(str(f.relative_to(ctx["top"]) if f.is_relative_to(ctx["top"]) else f) for f in files) or "no rule files"
        extra = f"; inputs {h[:12]}" + (f"; can't verify: {', '.join(cant)}" if cant else "")
        match = [r for r in runs if r.get("inputs") == h]
        if cant:
            out[c] = (CANT, f"rule files that can't be read from here, so no result can stand for them{extra}")
        elif match and match[-1].get("outcome") == "pass":
            out[c] = (DONE, f"passed {match[-1].get('date', '?')} with the current {names}{extra}")
        elif match:
            out[c] = (NEEDED, f"failed {match[-1].get('date', '?')} with the current {names}; run it again after fixing{extra}")
        else:
            out[c] = (NEEDED, ("no check saved for the current rule files" if runs else "no check saved") + f" ({names}){extra}")
    return out


def agent_hash(top: Path) -> tuple:
    """(hash, files): the project's own subagent definitions and skills, names and contents."""
    fs = [*sorted((top / ".claude" / "agents").glob("*.md")), *sorted((top / ".claude" / "skills").glob("*/SKILL.md"))]
    h = hashlib.sha256()
    for f in fs:
        h.update(f.relative_to(top).as_posix().encode() + b"\0" + file_sha(f).encode() + b"\0")
    return h.hexdigest(), fs


def step_agents(ctx):
    top = ctx["top"]
    try:
        h, fs = agent_hash(top)
    except OSError as e:
        return CANT, f"can't read this project's subagent definitions or skills: {e}"
    if not fs:
        return NA, "no subagent definitions or skills in this project (.claude/agents, .claude/skills)"
    names = ", ".join(f.relative_to(top).as_posix() for f in fs)
    got = ctx["state"].get("agents", {}).get(ctx["folder_key"])
    if isinstance(got, dict) and got.get("inputs") == h:
        return DONE, f"checked {got.get('date', '?')} with the current files ({names})"
    return NEEDED, (("changed since the check of " + str(got.get("date", "?"))) if isinstance(got, dict)
                    else "never checked against this project's memories and rules") + f" ({names}); inputs {h[:12]}"


STEPS = [
    {"id": "rules-in-agents-md", "since": "1.6.0", "check": step_rules,
     "why": "Rules moved into CLAUDE.md alone reach Claude but not Codex; since memory-optimizer 2026-12-02 "
            "they go in AGENTS.md, which Claude Code reads too: itself when there is no CLAUDE.md, else imported.",
     "how": "memory-optimizer step 2 (rules in AGENTS.md; a CLAUDE.md that is there imports it) and step 4 (back up, write). "
            "Before writing, if the repository is public, git-ignore both (add them to .gitignore, or make one): "
            "git add then skips them (in a private one tracking is fine). One git already tracks stays tracked: a private "
            "CLAUDE.md's rules never go into a tracked AGENTS.md: they stay in CLAUDE.md, listed in the report; lines "
            "only for Claude stay in CLAUDE.md; the report shows the diff."},
    {"id": "held-records", "since": "1.6.0", "check": step_held,
     "why": "A record held for the owner's decision during a cleanup stays out of every session until decided.",
     "how": "Show it to the owner: approve, change, retire, or leave held (mem.py release --key K --answer "
            "load|drop|leave). Leaving it is recorded for that revision and not asked again."},
    {"id": "old-memory-folder", "since": "1.6.0", "check": step_folder,
     "why": "The old auto-memory folder stays after a cleanup; until it goes, nothing shows every instruction "
            "in it reached its new home.",
     "how": "Match each instruction in each file to its destination or recorded decision (record, retirement, "
            "leave_out, a rules-file line, a skill) and list anything unmatched. With all matched, a passing "
            "load check for each client the owner uses here: check the folder is unchanged, then the Recycle Bin "
            "(memory-optimizer step 4)."},
    {"id": "unsaved-instructions", "since": "1.7.0", "check": step_unsaved,
     "why": "After a cleanup, an instruction the owner gives in a session is kept only if that session saves "
            "it; upkeep at compaction asks only whether a message changes a saved rule, and Claude Code deletes "
            "transcripts after cleanupPeriodDays. Nothing else reads what the owner said since.",
     "how": "Turn capture on from where to start (mem.py onboarding-set --cwd PROJECT --unsaved-from YYYY-MM-DD "
            "--capture on): a start already recorded stays; otherwise the last import mem.py logged, or with none "
            "the oldest message left, as the row says; the report says from when it reads. The approval box says "
            "what is sent where. "
            "From then on each Claude Code session start here reads the messages not read yet in the background "
            "(capture.py), drafts lines into the store's capture folder, and saves as rules of this project the "
            "lines whose quotes are found in the owner's messages (tier 1: one; tier 2: on two different days; "
            "tier 3: never), and as design records the facts the owner stated about the project. The next session start sends the owner a Claude Code notice listing what was saved; the owner removes one by asking a "
            "session to propose retiring it (mem.py propose retire), which their approval box decides."},
    {"id": "agent-files", "since": "1.7.7", "check": step_agents,
     "why": "Cleanups before 1.7.7 didn't establish that the project's subagent definitions and skills were "
            "compared with its memories and rules, so where they contradict each other or one lacks what the "
            "other says may never have shown.",
     "how": "Read each in full beside the project's rule files and memgate records (memory-sort step 1); list each "
            "contradiction with file:line on both sides, and each gap with the line that says it and the files "
            "searched for it. Fix each contradiction a rule file or memgate record settles (the rule wins; back the "
            "file up first) and list the rest in the report. Then record it: mem.py onboarding-set --cwd PROJECT "
            "--agent-files checked --inputs VALUE (--agent-inputs VALUE beside load checks): after any fix, run this "
            "report again, check the fixed files, and give the inputs value it shows then."},
    {"id": "load-check", "since": "1.6.0", "check": None,
     "why": "Rules that moved can stop loading for one client without anyone noticing.",
     "how": "memory-optimizer step 4's load check, per client: Claude loads the rule "
            "files and memgate's records (through the hook), Codex loads AGENTS.md; both get the task text, "
            "and either can open files the rules point to, all sent to that client's provider. Save each "
            "result: mem.py onboarding-set --cwd PROJECT --load-check CLIENT --outcome pass|fail --tasks FILE --inputs VALUE, "
            "the four once per client, with the inputs value shown here before the check ran."},
]


def report(cwd, d: Path) -> str:
    import mem
    top, root = checkout(cwd), mem.project_root(str(cwd))
    try:
        state = load(d) if d.is_dir() else {}
    except mem.Refused as e:
        return f"memgate onboarding steps for {top}: can't read the saved answers: {e}"
    hist, why = history(d, state)
    out = [f"memgate onboarding steps for {top} (memgate {mem.CODE_VERSION})",
           f"Cleanup history: {LABEL.get(hist, hist)}: {why}"]
    try:  # the background cleanup of the old auto memories (optimize.py), where it applies
        import optimize
        line = optimize.status_line(d, str(cwd))
    except Exception as e:  # noqa: BLE001 - the report still shows the rest
        line = f"Background memory cleanup: can't tell ({type(e).__name__})"
    if line:
        out.append(line)
    if hist != "onboarded":
        out.append("No update steps: " + (
            "its old memories were never cleaned up: that is the memory-optimizer's whole job, not an update."
            if hist == "first" else
            f"say once whether this project's old memories were cleaned up ({old_memories(root, str(top))}): "
            f"mem.py onboarding-set --cwd {top} --history cleaned-up|not-cleaned-up (the owner's answer, recorded)."))
        return "\n".join(out)
    ctx = {"top": top, "root": root, "store": d, "state": state, "folder_key": str(top),
           "old_folder": old_memory_folder(root, str(top)), "auto_on": auto_memory_on(str(top))}
    ctx["load"] = load_check(ctx)
    needed = cant = 0
    head = len(out)
    for s in STEPS:
        if s["id"] == "load-check":
            if not ctx["load"]:
                rows = [(NEEDED, f"which clients the owner uses here isn't recorded: mem.py onboarding-set "
                                 f"--cwd {top} --clients claude, plus codex if Codex sessions ran in this checkout "
                                 "(their cwd, in ~/.codex/sessions), in the same command as the checks")]
                for c in CLIENTS:  # reference values, not steps: a client not used here needs no check
                    try:
                        ev = load_check(ctx, [c])[c][1]
                    except OSError as e:
                        ev = f"inputs unavailable ({type(e).__name__}: {e})"
                    rows.append(("for reference", f"{c}, if used here: {ev}"))
            else:
                rows = [(st, f"{c}: {ev}") for c, (st, ev) in ctx["load"].items()]
        else:
            rows = [s["check"](ctx)]
        for st, ev in rows:
            needed += st == NEEDED
            cant += st == CANT
            out.append(f"- {s['id']} (since {s['since']}): {st}: {ev}")
        if any(st in (NEEDED, CANT) for st, _ in rows):
            out.append(f"    why: {s['why']}\n    how: {s['how']}")
    if needed:  # the owner's one request is enough
        out.insert(head, "The owner's request to onboard this project is their yes to every needed step below: do "
                   "them without asking (back up each file first; the Recycle Bin, never deleting), record the "
                   "answers and results, if any, in one mem.py onboarding-set command (one approval box), then "
                   "report once, in plain words: what changed, the backups, how to undo each, and each new file a "
                   "tracked file names (an import such as @AGENTS.md), to commit with it; backups and git-ignored "
                   "files stay local. Held records and a cleanup history this can't tell stay the owner's to answer.")
    out.append(f"{needed} needed, {cant} can't read." if cant else f"{needed} needed." if needed else "Nothing needed.")
    return "\n".join(out)
