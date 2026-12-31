"""The owner's typed messages in one project's Claude Code transcripts, each with its row id, full
timestamp and the agent turn it answered. Read-only, no model. Used by the unsaved-instructions step.

Which transcripts: <config>/projects/<project path, every non-alphanumeric as "-">/*.jsonl and the
folders named the same plus "-..." (sessions started in a subfolder), counted only when the first
folder a transcript records is the project or inside it (memory-sort's owner_messages.py does the
same). Left out, as there: tool results, hook and command output, automated notices, compaction
summaries, other agents' turns. A message copied into a resumed session's file is counted once, by
its row id; one with no row id or no time can't be placed or recorded as reviewed, so it is counted
apart, not read. Claude Code deletes transcripts after cleanupPeriodDays, so this reads what is left."""
import datetime as dt, glob, json, os, re
from pathlib import Path

PREV = 1500  # the end of the agent turn a message answered, as upkeep keeps it
SKIP = ("<", "Caveat:", "[Request interrupted", "This session is being continued")


def folder(root: Path) -> Path:
    cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return cfg / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(root))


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


def first_cwd(f: Path):
    """The first absolute cwd a transcript records, resolved; None if it records none."""
    with open(f, encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            if '"cwd"' not in line:
                continue
            try:
                cwd = json.loads(line).get("cwd")
            except (ValueError, AttributeError):
                continue
            if isinstance(cwd, str) and Path(cwd).is_absolute():
                return Path(cwd).resolve()
    return None


def typed_row(o):
    """The row, or a user row made from it when it holds a message the owner typed while the agent was working:
    Claude Code saves that one only as a queued_command attachment, whose origin says who sent it (a peer's
    message and a task notice are queued the same way)."""
    a = o.get("attachment") if isinstance(o, dict) and o.get("type") == "attachment" else None
    if isinstance(a, dict) and a.get("type") == "queued_command" and a.get("commandMode") == "prompt" \
            and not a.get("isMeta") and isinstance(a.get("origin"), dict) and a["origin"].get("kind") == "human":
        return {**o, "type": "user", "origin": a["origin"], "message": {"role": "user", "content": a.get("prompt")}}
    return o


def text_of(c):
    if isinstance(c, list):
        c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
    return c.strip() if isinstance(c, str) else ""


def read(root) -> dict:
    """{"messages": [{id, time, session, text, prev, file}], oldest first; "files": {path: modified (UTC
    ISO)}; "unplaced": transcripts that record no folder; "unreadable": [(path, error)]; "unidentified":
    owner messages with no row id or no time}."""
    root, base = Path(root).resolve(), folder(Path(root).resolve())
    files = [*base.glob("*.jsonl"), *base.parent.glob(glob.escape(base.name) + "-*/*.jsonl")]
    out = {"messages": [], "files": {}, "unplaced": [], "unreadable": [], "unidentified": 0}
    seen = set()
    for f in sorted(files):
        try:
            start = first_cwd(f)
            if start is None:
                out["unplaced"].append(str(f))
                continue
            if not (start == root or start.is_relative_to(root)):
                continue
            out["files"][str(f)] = dt.datetime.fromtimestamp(f.stat().st_mtime, dt.timezone.utc).isoformat(
                timespec="seconds")
            prev, kind = "", first_entrypoint(f)
            with open(f, encoding="utf-8-sig", errors="replace") as fh:
                for line in fh:
                    try:
                        o = typed_row(json.loads(line))
                        if not isinstance(o, dict) or o.get("isSidechain") or o.get("isCompactSummary") or o.get("isMeta") \
                                or str(o.get("entrypoint") or kind or "").startswith("sdk"):  # a scripted session (claude -p, the Agent SDK): not the owner typing
                            continue
                        c = text_of((o.get("message") or {}).get("content"))
                        if o.get("type") == "assistant":
                            if c:
                                prev = c[-PREV:]
                            continue
                        if o.get("type") != "user" or not c or c.startswith(SKIP):
                            continue
                        uid, t = o.get("uuid"), o.get("timestamp")
                        if not (isinstance(uid, str) and uid and isinstance(t, str) and t):
                            out["unidentified"] += 1
                            continue
                        if uid in seen:
                            continue
                        seen.add(uid)
                        out["messages"].append({"id": uid, "time": t,
                                                "session": str(o.get("sessionId", f.stem)), "text": c,
                                                "prev": prev, "file": str(f)})
                    except (ValueError, AttributeError, TypeError):
                        continue
        except OSError as e:
            out["unreadable"].append((str(f), str(e)))
    out["messages"].sort(key=lambda m: m["time"])
    return out
