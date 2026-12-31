"""Two more dimensions for the themes from group.py. Read-only.
Usage: python -I dims.py OUT_DIR [--drop ID,ID] [--skip-repo REPO,REPO] [--send HASH]
Without --send it only writes OUT_DIR/payload-dims.md, every prompt in full, and stops (gate.py).
1. Coverage: is each theme's ask already written where sessions load it? One call checks every theme against
   the global rules and the skill descriptions; one call per repository checks that repository's themes
   against its own CLAUDE.md / AGENTS.md.
2. Repeated after saved: a message in a theme, in a repository, dated after a memory in the same theme and
   repository was saved and not yet retired. Candidates come from dates; one call confirms which pairs make
   the same specific ask.
Writes OUT_DIR/dims.json and OUT_DIR/dims.md; appends call costs to OUT_DIR/calls-dims.jsonl."""
import json, os, re, sys
from collections import defaultdict
from pathlib import Path

exec(open(Path(__file__).with_name("group.py"), encoding="utf-8").read().split("def line(it):")[0])  # ask_model

CONFIG = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")  # global rules and skills


def skill_lines():
    out = []
    for f in sorted((CONFIG / "skills").rglob("SKILL.md")):
        t = f.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"^description:\s*(.+)$", t, re.M)
        out.append(f"- {f.parent.name}: {m.group(1).strip() if m else '(no description)'}")
    return "\n".join(out)


def repo_rules(repo_dir):
    parts = []
    for name in ("CLAUDE.md", "AGENTS.md", ".claude/CLAUDE.md"):
        f = repo_dir / name
        if f.is_file():
            t = f.read_text(encoding="utf-8", errors="replace")
            if t.strip() not in ("@AGENTS.md", ""):
                parts.append(f"### {name}\n{t[:15000]}")
    return "\n\n".join(parts)


GLOBAL = """Below are a user's global rules (loaded in every AI coding session) and the descriptions of their
skills (loaded when a task matches). Then a list of themes: recurring asks the user made across projects,
each with sample asks.

For each theme, say whether the global rules or a skill already carry the ask itself (its instruction,
condition or next step, not just the topic). "full": the samples' asks are all said; "partial": some are;
"none": none. Cite the line or skill briefly.

## Global rules
{rules}

## Skills
{skills}

## Themes
{themes}

Return only JSON in a ```json block: {{"<theme id>": {{"coverage": "full|partial|none", "where": "...", "missing": "the asks not covered, briefly, or null"}}}}"""

REPO = """Below are one project's instruction files (loaded in every AI coding session in that project), then
the themes of recurring asks the user made in that project, with that project's sample asks.

For each theme, say whether these files carry the ask itself (not just the topic): "full", "partial" or
"none", citing the line briefly.

## Instruction files of {repo}
{rules}

## Themes in {repo}
{themes}

Return only JSON in a ```json block: {{"<theme id>": {{"coverage": "full|partial|none", "where": "...", "missing": "... or null"}}}}"""

SAME = """Each pair is a saved memory and a later message from the user in the same project and theme.
Say whether the message asks again for the same specific thing the memory already said (the user had to
repeat it), not just something on the same topic.

{pairs}

Return only JSON in a ```json block: {{"<pair id>": {{"same": true|false, "why": "a few words"}}}}"""


