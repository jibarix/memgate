"""Dated snapshots of every memory in a workspace, to see what they said at a date and what changed since
(read-only on the memories; writes only into SNAP_DIR).
Usage:
  python -I snapshot.py WORKSPACE SNAP_DIR [--exclude REPO ...]   save one, only if something changed
  python -I snapshot.py --compare SNAP_DIR [FROM [TO]]            what was added, removed or changed
FROM and TO are dates (YYYY-MM-DD: the last snapshot on or before that day) or snapshot file names in
SNAP_DIR; the defaults are the two latest snapshots. Memories are read as meta_memory.py reads them (each
repository's old auto-memory files and its memgate store: active, held and retired), one entry per file,
with the file's full text."""
import datetime as dt, difflib, json, os, re, sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import meta_memory  # noqa: E402
import workspace as W  # noqa: E402

FIELDS = ("status", "kind", "date", "retired", "title")
NAME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{6}(_\d{2})?\.json")


def ident(it):  # one per file: a retired copy, a held one and a reused key stay apart
    return f"{it['repo']}/{it['store']}/{it['file']}"


def take(workspace, exclude=()):
    items, left_out = meta_memory.gather_items(workspace, exclude, raw=True)
    mems = {ident(i): {"key": i["key"], "origin": i.get("origin", ""), "text": i["source"],
                       **{f: i.get(f, "") for f in FIELDS}} for i in sorted(items, key=ident)}
    if len(mems) != len(items):
        sys.exit("two memories share one repository, store and file name; snapshot not saved")
    return {"workspace": str(Path(workspace).resolve()), "exclude": sorted(exclude),
            "repos": sorted(r.name for r in W.repositories(workspace, exclude)[0]),
            "memories": mems, "left_out": sorted(f"{n} ({why})" for n, why in left_out),
            "unread": sorted(n for n, _ in left_out)}


def snapshots(snap_dir):  # an empty one is a name reserved by a save still running (no hard links)
    return sorted(f for f in Path(snap_dir).glob("*.json") if NAME.fullmatch(f.name) and f.stat().st_size)


def load(f):
    return json.loads(Path(f).read_text(encoding="utf-8"))


SAME = ("workspace", "repos", "memories", "left_out")


