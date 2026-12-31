"""Meta-memory prototype (read-only): every memory in one workspace, across repositories and time,
and which ones say the same thing in more than one repository.
Usage: python -I meta_memory.py WORKSPACE OUT_DIR [--min SIM] [--exclude REPO ...]
Resolves the workspace's repositories first (workspace.py), then reads only their old
auto-memory folders and memgate stores.
Writes OUT_DIR/items.json and OUT_DIR/report.md. Changes nothing else. No model: matching is
shared uncommon words (tf-idf cosine), so it finds shared wording, not shared meaning."""
import datetime as dt, json, math, os, re, sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # memgate
sys.path.insert(0, str(Path(__file__).resolve().parent))
import dash, mem  # noqa: E402

DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
WORD = re.compile(r"[a-z][a-z0-9_\-]{2,}")
STOP = set("""the and for that this with from are was not but you your they them their have has had
when what which who will would should can could into than then there here about after before also only
just more most some any all each every one two its it's per via use used using don't doesn't isn't
it’s don’t owner user user's session sessions memory memories claude why how apply rule project""".split())


def front(text):
    """Frontmatter fields (flat and metadata.*) and the body of an auto-memory file."""
    fields, body = {}, text
    if text.startswith("---"):
        head, _, body = text[3:].partition("\n---")
        for line in head.splitlines():
            k, sep, v = line.strip().partition(":")
            if sep:
                fields[k.strip()] = v.strip().strip('"')
    return fields, body


def gather_items(workspace, exclude=(), raw=False):
    """Repositories first (workspace.py), then only their memories: nothing else is opened. With raw, each
    item also carries its file (relative to its folder or store) and full source text, and MEMORY.md, earlier
    revisions and an auto-memory file imported into memgate are kept too (snapshot.py)."""
    import workspace as W
    repos, skipped = W.repositories(workspace, exclude)
    folders, left_out, shared, _ = W.session_folders(workspace, repos)
    for folder in sorted(shared):  # its memory/ files may be a sibling's: whose they are can't be told
        for f in sorted((folder / "memory").glob("*.md")):
            left_out.append((f"{folder.name}/memory/{f.name}", "the folder holds sessions of more than one "
                             "place, or one whose place can't be told, so whose memory this is can't be told"))
    today, items = dt.date.today(), []
    for repo in repos:
        custom, _ = mem._setting(mem.settings_files(str(repo)), "autoMemoryDirectory",
                                 lambda v: isinstance(v, str) and v.strip(), skip=("project",))
        if custom:  # Claude Code's autoMemoryDirectory: its layout isn't checked, so it isn't read
            left_out.append((f"{repo.name}'s memories in {custom}", "autoMemoryDirectory is set; that folder isn't read"))
        for folder in (x for x in folders[repo] if x not in shared):  # 1. old auto-memory folders
            for f in sorted((folder / "memory").glob("*.md")) if (folder / "memory").is_dir() else []:
                if f.name == "MEMORY.md" and not raw:  # the index Claude Code loads; a snapshot keeps it
                    continue
                src = f.read_text(encoding="utf-8", errors="replace")
                fields, body = front(src)
                date = (DATE.search(fields.get("modified", "")) or DATE.search(
                    dt.date.fromtimestamp(f.stat().st_mtime).isoformat())).group()
                items.append({"repo": repo.name, "key": f.stem, "store": "auto", "status": "old file",
                              "date": date, "kind": fields.get("type", ""),
                              "date_basis": "its modified field" if DATE.search(fields.get("modified", "")) else "the file's modified time",
                              "title": fields.get("description", "") or (body.strip().splitlines() or [""])[0][:120],
                              "text": fields.get("description", "") + chr(10) + body,
                              **({"file": f"{folder.name}/memory/{f.name}", "source": src} if raw else {})})
        root = mem.project_root(str(repo))  # a worktree or an enclosing repo would point at another store
        store = W.store_of(repo) if root.resolve() == repo.resolve() else None
        if root.resolve() != repo.resolve():
            left_out.append((f"{repo.name}'s memgate store", f"its git repository is {root}"))
        for section, status in (("active", "active"), ("quarantine", "held"), ("archive", "retired")) if store else ():
            errs = set()
            for r in dash.folder_records(store / section, section, today, [], errs):
                if raw and r.path in errs:  # a placeholder, not the file's text: left out by name
                    left_out.append((f"{repo.name}/memgate/{section}/{r.path.name}", "couldn't be read"))
                    continue
                fields, body = front(r.text)
                if fields.get("superseded_by") and not raw:  # an earlier revision; the current one is read too
                    continue
                src = DATE.search(fields.get("source", "")) or DATE.search(fields.get("verified", ""))
                ret = fields.get("retired", "")
                items.append({"repo": repo.name, "key": r.key, "store": "memgate",
                              "status": "earlier revision" if fields.get("superseded_by") else status,
                              "date": src.group() if src else "", "retired": ret,
                              "date_basis": ("its source field" if DATE.search(fields.get("source", "")) else
                                             "its verified field" if src else "none"),
                              "retired_on": DATE.search(ret).group() if DATE.search(ret) else "",
                              "origin": fields.get("origin", ""), "kind": fields.get("kind", ""),
                              "title": (r.description if r.description.strip() and r.description != "---" else next((l.strip() for l in body.splitlines() if l.strip()), ""))[:120], "text": body,
                              **({"file": f"{section}/{r.path.name}", "source": r.text} if raw else {})})
            if raw and store / section in errs:  # a folder that couldn't be listed: its records weren't read
                left_out.append((f"{repo.name}/memgate/{section}", "couldn't be read"))
    imported = {(i["repo"], i["origin"]) for i in items if i["store"] == "memgate" and i["origin"]}
    items = [i for i in items if raw or not (i["store"] == "auto" and (i["repo"], i["key"]) in imported)]
    return items, skipped + left_out


