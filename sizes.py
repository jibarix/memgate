"""Size limits the clients' makers publish, checked read-only. Each limit names its source.

    py -3.13 -I sizes.py PATH...   a skill folder, a SKILL.md, or an instruction file; exit 1 if any is over

Skills (https://code.claude.com/docs/en/skills, https://docs.claude.com/en/docs/agents-and-tools/agent-skills/best-practices):
name at most 64 characters, description at most 1,024, description + when_to_use at most 1,536 (cut there in
the skill listing), SKILL.md under 500 lines. Instruction files (https://code.claude.com/docs/en/memory):
CLAUDE.md under 200 lines; Codex reads at most 32 KiB of AGENTS.md by default (project_doc_max_bytes, codex-rs
config_toml.rs DEFAULT_PROJECT_DOC_MAX_BYTES), for all the AGENTS.md files it joins together. A file given on
the command line gets both checks: give it only files Claude loads (a CLAUDE.md, an AGENTS.md it imports, or an AGENTS.md with no CLAUDE.md)."""
import re, sys
from pathlib import Path

NAME_MAX, DESC_MAX, LISTING_MAX, SKILL_LINES = 64, 1024, 1536, 500
RULE_LINES, CODEX_BYTES = 200, 32 * 1024


def frontmatter(text: str) -> dict:
    """The top-level string fields of a SKILL.md's YAML frontmatter: plain, quoted, folded or literal,
    one line or several. Enough for name, description and when_to_use; not a YAML parser."""
    m = re.match(r"^---\r?\n(.*?)\r?\n---", text, re.S)
    out, key, parts = {}, None, []

    def close():
        if key is None:
            return
        v = " ".join(p.strip() for p in parts).strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1].replace("''", "'") if v[0] == "'" else v[1:-1].replace('\\"', '"')
        out[key] = v
    block = False
    for line in (m.group(1).splitlines() if m else []):
        k = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
        if k:
            close()
            key, first = k.group(1), k.group(2)
            block = first.strip().split(" #")[0].strip() in ("|", ">", "|-", ">-", "|+", ">+")
            parts = [] if block else [uncomment(first)]
        elif block and line.strip() and not line[0].isspace():  # a block scalar ends at its first unindented line
            block, key = False, close() or None
        elif key is not None and (block or not line.lstrip().startswith("#")):
            parts.append(line if block else uncomment(line))
    close()
    return out


def uncomment(v: str) -> str:
    """A YAML value without its trailing ' # comment': a plain one up to ' #', a quoted one up to its closing
    quote (a value that continues on the next line is kept whole)."""
    s = v.strip()
    q = re.match(r"""^("(?:[^"\\]|\\.)*"|'(?:[^']|'')*')(\s+#.*)?$""", s)
    if q:
        return q.group(1)
    return v if s[:1] in ("'", '"') else re.split(r"\s#", v, maxsplit=1)[0]


def skill(path) -> list:
    """Problems with one skill: a folder holding SKILL.md, or the SKILL.md itself."""
    p = Path(path)
    f = p / "SKILL.md" if p.is_dir() else p
    try:
        text = f.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as e:
        return [f"{f}: can't read ({e})"]
    fm, out = frontmatter(text), []
    name, desc, when = fm.get("name", ""), fm.get("description", ""), fm.get("when_to_use", "")
    if not desc:  # Claude Code lists the body's first nonempty line instead (skills docs)
        body = re.sub(r"^---\r?\n.*?\r?\n---\r?\n?", "", text, count=1, flags=re.S)
        desc = next((p.strip() for p in body.splitlines() if p.strip()), "")
    lines = len(text.splitlines())
    if len(name) > NAME_MAX:
        out.append(f"{f}: name {len(name)} characters, the most is {NAME_MAX}")
    if len(desc) > DESC_MAX:
        out.append(f"{f}: description {len(desc)} characters, the most is {DESC_MAX}")
    both = len(desc) + (len(when) + 1 if when else 0)
    if both > LISTING_MAX:
        out.append(f"{f}: description + when_to_use {both} characters, cut at {LISTING_MAX} in the skill listing "
                   f"by default")
    if lines >= SKILL_LINES:
        out.append(f"{f}: {lines} lines, keep SKILL.md under {SKILL_LINES}")
    return out


def rules(files, codex_files=None) -> list:
    """Problems with instruction files. `files`: files Claude loads, each under 200 lines. `codex_files`:
    the files Codex reads, together within its default 32 KiB; None means the AGENTS* files among `files`."""
    out = []
    for f in map(Path, files):
        try:
            n = len(f.read_bytes().decode("utf-8", "replace").splitlines())
        except OSError as e:
            out.append(f"{f}: can't read ({e})")
            continue
        if n >= RULE_LINES:
            out.append(f"{f}: {n} lines, the target is under {RULE_LINES}")
    if codex_files is None:
        codex_files = [f for f in map(Path, files) if f.name.upper().startswith("AGENTS")]
    total = 0
    for f in map(Path, codex_files):
        try:
            total += f.stat().st_size
        except OSError as e:
            out.append(f"{f}: can't read ({e}), so Codex's total is incomplete")
    if total > CODEX_BYTES:
        out.append(f"AGENTS.md files together: {total} bytes, Codex reads the first {CODEX_BYTES} by default "
                   f"(project_doc_max_bytes)")
    return out


def check(paths) -> list:
    out = []
    for p in map(Path, paths):
        if p.is_dir() or p.name == "SKILL.md":
            out += skill(p)
        else:
            out += rules([p])
    return out


if __name__ == "__main__":
    problems = check(sys.argv[1:])
    print("\n".join(problems) if problems else "sizes ok")
    sys.exit(1 if problems else 0)
