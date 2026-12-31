"""Save a meaning fingerprint for each active record (meaning.json beside the stores) for the universe
map's meaning view. Run it with the Python in embed-venv, which has fastembed. It reads the stores and
writes only that file. A record whose text hasn't changed keeps its saved fingerprint; records that are
gone are dropped."""
import argparse
import datetime as dt
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import dash  # noqa: E402
import mem  # noqa: E402
import universe  # noqa: E402


def fingerprints(texts):
    """One list of numbers per text. One text at a time: in a batch, fastembed pads every text to the
    longest one, which made granite many times slower on this machine."""
    from fastembed import TextEmbedding
    model = TextEmbedding(universe.MODEL, cache_dir=str(HERE / "embed-models"), threads=4)
    for t in texts:
        yield [round(float(x), 5) for x in next(iter(model.embed([t], batch_size=1)))]


def run(home, sessions, today, out=print):
    recs, _ = universe.records(dash.gather(home, sessions, today))
    target = Path(home) / universe.MEANING_FILE
    saved = universe.read_meaning(target) or {}
    old = saved.get("records", {}) if saved.get("model") == universe.MODEL else {}
    keep, todo = {}, []
    for r in recs:
        sha = mem.sha256(r["text"])
        entry = old.get(r["id"])
        if isinstance(entry, dict) and entry.get("sha") == sha:
            keep[r["id"]] = entry
        else:
            todo.append((r, sha))
    for n, ((r, sha), vec) in enumerate(zip(todo, fingerprints([r["text"] for r, _ in todo])), 1):
        keep[r["id"]] = {"sha": sha, "vec": vec}
        out(f"{n}/{len(todo)} {r['id']}")
    mem.atomic_write(target, json.dumps({"model": universe.MODEL, "made": dt.datetime.now().isoformat(timespec="seconds"),
                                         "records": keep}))
    out(f"{len(todo)} computed, {len(recs) - len(todo)} unchanged. Saved to {target}")
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--memgate-home", type=Path, default=mem.home())
    parser.add_argument("--claude-projects", type=Path, default=Path.home() / ".claude" / "projects")
    args = parser.parse_args(argv)
    run(args.memgate_home.absolute(), args.claude_projects, dt.date.today(), lambda s: print(s, flush=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
