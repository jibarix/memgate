"""Suggestion cards for wider rules: one card per theme seen in more than one repository and not fully
covered by the global rules. Each card lists the separate asks under the theme (one line each, with
where and when it was said), what the current rules already cover, what the coverage check found
missing, and which repositories' own files cover it. Reads groups.json and dims.json; writes
suggestions.md. No model calls; changes no rule file: the owner picks a sentence and where it goes.
Usage: python -I suggest.py OUT_DIR"""
import json, sys
from collections import defaultdict
from pathlib import Path

REACH = ("Where it could go (your choice; the wider-rules skill writes only the lines you answer yes to): "
         "only the repositories listed, "
         "the whole workspace's rules, a skill (if it's a procedure for one kind of task), every "
         "workspace (account-wide rules, loaded by every project), or nowhere (dismiss).")


def main(out):
    out = Path(out)
    g = json.loads((out / "groups.json").read_text(encoding="utf-8"))
    d = json.loads((out / "dims.json").read_text(encoding="utf-8"))
    if "skipped_repos" not in d:  # written before dims.py recorded what it left out
        sys.exit("dims.json doesn't record which items or repositories dims.py left out (it was written by "
                 "an older version). Rerun dims.py with the same --drop and --skip-repo options, then suggest.py.")
    rows, drop, skip = d["rows"], set(d.get("dropped", ())), set(d.get("skipped_repos", ()))
    by_theme = defaultdict(list)
    for it in g["items"]:  # leave out what dims.py left out, so a card's asks match its counts
        if it.get("theme") and it["uid"] not in drop and it["repo"] not in skip:
            by_theme[it["theme"]].append(it)
    cards = [r for r in rows if r["repos"] > 1]  # "full" is judged on a sample, so it doesn't hide a card
    L = ["# Suggested wider rules", "",
         f"{len(cards)} themes appear in more than one repository. Coverage by the global rules was judged on "
         "each theme's first 8 asks only; a card says how many that was. "
         "A theme is a family of asks, not a rule: pick the sentence you agree with, word it, and "
         "choose its reach. Each ask below is a model's one-line summary of the original; the original "
         "date and repository are shown so you can open it. Coverage was judged by a model on the files "
         "named in the report and may miss imported files.", ""]
    for n, r in enumerate(cards, 1):
        asks = defaultdict(list)
        for it in by_theme[r["theme"]]:
            asks[(it.get("ask") or it["what"][:120]).strip()].append(it)
        cov = sorted(k for k, v in r["local"].items() if v in ("full", "partial"))
        its = by_theme[r["theme"]]  # dims.py's sample(): the first 8 items, those with an ask
        shown, total = sum(1 for i in its[:8] if i.get("ask")), sum(1 for i in its if i.get("ask"))
        L += [f'## {n}. {r["name"]}', "",
              f'{r["repos"]} repositories; {r["memories"]} memories, {r["messages"]} messages. '
              f'Global rules: {r["global"].get("coverage", "not checked")} (judged on {shown} of {total} asks).', ""]
        if r["global"].get("where"):
            L.append(f'- Already said: {r["global"]["where"]}')
        if r["global"].get("missing"):
            L.append(f'- Not said: {r["global"]["missing"]}')
        L.append(f'- Repository files covering it: {", ".join(f"{k} ({r["local"][k]})" for k in cov) or "none"}')
        L += ["", "Asks (most repeated first):", ""]
        for ask, its in sorted(asks.items(), key=lambda kv: (-len({i["repo"] for i in kv[1]}), -len(kv[1]))):
            where = ", ".join(sorted({f'{i["repo"]} {i["date"]} ({"memory " + i.get("key", "") if i["src"] == "memory" else "message"})'
                                      for i in its}))
            L.append(f"- {ask} [{where}]")
        if r.get("repeated"):
            L += ["", f'Model-matched pairs here: {len(r["repeated"])} (see dims.md).']
        L += ["", REACH, ""]
    (out / "suggestions.md").write_text(chr(10).join(L), encoding="utf-8")
    print(f"{len(cards)} cards -> {out / 'suggestions.md'}")


if __name__ == "__main__":
    main(sys.argv[1])
