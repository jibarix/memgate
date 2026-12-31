r"""Which repositories a workspace holds, and which memories and transcripts belong to them,
decided before any memory or message is opened. Read-only; creates nothing.
A Claude Code session folder is named after its cwd with every non-alphanumeric as "-", so
"Projects\old" and a sibling "Projects-old" get the same name: each folder goes to every selected
repository that one of its transcripts' first recorded cwd falls in (only that field is read), and
asks.py reads each transcript only for the repository it was placed in. The memory/ files of a folder that holds sessions
of more than one place, or one whose place can't be told, are left out (listed): whose they are can't be told. A folder whose transcripts expired
is matched by name only when no sibling of the workspace could share that name."""
import json, os, re, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # memgate
import dash, mem  # noqa: E402

NO_CWD = "no recorded cwd: whose session it is can't be told"
CLAUDE_PROJECTS = Path(os.environ.get("CLAUDE_PROJECTS_DIR") or Path.home() / ".claude" / "projects")  # override for tests


def repositories(workspace, exclude=()):
    """The workspace folder and each folder directly in it, minus exclusions and links that lead outside."""
    ws = Path(workspace).resolve()
    repos, skipped = [ws], []
    for p in sorted(ws.iterdir(), key=lambda p: p.name.casefold()):
        if not p.is_dir():
            continue
        if p.name in exclude:
            skipped.append((p.name, "excluded"))
            continue
        real = p.resolve()
        if real.parent != ws:
            skipped.append((p.name, f"links outside the workspace ({real})"))
            continue
        repos.append(real)
    return repos, skipped


def folder_cwds(folder, errors):
    """{transcript: its first recorded absolute cwd, or None} for each transcript of a session folder.
    Reads only the cwd field, as far into the file as it takes to find one (as asks.py does)."""
    cwds = {}
    for f in dash.entries(folder, errors):
        if not f.match("*.jsonl"):
            continue
        cwds[f] = None
        try:
            with f.open("rb") as stream:
                for line in stream:
                    if b'"cwd"' not in line:
                        continue
                    try:
                        event = json.loads(line.decode("utf-8-sig"))
                    except (UnicodeDecodeError, ValueError):
                        continue
                    cwd = event.get("cwd") if isinstance(event, dict) else None
                    if isinstance(cwd, str) and Path(cwd).is_absolute():
                        cwds[f] = Path(cwd)
                        break
        except dash.READ_ERRORS:
            errors.add(f)
            cwds.pop(f, None)
    return cwds


def session_folders(workspace, repos):
    """{repo: [session folders]} by recorded cwd; the folders and transcripts left out, and why; the shared
    folders: those holding sessions of more than one place, or one that can't be placed, whose memory/
    files can't be told apart; and {transcript: repo} for each transcript placed."""
    ws = Path(workspace).resolve()
    prefix = re.sub(r"[^A-Za-z0-9]", "-", str(ws))
    deepest = sorted(repos, key=lambda r: -len(r.parts))
    found, left_out, shared, placed = {r: [] for r in repos}, [], set(), {}
    for folder in sorted(CLAUDE_PROJECTS.iterdir()):
        if not folder.is_dir() or not (folder.name == prefix or folder.name.startswith(prefix + "-")):
            continue  # can't be in this workspace: its cwd's text doesn't start with the workspace's
        errors = set()
        cwds = folder_cwds(folder, errors)
        if not any(c is not None for c in cwds.values()):  # transcripts expired: fall back to the name
            for f in sorted(errors) + sorted(cwds):
                left_out.append((f"{folder.name}/{f.name}", "couldn't be read" if f in errors else NO_CWD))
            named = [r for r in repos if re.sub(r"[^A-Za-z0-9]", "-", str(r)) == folder.name]
            rivals = [q for q in ws.parent.iterdir() if q != ws and q.is_dir()
                      and folder.name.startswith(re.sub(r"[^A-Za-z0-9]", "-", str(q)))]
            if len(named) == 1 and not rivals:  # no sibling can share the name
                found[named[0]].append(folder)
            else:
                left_out.append((folder.name, "no cwd recorded and the name " +
                                 ("could also be " + ", ".join(q.name for q in rivals) if rivals else
                                  "matches no selected repository")))
            continue
        places, why = {f: None for f in errors}, {f: "couldn't be read" for f in errors}
        for f, cwd in cwds.items():  # a shared name can hold a sibling's sessions beside this workspace's
            if cwd is None:
                places[f], why[f] = None, NO_CWD
                continue
            if not cwd.exists():
                places[f], why[f] = None, "its folder no longer exists"
                continue
            cwd = cwd.resolve()
            repo = next((r for r in deepest if cwd == r or cwd.is_relative_to(r)), None)
            if repo is None:
                places[f], why[f] = None, "outside the workspace or excluded"
            elif repo == ws and cwd != ws:
                places[f], why[f] = None, "an excluded or linked folder"
            else:
                places[f] = repo
        for f, w in sorted(why.items()):
            if w in ("couldn't be read", NO_CWD):  # whose these are can't be told: name each one
                left_out.append((f"{folder.name}/{f.name}", w))
        homes = {r for r in places.values() if r is not None}
        for f, r in places.items():
            if r is not None:
                placed[f] = r
        for repo in sorted(homes):
            found[repo].append(folder)
        if not homes:
            left_out.append((folder.name, "; ".join(sorted(set(why.values())))))
            continue
        if len(set(places.values())) > 1:  # more than one place, or a session that can't be placed
            shared.add(folder)
            for reason in sorted(set(why.values()) - {"couldn't be read", NO_CWD}):
                n = sum(1 for w in why.values() if w == reason)
                left_out.append((folder.name, f"{n} of its {len(places)} sessions: {reason}"))
    return found, left_out, shared, placed


def store_of(repo):
    """The repo's memgate store if it has one (mem.store_path creates nothing)."""
    d = mem.store_path(str(repo))
    return d if mem.has_store(d) else None
