"""Batched grouping (TnT-LLM style) of memories and flagged asks across a workspace's repositories.
Usage: python -I group.py OUT_DIR ASKS.json [--batch 50] [--themes 40] [--drop ID,ID] [--send HASH]
Without --send it only writes OUT_DIR/payload-group.md (what would be sent) and stops (gate.py).
Reads OUT_DIR/items.json (from meta_memory.py) and ASKS.json (from asks.py).
Phase 1 builds a capped list of themes batch by batch; phase 2 merges and reviews the whole list once;
phase 3 assigns every item to a theme (or none) and names its specific ask, batch by batch.
Each call is a bare `claude -p` on Opus: no tools, MCP servers, skills or settings files, a one-line
system prompt. Writes OUT_DIR/groups.json and OUT_DIR/calls.jsonl (every call's cost)."""
import json, random, re, subprocess, sys
sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parent))
from gate import gate
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

MODEL = "claude-opus-5-5"


def ask_model(prompt, log, label):
    import os
    if os.environ.get("MM_FAKE_MODEL"):  # tests: log the prompt, answer from a file, send nothing
        with open(os.environ["MM_FAKE_MODEL"], "a", encoding="utf-8") as f:
            f.write(json.dumps({"call": label, "prompt": prompt}) + chr(10))
        return json.loads(os.environ.get("MM_FAKE_ANSWER", "[]"))
    r = subprocess.run(["claude", "-p", "--model", MODEL, "--output-format", "json",
                        "--system-prompt", "You sort text items. Answer with the requested JSON only.",
                        "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
                        "--setting-sources", "", "--settings", '{"autoMemoryEnabled": false}'],
                       input=prompt, capture_output=True, text=True, encoding="utf-8", cwd=Path(log).parent)
    try:
        d = json.loads(r.stdout)
    except ValueError:
        raise SystemExit(f"{label}: no JSON from claude: {r.stdout[:300]} {r.stderr[:300]}")
    if isinstance(d, list):  # this CLI version prints the event list; the last "result" event holds the answer
        d = next(e for e in reversed(d) if e.get("type") == "result")
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"call": label, "cost": d.get("total_cost_usd"), "usage": d.get("usage")}) + "\n")
    text = d.get("result", "")
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    return json.loads(m.group(1) if m else text)


def line(it):
    return f'{it["uid"]} | {it["repo"]} | {it["date"]} | {it["what"]}'


INTRO = """The items are saved memories and messages the owner typed to AI coding sessions, across the
repositories (projects) of one workspace. We want the recurring asks: what the owner wants sessions to know
or do, so we can see which asks repeat across repositories and may belong in workspace-wide rules.

A theme is a family of related asks at the level of one rule section, e.g. "Browser handling (Chrome
window, tabs, which machine)", "TeX and PDF builds", "Installing and vetting packages",
"Don't re-ask what the owner already answered". Not one repository's task details; not "general behaviour"."""

BUILD = INTRO + """

Current themes (JSON; may be empty):
{themes}

New items (id | repository | date | text):
{items}

Update the theme list so it covers the recurring asks in these items and the earlier ones. Prefer adding
items to an existing theme; add a theme only for a kind of ask none covers; merge themes that overlap.
Keep at most {cap} themes and keep existing ids. Skip one-off task requests and project facts that can't recur.
Return only JSON in a ```json block: [{{"id": "t1", "name": "...", "covers": "one line: what is in, what is out"}}]"""

MERGE = INTRO + """

Theme list (JSON), built in batches, so it may hold overlaps, near-duplicates or themes too narrow to recur:
{themes}

Review the whole list once: merge overlapping themes (keep the lower id), sharpen names and "covers" lines,
drop themes that are one project's task details. At most {cap} themes.
Return only JSON in a ```json block, same shape."""

ASSIGN = INTRO + """

Themes (JSON):
{themes}

For each item, give the theme it belongs to (or null if it is a one-off request, a project fact, or fits
none) and the specific ask it makes, in at most 12 words of plain English (null if none).
Items (id | repository | date | text):
{items}

Return only JSON in a ```json block: {{"<item id>": {{"theme": "<id or null>", "ask": "<words or null>"}}, ...}} for every item."""