def main(out_dir, ask=None, drop=(), skip=(), dry=False, before_write=None):
    ask = ask or ask_model
    out = Path(out_dir)
    base = json.loads((out / "items.json").read_text(encoding="utf-8"))
    g = json.loads((out / "groups.json").read_text(encoding="utf-8"))
    ws = Path(base["workspace"])
    mem = {f"m{i['id']}": i for i in base["items"]}
    themes = {t["id"]: t for t in g["themes"]}
    unknown = sorted(set(drop) - {i["uid"] for i in g["items"]}) + sorted(set(skip) - {i["repo"] for i in g["items"]})
    if unknown:  # a typo would otherwise leave the payload unchanged and send it
        raise SystemExit(f"No such item or repository: {', '.join(unknown)}. Nothing sent.")
    items = [i for i in g["items"] if i["theme"] and i["uid"] not in drop and i["repo"] not in skip]
    log = out / "calls-dims.jsonl"

    def sample(its, n=8):
        return "; ".join(f'{i["uid"]} {i["ask"]}' for i in its[:n] if i.get("ask"))

    by_theme = defaultdict(list)
    for i in items:
        by_theme[i["theme"]].append(i)

    # 1a. global coverage, one call
    tl = "\n".join(f'{t}: {themes[t]["name"]} ({themes[t]["covers"]}). Samples: {sample(v)}'
                   for t, v in by_theme.items())
    glob = ask(GLOBAL.format(rules=(CONFIG / "CLAUDE.md").read_text(encoding="utf-8", errors="replace") if (CONFIG / "CLAUDE.md").is_file() else "(none)",
                                   skills=skill_lines(), themes=tl), log, "coverage global")
    print("global coverage done", flush=True) if not dry else None

    # 1b. repository coverage, one call per repository that has its own instruction files
    by_repo = defaultdict(lambda: defaultdict(list))
    for i in items:
        by_repo[i["repo"]][i["theme"]].append(i)
    local = {}
    for repo, ts in sorted(by_repo.items()):
        rules = repo_rules(ws / repo) if (ws / repo).is_dir() else ""
        if not rules or repo in skip:
            local[repo] = None
            continue
        tl = "\n".join(f'{t}: {themes[t]["name"]}. Samples here: {sample(v)}' for t, v in ts.items())
        local[repo] = ask(REPO.format(repo=repo, rules=rules, themes=tl), log, f"coverage {repo}")
        print(f"coverage {repo} done", flush=True) if not dry else None

    # 2. repeated after saved: date candidates, then one confirming call
    cands = []
    for repo, ts in by_repo.items():
        for t, its in ts.items():
            mems = [i for i in its if i["src"] == "memory" and mem[i["uid"]]["date"]]
            for a in (i for i in its if i["src"] == "ask"):
                for m in mems:
                    r = mem[m["uid"]]
                    if r["date"] < a["date"] and not (r.get("retired_on") and r["retired_on"] <= a["date"]):
                        cands.append((m, a))
    pl = "\n".join(f'p{n}: memory {c[0]["uid"]} [{c[0]["repo"]}, saved {mem[c[0]["uid"]]["date"]}] {c[0]["what"][:300]}\n'
                   f'    message {c[1]["uid"]} [{c[1]["date"]}] {c[1]["what"][:300]}' for n, c in enumerate(cands))
    same = ask(SAME.format(pairs=pl), log, "repeated") if cands else {}
    if dry:
        return
    repeated = [{"theme": m["theme"], "repo": m["repo"], "memory": mem[m["uid"]]["key"],
                 "saved": mem[m["uid"]]["date"], "asked_again": a["date"], "message": a["what"][:300],
                 "date_basis": mem[m["uid"]].get("date_basis", "not recorded"), "session": a.get("session", ""),
                 "why": same.get(f"p{n}", {}).get("why")}
                for n, (m, a) in enumerate(cands) if same.get(f"p{n}", {}).get("same")]

    rows = []
    for t, its in by_theme.items():
        repos = sorted({i["repo"] for i in its})
        loc = {r: (local.get(r) or {}).get(t, {}).get("coverage", "no file" if local.get(r) is None else "none")
               for r in repos}
        rows.append({"theme": t, "name": themes[t]["name"], "repos": len(repos),
                     "memories": sum(i["src"] == "memory" for i in its), "messages": sum(i["src"] == "ask" for i in its),
                     "global": glob.get(t, {}), "local": loc,
                     "repeated": [x for x in repeated if x["theme"] == t]})
    rows.sort(key=lambda r: (-r["repos"], -(r["memories"] + r["messages"])))
    if before_write:
        before_write()
    (out / "dims.json").write_text(json.dumps({"rows": rows, "candidates": len(cands), "dropped": sorted(drop), "skipped_repos": sorted(skip)}, ensure_ascii=False, indent=1),
                                   encoding="utf-8")
    L = ["# Coverage and repeated asks by theme", "",
         f"Global coverage: global rules (~/.claude/CLAUDE.md) and skill descriptions. Repository coverage: each "
         f"repository's CLAUDE.md / AGENTS.md. Model-matched pairs: {len(repeated)} of {len(cands)} date "
         f"candidates (same repository and theme only; global-rule dates not checked).", "",
         "| Theme | Repos | Mem | Msg | Global | Repositories covering it | Repeated after saved |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        cov = [k for k, v in r["local"].items() if v in ("full", "partial")]
        L.append(f'| {r["name"]} | {r["repos"]} | {r["memories"]} | {r["messages"]} | {r["global"].get("coverage", "?")} | '
                 f'{len(cov)}/{r["repos"]} | {len(r["repeated"])} |')
    L += ["", "## Not covered globally, or only partly", ""]
    for r in rows:
        if r["global"].get("coverage") != "full" and r["repos"] > 1:
            L.append(f'- **{r["name"]}** ({r["repos"]} repositories): {r["global"].get("coverage")}; missing: '
                     f'{r["global"].get("missing")}')
    L += ["", "## Model-matched pairs: a memory and a later message making the same ask", "",
          "A model judged each pair to ask the same thing. The memory's date comes from the basis shown; nothing here "
          "shows the earlier session had the memory loaded or ignored it, and a message can quote someone else.", ""]
    for x in repeated:
        L.append(f'- {x["repo"]} `{x["memory"]}` (dated {x["saved"]}, from {x["date_basis"]}); message of '
                 f'{x["asked_again"]}, session {x["session"]}: "{x["message"]}" (model: {x["why"]})')
    (out / "dims.md").write_text("\n".join(L), encoding="utf-8")
    cost = sum(json.loads(l).get("cost") or 0 for l in open(log, encoding="utf-8")) if Path(log).exists() else 0
    print(f"{len(rows)} themes; {len(repeated)}/{len(cands)} repeated; ${cost:.2f}")


def run(out_dir, drop=(), skip=(), send=None):
    """Collect every prompt first (none depends on an earlier answer), show them, then send."""
    prompts = []
    main(out_dir, lambda prompt, log, label: prompts.append((label, prompt)) or {}, drop, skip, dry=True)
    gate(out_dir, "dims", "Anthropic (claude -p)", MODEL, len(prompts),
         [("System prompt", "You sort text items. Answer with the requested JSON only.")] +
         [(f"Call: {label} (full prompt)", prompt) for label, prompt in prompts],
         send, sum(len(q) for _, q in prompts) // 4, Path(out_dir) / "calls-dims.jsonl")
    shown = iter(prompts)

    def approved(prompt, log, label):  # send the shown text; a file read again may have changed
        _, text = next(shown, (None, None))
        if prompt != text:
            raise SystemExit(f"Refused: the '{label}' prompt changed after it was shown (a file it reads "
                             "changed). Calls before it were sent as shown; rerun to see the new payload.")
        return ask_model(text, log, label)

    def all_sent():  # a shown call that was never made would leave its coverage out of the report
        if next(shown, None) is not None:
            raise SystemExit("Refused: fewer calls were made than the payload showed (a file they read changed). "
                             "The report was not written; rerun to see the new payload.")
    main(out_dir, approved, drop, skip, before_write=all_sent)


if __name__ == "__main__":
    a = sys.argv[1:]
    opt = {"--drop": "", "--skip-repo": "", "--send": ""}
    for k in opt:
        if k in a:
            i = a.index(k); opt[k] = a[i + 1]; del a[i:i + 2]
    if len(a) != 1:
        sys.exit(__doc__)
    run(a[0], set(filter(None, opt["--drop"].split(","))), set(filter(None, opt["--skip-repo"].split(","))),
        opt["--send"] or None)
