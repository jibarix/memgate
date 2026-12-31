"""One repository's part of the meta-memory report, for the memory sort. Read-only.
Leaves out what dims.py left out (--drop, --skip-repo), and quotes no other repository's asks.
Usage: python -I excerpt.py OUT_DIR REPO OUT.md"""
import json, sys
from pathlib import Path
out, repo, dest = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])


HEAD = f"# Meta-memory: {repo}'s part of the workspace report"


def refuse(msg):  # an earlier extract for this repository would still be read by the sort: remove it
    if dest.is_file() and dest.read_text(encoding="utf-8", errors="replace").startswith(HEAD):
        dest.unlink()
    sys.exit(msg)


g = json.loads((out / "groups.json").read_text(encoding="utf-8"))
d = json.loads((out / "dims.json").read_text(encoding="utf-8"))
if "skipped_repos" not in d:  # written before dims.py recorded what it left out
    refuse("dims.json doesn't record which items or repositories dims.py left out (it was written by "
             "an older version). Rerun dims.py with the same --drop and --skip-repo options, then excerpt.py.")
if repo in d["skipped_repos"]:
    refuse(f"{repo} was left out of the analysis (--skip-repo), so it has no part to extract.")
drop = set(d.get("dropped", ()))
dims = {r["theme"]: r for r in d["rows"]}
mine = [i for i in g["items"] if i["repo"] == repo and i["theme"] in dims and i["uid"] not in drop]
L = [HEAD, "",
     "Read-only analysis of every memory and flagged owner message in the workspace, grouped into themes by a model.",
     "Per theme (headed by one of this repository's asks): how many repositories it appears in, whether the global rules or skills already say it (a model's",
     "judgement), and memories the owner repeated after they were saved. Evidence, not decisions.", ""]
for t in sorted({i["theme"] for i in mine}, key=lambda t: -dims[t]["repos"]):
    r = dims[t]
    here = [i for i in mine if i["theme"] == t]
    cov = r["global"].get("coverage")  # theme names and free text could carry other repositories' words
    L += [f"## {(here[0].get('ask') or 'Theme')[:80]}", f"- In {r['repos']} repositories ({r['memories']} memories, {r['messages']} messages). "
          f"Global rules/skills: {cov if cov in ('full', 'partial', 'none') else 'not rated'}.",
          f"- Here: " + "; ".join(f"{'memory ' + i['key'] if i['src'] == 'memory' else 'message ' + i['date']}: {i.get('ask')}" for i in here)]
    for x in r["repeated"]:
        if x["repo"] == repo:
            L.append(f"- Repeated after saved: memory {x['memory']} ({x['saved']}), asked again {x['asked_again']}")
    L.append("")
dest.write_text("\n".join(L), encoding="utf-8")
print(len(mine), "items,", len({i['theme'] for i in mine}), "themes ->", dest)
