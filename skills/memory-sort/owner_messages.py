"""Every message the owner typed in one project's past Claude Code sessions, oldest first. Read-only.
Usage: python -I owner_messages.py PROJECT_DIR OUT.md
Reads ~/.claude/projects/<PROJECT_DIR with every non-alphanumeric as "-">/*.jsonl, and the folders
named the same plus "-..." (sessions started in a subfolder live there). A sibling folder can share
these names, so a transcript counts only if the first folder it records is PROJECT_DIR or inside it;
one that records none is left out and listed. Skips tool results, command output, automated notices
and compaction summaries. Writes one numbered entry per message:
u<N> | date | session | text. Claude Code keeps sessions only as long as cleanupPeriodDays."""
import glob, json, os, re, sys
from pathlib import Path


def first_entrypoint(f) -> str:
    """The first entrypoint a transcript records ("cli", "sdk-cli", ...), or "": a session's earlier rows may
    carry none, so a row is judged by this, read before any row is."""
    with open(f, encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            if '"entrypoint"' in line:
                try:
                    e = json.loads(line).get("entrypoint")
                except (ValueError, AttributeError):
                    continue
                if e:
                    return str(e)
    return ""


def typed_row(o):
    """The row, or a user row made from it when it holds a message the owner typed while the agent was working:
    Claude Code saves that one only as a queued_command attachment, whose origin says who sent it (a peer's
    message and a task notice are queued the same way)."""
    a = o.get("attachment") if isinstance(o, dict) and o.get("type") == "attachment" else None
    if isinstance(a, dict) and a.get("type") == "queued_command" and a.get("commandMode") == "prompt" \
            and not a.get("isMeta") and isinstance(a.get("origin"), dict) and a["origin"].get("kind") == "human":
        return {**o, "type": "user", "origin": a["origin"], "message": {"role": "user", "content": a.get("prompt")}}
    return o


def messages(project_dir):
    root = Path(project_dir).resolve()
    folder = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(root))
    out, unknown = [], []
    for f in [*folder.glob("*.jsonl"), *folder.parent.glob(glob.escape(folder.name) + "-*/*.jsonl")]:
        start = first_cwd(f)  # where the session started decides whose it is, not a later cd
        if start is None:
            unknown.append(f)
            continue
        if not (start == root or start.is_relative_to(root)):
            continue
        kind = first_entrypoint(f)
        for line in open(f, encoding="utf-8-sig", errors="replace"):
            if '"user"' not in line and '"queued_command"' not in line:
                continue
            try:
                o = typed_row(json.loads(line))
            except ValueError:
                continue
            if not isinstance(o, dict) or o.get("type") != "user" or o.get("isMeta") or o.get("isCompactSummary") or o.get("isSidechain") \
                    or str(o.get("entrypoint") or kind or "").startswith("sdk"):  # a scripted session (claude -p, the Agent SDK): not the owner typing
                continue
            m = o.get("message")
            c = m.get("content") if isinstance(m, dict) else None
            if isinstance(c, list):
                c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
            if not isinstance(c, str):
                continue
            c = c.strip()
            if not c or c.startswith(("<", "Caveat:", "[Request interrupted", "This session is being continued")):
                continue
            out.append((o.get("timestamp", ""), f.stem[:8], c))
    return sorted(out), unknown


def first_cwd(f):
    """The first absolute cwd recorded in a transcript, resolved; None if it records none."""
    for line in open(f, encoding="utf-8-sig", errors="replace"):
        if '"cwd"' not in line:
            continue
        try:
            cwd = json.loads(line).get("cwd")
        except (ValueError, AttributeError):
            continue
        if isinstance(cwd, str) and Path(cwd).is_absolute():
            return Path(cwd).resolve()
    return None


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    ms, unknown = messages(sys.argv[1])
    lines = [f"# Owner messages: {sys.argv[1]} ({len(ms)})", ""]
    for n, (ts, sess, text) in enumerate(ms, 1):
        lines += [f"u{n} | {ts[:10]} | {sess} | " + text.replace("\n", "\n    "), ""]
    Path(sys.argv[2]).write_text("\n".join(lines), encoding="utf-8")
    print(f"{len(ms)} messages, {sum(len(t) for *_, t in ms) // 4} tokens about -> {sys.argv[2]}")
    for f in unknown:
        print(f"left out {f.parent.name}/{f.name}: it records no folder, so whose session it is can't be told")