def save(workspace, snap_dir, exclude=(), now=None):
    """Writes SNAP_DIR/<date>T<time>.json and returns its path, or None when neither the memories nor
    what was read changed since the last. Never replaces a snapshot: a second in the same second gets _02."""
    snap = take(workspace, exclude)
    old = snapshots(snap_dir)
    if old and all(load(old[-1]).get(k) == snap[k] for k in SAME):
        return None
    now = now or dt.datetime.now()
    d = Path(snap_dir)
    d.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"taken": now.isoformat(timespec="seconds"), **snap}, ensure_ascii=False, indent=1)
    tmp = d / f".{now:%Y-%m-%dT%H%M%S}-{os.getpid()}.partial"
    try:
        tmp.write_text(text, encoding="utf-8")
        for n in range(1, 100):
            f = d / (f"{now:%Y-%m-%dT%H%M%S}" + (f"_{n:02d}" if n > 1 else "") + ".json")
            try:
                os.link(tmp, f)  # fails if f exists: a complete file appears under a new name, or none
                return f
            except FileExistsError:
                continue
            except OSError:  # no hard links on this drive (FAT, exFAT)
                try:
                    if os.name == "nt":
                        os.rename(tmp, f)  # on Windows a rename never replaces an existing file
                    else:  # reserve the name, then swap the complete file in; an empty file is skipped
                        os.close(os.open(f, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                        os.replace(tmp, f)
                except FileExistsError:
                    continue
                return f
        raise SystemExit(f"99 snapshots already in that second in {d}")
    finally:
        tmp.unlink(missing_ok=True)


def pick(snap_dir, ref):
    all_ = snapshots(snap_dir)
    named = [f for f in all_ if f.name == ref]
    if named:
        return named[0]
    try:
        day = dt.date.fromisoformat(ref) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", ref) else None
    except ValueError:
        day = None
    if day is None:
        sys.exit(f"{ref!r} is neither a date (YYYY-MM-DD) nor a snapshot file in {snap_dir}")
    on_or_before = [f for f in all_ if f.name[:10] <= ref]
    if not on_or_before:
        sys.exit(f"no snapshot on or before {ref} in {snap_dir}")
    return on_or_before[-1]


def not_read(k, S):
    """True when memory k's repository, store, folder or file wasn't read for snapshot S."""
    repo, store, rest = k.split("/", 2)
    if repo not in S["repos"]:
        return True
    for n in S.get("unread", ()):
        if (k == n or k.startswith(n + "/") or (store == "auto" and (rest == n or rest.startswith(n + "/")))
                or (store == "memgate" and n == f"{repo}'s memgate store")):
            return True
    return False


def diff(a, b):
    return ["", "```diff"] + list(difflib.unified_diff(a.splitlines(), b.splitlines(), "before", "after",
                                                       lineterm="", n=1)) + ["```"]


def compare(a_file, b_file):
    A, B = load(a_file), load(b_file)
    a, b = A["memories"], B["memories"]
    lines = [f"# Memories: {Path(a_file).stem} -> {Path(b_file).stem}", ""]
    if A["workspace"] != B["workspace"]:
        sys.exit(f"these snapshots are of different workspaces ({A['workspace']}, {B['workspace']}); "
                 "compare two of one workspace")
    for what in ("repos", "left_out"):
        gone, new = sorted(set(A[what]) - set(B[what])), sorted(set(B[what]) - set(A[what]))
        if gone or new:
            lines += [f"Read differently ({'repositories' if what == 'repos' else 'left out'}): "
                      + "; ".join([f"no longer: {x}" for x in gone] + [f"now: {x}" for x in new]), ""]
    added, removed = sorted(set(b) - set(a)), sorted(set(a) - set(b))
    unread = [k for k in removed if not_read(k, B)]  # not looked at then, not deleted
    unseen = [k for k in added if not_read(k, A)]  # there before, perhaps, but not looked at
    removed = [k for k in removed if k not in unread]
    added = [k for k in added if k not in unseen]
    by = defaultdict(lambda: ([], []))  # memgate moves a record between its folders (held, retired)
    for k in removed:
        if k.split("/")[1] == "memgate":
            by[(k.split("/")[0], a[k]["key"])][0].append(k)
    for k in added:
        if k.split("/")[1] == "memgate":
            by[(k.split("/")[0], b[k]["key"])][1].append(k)
    moved = [(r[0], d[0]) for r, d in by.values()  # an archived copy never moves on: archive to archive isn't one
             if len(r) == 1 and len(d) == 1 and not (r[0].split("/")[2] == d[0].split("/")[2] == "archive")]
    for r, d in moved:
        removed.remove(r), added.remove(d)
    changed = [(k, k) for k in sorted(set(a) & set(b)) if a[k] != b[k]] + sorted(moved)
    lines.append(f"{len(added)} added, {len(removed)} removed, {len(changed)} changed "
                 f"({len(moved)} of them moved), {len(set(a) & set(b)) - len(changed) + len(moved)} unchanged"
                 + (f", {len(unread)} not read in the later snapshot" if unread else "")
                 + (f", {len(unseen)} not read in the earlier snapshot" if unseen else "") + ".")
    for title, keys, src, sign in (("Added", added, b, "+"), ("Removed", removed, a, "-")):
        if keys:
            lines += ["", f"## {title}"]
            for k in keys:
                lines += ["", f"### {k} [{src[k]['status']}]", "", "```diff"]
                lines += [sign + x for x in src[k]["text"].splitlines()] + ["```"]
    if changed:
        lines += ["", "## Changed"]
        for ka, kb in changed:
            lines += ["", f"### {kb}" if ka == kb else f"### {ka} -> {kb} (same key; likely moved in its store)"]
            for f in FIELDS:
                if a[ka][f] != b[kb][f]:
                    lines.append(f"- {f}: {a[ka][f]!r} -> {b[kb][f]!r}")
            if a[ka]["text"] != b[kb]["text"]:
                lines += diff(a[ka]["text"], b[kb]["text"])
    for title, keys in (("later", unread), ("earlier", unseen)):
        if keys:
            lines += ["", f"## Not read in the {title} snapshot (its repository, folder or file wasn't read)", ""]
            lines += [f"- {k}" for k in keys]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["--compare"]:
        if not 2 <= len(a) <= 4:
            sys.exit(__doc__)
        d, refs = a[1], a[2:]
        all_ = snapshots(d)
        if len(refs) < 2 and len(all_) < 2 - len(refs):
            sys.exit(f"fewer than two snapshots in {d}")
        frm = pick(d, refs[0]) if refs else all_[-2]
        to = pick(d, refs[1]) if len(refs) > 1 else all_[-1]
        sys.stdout.reconfigure(encoding="utf-8")
        print(compare(frm, to), end="")
    else:
        ex = []
        while "--exclude" in a:
            k = a.index("--exclude"); ex.append(a[k + 1]); del a[k:k + 2]
        if len(a) != 2:
            sys.exit(__doc__)
        f = save(a[0], a[1], tuple(ex))
        print(f"saved {f}" if f else "nothing changed since the last snapshot; none saved")