def vectors(items):
    docs = [Counter(w for w in WORD.findall(i["text"].lower()) if w not in STOP) for i in items]
    df = Counter(w for d in docs for w in d)
    n = len(docs)
    out = []
    for d in docs:
        v = {w: (1 + math.log(c)) * math.log(n / df[w]) for w, c in d.items() if df[w] > 1}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1
        out.append({w: x / norm for w, x in v.items()})
    return out


def cosine(a, b):
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(w, 0) for w, x in a.items())


def main(workspace, out_dir, minimum=0.15, exclude=()):
    items, left_out = gather_items(workspace, exclude)
    vs = vectors(items)
    pairs = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if items[i]["repo"] != items[j]["repo"]:
                s = cosine(vs[i], vs[j])
                if s >= minimum:
                    shared = sorted(set(vs[i]) & set(vs[j]), key=lambda w: -(vs[i][w] * vs[j][w]))[:6]
                    pairs.append((round(s, 3), i, j, shared))
    parent = list(range(len(items)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for _, i, j, _ in pairs:
        parent[find(i)] = find(j)
    groups = defaultdict(list)
    for _, i, j, _ in pairs:
        groups[find(i)].extend([i, j])
    groups = [sorted(set(g), key=lambda k: items[k]["date"]) for g in groups.values()]
    groups.sort(key=lambda g: (-len({items[k]["repo"] for k in g}), -len(g)))
    os.makedirs(out_dir, exist_ok=True)
    for n, it in enumerate(items):
        it["id"] = n
        it["body"] = " ".join(it.pop("text").split())[:600]  # for the model grouping; the page ignores it
    Path(out_dir, "items.json").write_text(json.dumps(
        {"workspace": str(workspace), "min": minimum, "items": items,
         "pairs": [{"sim": s, "a": i, "b": j, "words": w} for s, i, j, w in pairs],
         "groups": groups}, ensure_ascii=False, indent=1), encoding="utf-8")
    repos = Counter(i["repo"] for i in items)
    lines = [f"# Meta-memory prototype: {workspace}", "",
             f"{len(items)} memories in {len(repos)} repositories; {len(pairs)} cross-repository pairs at "
             f"similarity >= {minimum} (shared uncommon words, not meaning); {len(groups)} groups.", "",
             "Repositories: " + ", ".join(f"{r} {c}" for r, c in repos.most_common()), "",
             "Left out: " + ("; ".join(f"{n} ({why})" for n, why in left_out) or "nothing"), ""]
    for g in groups:
        rs = sorted({items[k]["repo"] for k in g})
        words = Counter(w for s, i, j, ws in pairs if i in g for w in ws).most_common(6)
        lines += [f"## {len(rs)} repositories, {len(g)} memories: {', '.join(w for w, _ in words)}", ""]
        for k in g:
            it = items[k]
            st = it["status"] + (f" ({it['retired'][:70]})" if it.get("retired") else "")
            lines.append(f"- {it['date'] or '?'} **{it['repo']}** `{it['key']}` [{st}]: {it['title'][:110]}")
        lines.append("")
    Path(out_dir, "report.md").write_text("\n".join(lines), encoding="utf-8")
    Path(out_dir, "map.html").write_text(page(out_dir), encoding="utf-8")
    print(f"{len(items)} items, {len(repos)} repos, {len(pairs)} pairs, {len(groups)} groups -> {out_dir}")


exec(open(Path(__file__).with_name("page.py"), encoding="utf-8").read())


if __name__ == "__main__":
    a = sys.argv[1:]
    m, ex = 0.15, []
    while "--exclude" in a:
        k = a.index("--exclude"); ex.append(a[k + 1]); del a[k:k + 2]
    if "--min" in a:
        k = a.index("--min"); m = float(a[k + 1]); del a[k:k + 2]
    if len(a) != 2:
        sys.exit(__doc__)
    main(a[0], a[1], m, tuple(ex))
