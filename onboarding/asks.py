"""Owner-typed messages from a workspace's transcripts, and the ones with memory signals. Read-only.
Usage: python -I asks.py WORKSPACE OUT.json [--exclude REPO ...]"""
import json, re, sys
from pathlib import Path
SIG = re.compile(r"you should know|we (have|'ve) (gone|been) through|i (already )?(told|asked|said)|why (are|did|didn't|don't|would) you|"
                 r"every time|always|never|from now on|remember|i asked you|again\?|insane|stop doing|don't ever", re.I)
sys.path.insert(0, str(Path(__file__).parent))
import workspace as W
from messages import first_entrypoint, typed_row  # noqa: E402
args = sys.argv[1:]; exclude = []
while "--exclude" in args:
    k = args.index("--exclude"); exclude.append(args[k + 1]); del args[k:k + 2]
repos, skipped = W.repositories(args[0], exclude)
_, left_out, _, placed = W.session_folders(args[0], repos)  # each transcript placed by its first recorded cwd
out, n, nbytes, files, raw = [], 0, 0, 0, 0
for f, repo in sorted(placed.items(), key=lambda x: (repos.index(x[1]), str(x[0]))):
    try:
        size, kind, lines = f.stat().st_size, first_entrypoint(f), open(f, encoding="utf-8-sig", errors="replace")
    except W.dash.READ_ERRORS:
        left_out.append((f"{f.parent.name}/{f.name}", "couldn't be read"))
        continue
    files += 1; raw += size
    for line in lines:
        if '"type":"user"' not in line and '"type": "user"' not in line and '"queued_command"' not in line:
            continue
        try:
            o = typed_row(json.loads(line))
        except ValueError:
            continue
        if not isinstance(o, dict) or o.get("isMeta") or o.get("isCompactSummary") or o.get("isSidechain") or o.get("type") != "user" \
                or str(o.get("entrypoint") or kind or "").startswith("sdk"):  # a scripted session (claude -p, the Agent SDK): not the owner typing
            continue
        m = o.get("message"); c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list):
            c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
        if not isinstance(c, str) or not c.strip() or c.lstrip().startswith(("<", "Caveat:", "[Request interrupted")):
            continue
        n += 1; nbytes += len(c.encode())
        if SIG.search(c):
            out.append({"repo": repo.name, "date": o.get("timestamp", "")[:10],
                        "session": f.stem, "text": c[:1500]})
Path(args[1]).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
fb = sum(len(x["text"].encode()) for x in out)
print(f"{files} transcripts, {raw/1e6:.0f} MB; {n} owner messages, {nbytes/1e6:.2f} MB; "
      f"{len(out)} with a memory signal, {fb/1e3:.0f} KB (~{fb/4/1e3:.0f}k tokens)")
print("left out: " + ("; ".join(f"{n} ({why})" for n, why in skipped + left_out) or "nothing"))