def main(out_dir, asks_path, batch=50, cap=40, drop=(), send=None):
    out = Path(out_dir)
    data = json.loads((out / "items.json").read_text(encoding="utf-8"))
    ws = Path(data["workspace"])
    # transcript folders are path names with every non-alphanumeric turned into "-": map back to the real folder
    real = {re.sub(r"[^A-Za-z0-9]", "-", p.name): p.name for p in ws.iterdir() if p.is_dir()}
    items = [{"uid": f"m{i['id']}", "repo": i["repo"], "date": i["date"], "src": "memory", "key": i["key"],
              "status": i["status"], "what": f'[{i["key"]}] {i["title"]} :: {i.get("body", "")[:500]}'}
             for i in data["items"]]
    for n, a in enumerate(json.loads(Path(asks_path).read_text(encoding="utf-8"))):
        items.append({"uid": f"a{n}", "repo": real.get(a["repo"], a["repo"]), "date": a["date"], "src": "ask",
                      "session": a["session"], "what": " ".join(a["text"].split())[:400]})
    unknown = sorted(set(drop) - {i["uid"] for i in items})
    if unknown:  # a typo would otherwise leave the payload unchanged and send it
        raise SystemExit(f"No such item: {', '.join(unknown)}. Nothing sent.")
    items = [i for i in items if i["uid"] not in drop]
    random.Random(7).shuffle(items)
    batches = [items[k:k + batch] for k in range(0, len(items), batch)]
    material = "\n".join(map(line, sorted(items, key=lambda i: (i["repo"], i["uid"]))))
    calls = 2 * len(batches) + 1  # build each batch, merge once, assign each batch
    tokens = (2 * len(material) + calls * (len(INTRO) + 1500) + (len(batches) + 1) * cap * 60) // 4
    gate(out, "group", "Anthropic (claude -p)", MODEL, calls,
         [("System prompt", "You sort text items. Answer with the requested JSON only."),
          ("Prompt templates (filled with the items and themes)", BUILD + "\n---\n" + MERGE + "\n---\n" + ASSIGN),
          (f"Items: {len(items)} (id | repository | date | text), each sent twice (build, assign)", material)],
         send, tokens, out / "calls.jsonl")
    log = out / "calls.jsonl"
    themes = []
    for n, b in enumerate(batches):  # phase 1: sequential, each batch sees the list so far
        themes = ask_model(BUILD.format(themes=json.dumps(themes, ensure_ascii=False), cap=cap,
                                        items="\n".join(map(line, b))), log, f"build {n + 1}/{len(batches)}")
        print(f"build {n + 1}/{len(batches)}: {len(themes)} themes", flush=True)
    themes = ask_model(MERGE.format(themes=json.dumps(themes, ensure_ascii=False), cap=cap), log, "merge")
    print(f"merge: {len(themes)} themes", flush=True)
    tj = json.dumps(themes, ensure_ascii=False)

    def assign(nb):
        n, b = nb
        return ask_model(ASSIGN.format(themes=tj, items="\n".join(map(line, b))), log, f"assign {n + 1}")
    labels = {}
    with ThreadPoolExecutor(4) as ex:  # phase 3: independent batches
        for d in ex.map(assign, enumerate(batches)):
            labels.update(d)
    ids = {t["id"] for t in themes}
    for it in items:
        lab = labels.get(it["uid"]) or {}
        it["theme"] = lab.get("theme") if lab.get("theme") in ids else None
        it["ask"] = lab.get("ask")
    (out / "groups.json").write_text(json.dumps({"themes": themes, "items": items}, ensure_ascii=False, indent=1),
                                     encoding="utf-8")
    cost = sum(json.loads(l).get("cost") or 0 for l in open(log, encoding="utf-8")) if Path(log).exists() else 0
    print(f"{len(themes)} themes; {sum(1 for i in items if i['theme'])}/{len(items)} items placed; "
          f"{len(items) - len(labels)} items missing from replies; ${cost:.2f}")


if __name__ == "__main__":
    a = sys.argv[1:]
    drop, send = set(), None
    if "--drop" in a:
        i = a.index("--drop"); drop = set(a[i + 1].split(",")); del a[i:i + 2]
    if "--send" in a:
        i = a.index("--send"); send = a[i + 1]; del a[i:i + 2]
    opts = {"--batch": 50, "--themes": 40}
    for k in opts:
        if k in a:
            i = a.index(k); opts[k] = int(a[i + 1]); del a[i:i + 2]
    if len(a) != 2:
        sys.exit(__doc__)
    main(a[0], a[1], opts["--batch"], opts["--themes"], drop, send)
