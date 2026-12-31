"""Check a memory-cleanup ledger before the owner sees it: every memory has a row, and every row
went somewhere. Usage:
  python -I check_ledger.py LEDGER.md DRAFTS_DIR MEMORIES
MEMORIES: the old auto-memory folder (its *.md files except MEMORY.md), or a text file with one
memory name per line. Ledger rows, in tables headed | id | memory | line | instruction | decision | ...:
| id | memory | line | instruction | decision | reason | destination |
decision: KEEP, FILE <path> or RETIRE. destination: draft path:line (relative to DRAFTS_DIR)
for KEEP and FILE, the citation for RETIRE. A "|" inside a cell is written \\|.
Prints each problem; exit 1 if any. It checks bookkeeping only, not whether a decision is right.
"""
import os, re, sys

def names(path):
    if os.path.isdir(path):
        return {f[:-3] for f in os.listdir(path) if f.endswith(".md") and f != "MEMORY.md"}
    return {l.strip().removesuffix(".md") for l in open(path, encoding="utf-8") if l.strip()}

def split(line):
    s = line.strip()[1:]  # one outer "|" each side, so an empty cell stays a cell
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip() for c in re.split(r"(?<!\\)\|", s)]

HEADER = ["id", "memory", "line", "instruction", "decision"]

def rows(path, problems, text=None):
    """Rows of the ledger tables: each starts at a header | id | memory | line | instruction | decision |
    ... and runs to the first line that isn't a table line. Other tables (the map) are left alone,
    but a row outside a ledger table whose fifth cell starts with the word KEEP, RETIRE or FILE, in
    capitals, is reported (a blank line ends a table), and so is such a row without its leading "|".
    Fenced code blocks (``` or ~~~, closed by the same mark at least as long) are skipped. With text, reads
    that instead of the file at path (memgate's optimize.py reads its ledgers with this function)."""
    out, block = [], []
    sep = lambda cells: all(set(c) <= set("-: ") for c in cells)
    decides = lambda cells: len(cells) >= 5 and cells[4].split()[:1] in (["KEEP"], ["FILE"], ["RETIRE"])

    def flush():
        ledger = False
        for n, cells in block:
            if [c.lower() for c in cells[:5]] == HEADER:
                ledger = True
                continue
            if ledger:
                if sep(cells):
                    continue
                if len(cells) != 7:  # can't be read: say so rather than skip it
                    problems.append(f"{path}:{n}: {len(cells)} cells, not 7 (a missing cell, or a \"|\" inside "
                                    f"one: write it as \\|)")
                    continue
                out.append((n, cells))
                continue
            if decides(cells):
                problems.append(f"{path}:{n}: a row with a decision outside a ledger table (a blank line "
                                f"or text ends a table; put the row back under its header)")
        block.clear()

    fence = ""  # the mark that opened the current fenced block
    with open(path, encoding="utf-8") if text is None else open(os.devnull) as f:
        for n, line in enumerate(f if text is None else text.splitlines(True), 1):
            m = re.match(r" {0,3}(`{3,}|~{3,})(.*)", line)  # 4 spaces in: an indented code sample, not a fence
            if fence:
                if m and m[1][0] == fence[0] and len(m[1]) >= len(fence) and not m[2].strip():
                    fence = ""
            elif m:
                fence = m[1]
                flush()
            elif line.lstrip().startswith("|"):
                block.append((n, split(line)))
            else:
                flush()
                if "|" in line and decides(split("|" + line)):
                    problems.append(f"{path}:{n}: a row with a decision but no leading \"|\" (start the "
                                    f"row with \"|\" so it is read)")
    flush()
    return out

def inside(drafts, p):
    root = os.path.realpath(drafts)
    try:
        return os.path.commonpath([root, os.path.realpath(os.path.join(drafts, p))]) == root
    except ValueError:  # another drive
        return False

def same_file(declared, p):
    # a nested draft may be kept flat in DRAFTS_DIR, "/" written as "__"
    a, b = (x.strip("`").replace("\\", "/").replace("__", "/").removeprefix("./") for x in (declared, p))
    return os.path.normcase(a) == os.path.normcase(b)  # case counts where the file system says it does

def main(ledger, drafts, memories):
    problems, seen = [], set()
    rs = rows(ledger, problems)
    ids = [c[0] for _, c in rs]
    for rid in sorted({i for i in ids if ids.count(i) > 1}):
        problems.append(f"{ledger}: id {rid!r} is used by {ids.count(rid)} rows; give each row its own id")
    for n, (rid, mem, _line, _words, decision, reason, dest) in rs:
        seen.add(mem.strip("`").removesuffix(".md"))
        where, d = f"{ledger}:{n} ({rid})", decision.upper()
        if d.startswith(("KEEP", "FILE")):
            hits = re.findall(r"([^\s;,`]+):(\d+)", dest)
            if not hits:
                problems.append(f"{where}: {decision} but no draft path:line in destination")
            declared = decision[4:].strip() if d.startswith("FILE") else ""
            if declared and hits and not any(same_file(declared, p) for p, _ in hits):
                problems.append(f"{where}: FILE {declared} but the destination names another file")
            for p, ln in hits:
                f = os.path.join(drafts, p)
                if not inside(drafts, p) or not os.path.isfile(f):
                    problems.append(f"{where}: destination {p} is not a draft")
                    continue
                with open(f, encoding="utf-8") as fh:
                    if not 1 <= int(ln) <= sum(1 for _ in fh):
                        problems.append(f"{where}: {p} has no line {ln}")
        elif d.startswith("RETIRE"):
            if not reason or not dest:
                problems.append(f"{where}: RETIRE without a reason and citation")
        else:
            problems.append(f"{where}: unknown decision {decision!r}")
    for m in sorted(names(memories) - seen):
        problems.append(f"memory {m}: no row in the ledger")
    for p in problems:
        print(p)
    print(f"{'FAIL' if problems else 'OK'}: {len(rs)} rows, {len(seen)} memories in the ledger, "
          f"{len(problems)} problems")
    return 1 if problems else 0

if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    sys.exit(main(*sys.argv[1:]))
