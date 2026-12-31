"""Fix 2: before any model call, show what leaves the machine, and send only that.
gate() writes OUT/payload-STEP.md: the provider, model, number of calls, an estimate, and every piece of
the user's material the calls will carry, verbatim. Without --send it stops there. With --send HASH it
proceeds only if the payload it would send now hashes to HASH (what was reviewed); otherwise it refuses.
Later calls also carry what the model returned earlier (theme names and one-line asks), derived from
this material; that text can't be shown before the first call."""
import hashlib, json, sys
from pathlib import Path


def past_cost(log):
    """Calls and dollars in this step's last call log, if any (input and output tokens both cost)."""
    if not Path(log).exists():
        return None
    costs = [json.loads(l).get("cost") or 0 for l in open(log, encoding="utf-8") if l.strip()]
    return (len(costs), sum(costs)) if costs else None


def gate(out, step, provider, model, calls, sections, send, tokens_out, log):
    """sections: [(title, text)] of the user's material. tokens_out: estimated input tokens, all calls."""
    head = [f"# What {step} sends", "",
            f"Provider: {provider}. Model: {model}. Calls: {calls}.",
            "Every call goes out with no tools, no MCP servers, no skills and no settings files.",
            "Later calls also carry the model's own earlier answers (theme names, one-line asks), derived from this.", ""]
    body = []
    for title, text in sections:
        body += [f"## {title}", "", text, ""]
    text = "\n".join(head + body)
    h = hashlib.sha256("\n".join(body).encode("utf-8")).hexdigest()[:16]
    p = Path(out) / f"payload-{step}.md"
    p.write_text(text + f"\nPayload hash: {h}\n", encoding="utf-8")
    if send == h:
        return
    last = past_cost(log)
    est = (f"about ${last[1] / last[0] * calls:.2f}: the last run of this step here cost ${last[1]:.2f} for {last[0]} calls"
           if last else "no earlier run of this step here to estimate cost from")
    print(f"{step}: {calls} calls to {provider} {model} ({est}).\n"
          f"Everything of yours it sends is in {p} ({sum(len(t) for _, t in sections):,} characters).\n"
          f"To leave items out: --drop ID,ID (ids are the first field of each line).")
    if send:
        sys.exit(f"Refused: the payload changed since it was reviewed (now {h}, reviewed {send}). Read {p} again.")
    sys.exit(f"Nothing sent. After reading it, rerun with: --send {h}")
