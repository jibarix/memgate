"""Memory map: how each memgate record links to the conversations and files it came from. Read-only:
it reads the stores and the old auto-memory files, lists which transcripts still exist (without
opening them), and writes one HTML page."""
import base64
import datetime as dt
import hashlib
import json
import os
import re
from pathlib import Path

import mem

SESSION_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ORIGIN_RE = re.compile(r"\w[\w. -]*")


network_path, remote = mem.network_path, mem.remote  # one home: mem.py, which also checks record sources


def folder_name(project):
    """Claude Code's folder name for a project's sessions: every character but a letter or digit is '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(project))


def day(stamp):
    return dt.datetime.fromtimestamp(stamp).date().isoformat()


def read_origin(auto, errors):
    """The status, detail and metadata of the auto-memory file a record was imported from. A file on
    another machine, or itself a link, is not opened: a link could lead anywhere."""
    try:
        if remote(auto):
            return "not checked", f"{auto}: not opened, it is on another machine.", {}
        if os.path.islink(auto) or os.path.isjunction(auto):
            return "not checked", f"{auto}: not opened, it is a link.", {}
        if not os.path.lexists(auto):
            return "missing", f"{auto}: this file no longer exists.", {}
        if not auto.is_file():
            return "not checked", f"{auto}: not opened, it is not a regular file.", {}
        return "", str(auto), mem.parse(auto.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, ValueError, mem.Refused):
        errors.add(auto)
        return "unreadable", f"{auto}: could not be read.", {}


def build(projects, claude_projects, errors=None):
    """Nodes and edges for every memgate project with records. Where a link can't be traced, the record
    points to an 'unknown' node rather than a guess."""
    errors = set() if errors is None else errors
    claude_projects = Path(claude_projects)
    on_disk, complete = {}, True
    try:
        folders = list(os.scandir(claude_projects))
    except OSError:
        errors.add(claude_projects)
        folders, complete = [], False
    for entry in folders:
        try:
            if not entry.is_dir():
                continue
            for f in os.scandir(entry.path):
                stem, ext = os.path.splitext(f.name)
                if ext == ".jsonl" and SESSION_RE.fullmatch(stem):
                    on_disk[stem] = Path(f.path)
        except OSError:
            errors.add(Path(entry.path))
            complete = False
    out = []
    for p in projects:
        records = [r for r in (*p.active, *p.waiting, *p.held)]
        if not records or not p.path.is_absolute():
            continue
        nodes, edges = {}, set()

        def node(nid, **fields):
            nodes.setdefault(nid, {"id": nid, **fields})
            return nid

        def unknown():
            return node("u:", type="conversation", status="unknown", label="unknown",
                        detail="No conversation could be traced for what links here.")

        def conversation(sid, date=""):
            if sid in on_disk:
                try:
                    date = day(on_disk[sid].stat().st_mtime)
                except OSError:
                    pass
                return node("c:" + sid, type="conversation", status="on disk", label=sid[:8],
                            date=date, detail=str(on_disk[sid]))
            if not complete:
                return node("c:" + sid, type="conversation", status="not checked", label=sid[:8], date=date,
                            detail=f"Conversation {sid}: not found, but some session folders could not be read.")
            return node("c:" + sid, type="conversation", status="gone", label=sid[:8], date=date,
                        detail=f"Conversation {sid}: its transcript no longer exists.")

        memory = claude_projects / folder_name(p.path) / "memory"
        record_ids, trails = [], {}
        for store in {Path(r.path).parent.parent for r in records}:
            try:
                trails[store] = mem.audit(store)
            except OSError:
                errors.add(store)
                trails[store] = {"rows": [], "writes": {}}
        for r in records:
            try:
                fields = mem.parse(r.text)
            except mem.Refused:
                fields = {}
            held = "held" if r in p.held or r in p.waiting else ""
            place, name = Path(r.path).parent.name, Path(r.path).stem  # each file is its own node
            rid = node("r:" + name if place == "active" else f"r:{place}/{name}", type="record", label=r.key,
                       kind=fields.get("kind", ""), valid=fields.get("valid", ""), source=fields.get("source", ""),
                       held=held, statement=fields.get("statement", ""), detail=str(r.path))
            record_ids.append(rid)
            store, rel = Path(r.path).parent.parent, f"{place}/{Path(r.path).name}"
            state = {x[0]: x for x in trails[store]["rows"]}.get(rel)
            if state:
                nodes[rid]["trail"] = dict(mem.AUDIT_STATES).get(state[1], state[1]) + (
                    f" ({state[2]})" if state[2] else "") + (f"; transcript {state[3]}" if state[3] else "")
            entry, calls = trails[store]["writes"].get(rel, ({}, []))
            op = str(entry.get("op") or "").split(" ")[0]
            for call in calls:  # the conversation whose tool call made the write
                sid = str(call.get("session_id") or "")
                if SESSION_RE.fullmatch(sid):
                    edges.add((conversation(sid, str(entry.get("time") or "")[:10]), rid, op))
            if entry and not calls and SESSION_RE.fullmatch(str(entry.get("session_id") or "")):
                edges.add((conversation(entry["session_id"], str(entry.get("time") or "")[:10]), rid,
                           op + " (not bound to a call)"))
            origin = fields.get("origin", "")
            if origin and not (ORIGIN_RE.fullmatch(origin) and ".." not in origin):
                aid = node("a:" + origin, type="automemory", status="not checked", label=origin,
                           detail="Not opened: the origin is not a plain file name.")
                edges.add((aid, rid, "imported as"))
                edges.add((unknown(), aid, "wrote"))
            elif origin:
                auto = memory / f"{origin}.md"
                status, detail, meta = read_origin(auto, errors)
                aid = node("a:" + origin, type="automemory", status=status, label=origin, detail=detail,
                           statement=meta.get("description", ""))
                edges.add((aid, rid, "imported as"))
                sid = meta.get("originSessionId", "")
                if SESSION_RE.fullmatch(sid):
                    edges.add((conversation(sid, meta.get("modified", "")[:10]), aid, "wrote"))
                else:
                    edges.add((unknown(), aid, "wrote"))
            source = fields.get("source", "")
            if mem.URL_RE.match(source):
                edges.add((rid, node("f:" + source, type="file", status="web page", label=source,
                                     detail=source), "cites"))
            elif source and Path(os.path.expanduser(source)).is_absolute():
                path, status, detail = os.path.expanduser(source), "not checked", source
                try:
                    if network_path(path) or remote(path):
                        detail = f"{source}: on another machine, not checked."
                    else:
                        status = "exists" if os.path.exists(path) else "missing"
                except (OSError, ValueError):
                    pass
                edges.add((rid, node("f:" + source, type="file", status=status,
                                     label=Path(source).name, detail=detail), "cites"))
        linked = {e[1] for e in edges}
        for rid in record_ids:
            if rid not in linked:
                edges.add((unknown(), rid, "origin"))
        out.append({"project": str(p.path), "nodes": list(nodes.values()),
                    "edges": [{"from": a, "to": b, "label": c} for a, b, c in sorted(edges)]})
    return out


STYLE = """
:root{color-scheme:light;--bg:#fff;--fg:#191919;--dim:#666;--line:#c9c9c9;--good:#0aac23;--bad:#dc3c3d;
--unk:#8a8a8a;--rec:#257de0;--panel:#f6f6f6}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#191919;--fg:#efefef;--dim:#9c9c9c;
--line:#4a4a4a;--rec:#338ced;--panel:#242424}}
body{margin:0;font:13px system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{position:sticky;top:0;background:var(--bg);padding:10px 16px;border-bottom:1px solid var(--line);z-index:2}
header h1{font-size:16px;margin:0 0 6px}
.row{display:flex;gap:16px;align-items:center;flex-wrap:wrap}
.legend{display:flex;gap:14px;flex-wrap:wrap}.legend span{display:inline-flex;align-items:center;gap:4px;color:var(--dim)}
.sw{width:10px;height:10px;border-radius:50%;display:inline-block}
.ring{border:1.5px solid var(--dim);width:8px;height:8px}.good{background:var(--good)}.bad{background:var(--bad)}.unk{background:var(--unk)}.rec{background:var(--rec)}
svg text{fill:var(--fg);font-size:12px}
svg .head{fill:var(--dim);font-weight:600}
svg path{fill:none;stroke:var(--line);stroke-width:1.5}
svg path.on{stroke:var(--fg);stroke-width:2}
svg path.skip{stroke-dasharray:5 3}
svg g.node{cursor:pointer}
svg g.off{opacity:.18}
svg path.off{opacity:.12}
#tip{position:fixed;pointer-events:none;background:var(--panel);border:1px solid var(--line);padding:6px 8px;
max-width:420px;max-height:40vh;overflow:hidden;white-space:pre-wrap;display:none;z-index:3}
#detail{position:fixed;right:12px;bottom:12px;width:min(480px,45vw);max-height:60vh;overflow:auto;margin:0;
background:var(--panel);border:1px solid var(--line);padding:8px 10px;white-space:pre-wrap;font:inherit;z-index:3}
#note{color:var(--bad);margin:6px 0 0}
table{border-collapse:collapse;margin:12px 16px}
td,th{text-align:left;padding:3px 10px;border-bottom:1px solid var(--line)}
th{color:var(--dim);font-weight:600}
.hidden{display:none}
"""

SCRIPT = r"""
const DOC = JSON.parse(document.getElementById('data').textContent), DATA = DOC.projects;
const note = document.getElementById('note');
note.textContent = (DATA.length ? '' : 'No memgate project has records. ')
  + (DOC.unreadable ? DOC.unreadable + ' item(s) could not be read, so some links may be missing.' : '');
const NS = 'http://www.w3.org/2000/svg';
const COLS = [['conversation', 'Conversations'], ['automemory', 'Old auto-memory files'],
              ['record', 'Records'], ['file', 'Files and pages cited']];
const X = [16, 300, 620, 940], ROW = 22, TOP = 40;
const pick = document.getElementById('project'), svg = document.getElementById('map');
const tip = document.getElementById('tip'), table = document.getElementById('table');
const detail = document.getElementById('detail');
DATA.forEach((p, i) => { const o = document.createElement('option'); o.value = i; o.textContent = p.project; pick.appendChild(o); });
function el(name, attrs, parent) { const e = document.createElementNS(NS, name);
  for (const k in attrs) e.setAttribute(k, attrs[k]); parent.appendChild(e); return e; }
function colour(n) { if (n.type === 'record') return 'var(--rec)';
  return {'on disk': 'var(--good)', 'exists': 'var(--good)', 'gone': 'var(--bad)', 'missing': 'var(--bad)'}[n.status] || 'var(--unk)'; }
function mark(n) { return {'on disk': ' ✓', 'exists': ' ✓', 'gone': ' ✕ gone', 'missing': ' ✕ missing',
  'unknown': ' ?', 'not checked': ' ? not checked', 'unreadable': ' ? unreadable'}[n.status] || ''; }
function conv(c) { return c.status === 'unknown' ? 'unknown' : c.label + ' ' + c.status; }
// The conversation that wrote the old auto-memory file each record was imported from.
function origins(p, n) { const out = [], get = id => p.nodes.find(m => m.id === id);
  p.edges.filter(e => e.to === n.id).forEach(e => { const f = get(e.from);
    if (f.type === 'conversation') out.push(conv(f) + (e.label === 'origin' ? '' : ' (' + e.label + ')'));
    else if (f.type === 'automemory') p.edges.filter(e2 => e2.to === f.id).forEach(e2 =>
      out.push(conv(get(e2.from)) + ' (wrote ' + f.label + mark(f) + ', imported)')); });
  return out; }
function info(p, n) { const lines = [n.label + (n.status ? ' (' + n.status + ')' : '')];
  if (n.kind) lines.push(n.kind + '; ' + n.valid + (n.held ? '; held' : ''));
  if (n.date) lines.push('date: ' + n.date);
  if (n.source) lines.push('source: ' + n.source);
  if (n.trail) lines.push('trail: ' + n.trail);
  if (n.type === 'record') lines.push('conversations: ' + origins(p, n).join('; '));
  if (n.statement) lines.push('', n.statement);
  lines.push('', n.detail || ''); return lines.join('\n'); }
function draw() {
  svg.textContent = ''; table.textContent = ''; detail.classList.add('hidden');
  if (!DATA.length) return;
  const p = DATA[pick.value];
  const pos = {}, byCol = COLS.map(([t]) => p.nodes.filter(n => n.type === t)
    .sort((a, b) => (a.date || '').localeCompare(b.date || '') || a.label.localeCompare(b.label)));
  // Order records by their first upstream node so edges cross less.
  const up = {}; p.edges.forEach(e => { if (!(e.to in up)) up[e.to] = e.from; });
  byCol.forEach((col, c) => col.forEach((n, i) => pos[n.id] = [X[c], TOP + i * ROW]));
  for (let pass = 0; pass < 2; pass++) for (const c of [1, 2]) {
    byCol[c].sort((a, b) => (pos[up[a.id]] || [0, 1e9])[1] - (pos[up[b.id]] || [0, 1e9])[1]);
    byCol[c].forEach((n, i) => pos[n.id] = [X[c], TOP + i * ROW]); }
  byCol[3].sort((a, b) => Math.min(...p.edges.filter(e => e.to === a.id).map(e => pos[e.from][1]))
                         - Math.min(...p.edges.filter(e => e.to === b.id).map(e => pos[e.from][1])));
  byCol[3].forEach((n, i) => pos[n.id] = [X[3], TOP + i * ROW]);
  const h = TOP + ROW * Math.max(...byCol.map(c => c.length)) + 20;
  svg.setAttribute('viewBox', '0 0 1200 ' + h); svg.setAttribute('height', h);
  COLS.forEach(([t, name], c) => el('text', {x: X[c], y: 20, class: 'head'}, svg).textContent =
    name + ' (' + byCol[c].length + ')');
  const paths = p.edges.map(e => { const [x1, y1] = pos[e.from], [x2, y2] = pos[e.to], c1 = X.indexOf(x1), sx = X[c1 + 1] - 70;
    const curve = (ax, ay) => ' C' + (ax + x2) / 2 + ',' + ay + ' ' + (ax + x2) / 2 + ',' + y2 + ' ' + (x2 - 8) + ',' + y2;
    // A link that skips a column runs dashed through the gap between that column's rows, so it never seems to end at one of its nodes.
    const skip = X.indexOf(x2) > c1 + 1, lane = y1 + ROW / 2, lx = X[X.indexOf(x2) - 1] + 240;
    const d = skip ? 'M' + sx + ',' + y1 + ' C' + (sx + 40) + ',' + y1 + ' ' + (sx + 40) + ',' + lane + ' ' + (sx + 80) + ',' + lane
      + ' L' + lx + ',' + lane + curve(lx, lane)
      : 'M' + sx + ',' + y1 + curve(sx, y1);
    const path = el('path', skip ? {d, class: 'skip'} : {d}, svg); path.dataset.from = e.from; path.dataset.to = e.to; return path; });
  const groups = {};
  p.nodes.forEach(n => { const [x, y] = pos[n.id]; const g = el('g', {class: 'node'}, svg);
    el('circle', n.type === 'automemory' ? {cx: x, cy: y, r: 4.5, fill: 'var(--bg)',
        stroke: n.status === 'missing' ? 'var(--bad)' : 'var(--dim)', 'stroke-width': 1.5}
      : {cx: x, cy: y, r: 5, fill: colour(n), stroke: n.held ? 'var(--bad)' : 'none', 'stroke-width': 2}, g);
    const t = el('text', {x: x + 10, y: y + 4}, g);
    const label = n.type === 'conversation' ? (n.date ? n.date + ' ' : '') + n.label : n.label;
    t.textContent = (label.length > 30 ? label.slice(0, 29) + '…' : label) + mark(n);
    g.addEventListener('mousemove', ev => { tip.textContent = info(p, n); tip.style.display = 'block';
      tip.style.left = Math.min(ev.clientX + 14, innerWidth - 440) + 'px'; tip.style.top = (ev.clientY + 14) + 'px'; });
    g.addEventListener('mouseleave', () => tip.style.display = 'none');
    g.addEventListener('click', () => { focus(n.id); tip.style.display = 'none';
      detail.textContent = info(p, n); detail.classList.toggle('hidden', !focused); });
    groups[n.id] = g; });
  let focused = null;
  function focus(id) {
    focused = focused === id ? null : id;
    const keep = new Set(focused ? [focused] : []);
    for (const [a, b] of [['from', 'to'], ['to', 'from']]) {  // what depends on it, then what it came from
      const seen = new Set(), todo = focused ? [focused] : [];
      while (todo.length) { const cur = todo.pop();
        p.edges.forEach(e => { if (e[a] === cur && !seen.has(e[b])) { seen.add(e[b]); keep.add(e[b]); todo.push(e[b]); } }); } }
    for (const id2 in groups) groups[id2].classList.toggle('off', !!focused && !keep.has(id2));
    paths.forEach(pa => { const on = !!focused && keep.has(pa.dataset.from) && keep.has(pa.dataset.to);
      pa.classList.toggle('on', on); pa.classList.toggle('off', !!focused && !on); }); }
  const head = table.insertRow(); ['Record', 'Kind', 'Valid', 'Conversations', 'Source'].forEach(t => {
    const th = document.createElement('th'); th.textContent = t; head.appendChild(th); });
  byCol[2].forEach(n => { const row = table.insertRow();
    [n.label + (n.held ? ' (held)' : ''), n.kind, n.valid, origins(p, n).join('; '), n.source].forEach(v => row.insertCell().textContent = v); });
}
if (DATA.length) pick.addEventListener('change', draw);
document.getElementById('view').addEventListener('click', () => {
  svg.classList.toggle('hidden'); table.classList.toggle('hidden'); });
draw();
"""


def csp_hash(text):
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode() + "'"


def page(data, unreadable=0):
    """The map as one HTML page. Record text goes in only as JSON inside a data block, with <, > and &
    escaped, and the page draws it with textContent, so no record can add markup or a script. The
    policy lets only this page's own script and style run and blocks every load and navigation target."""
    blob = json.dumps({"projects": data, "unreadable": unreadable}, ensure_ascii=False).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    policy = (f"default-src 'none'; script-src {csp_hash(SCRIPT)}; style-src {csp_hash(STYLE)}; "
              "img-src 'none'; form-action 'none'; base-uri 'none'")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{policy}">
<meta name="referrer" content="no-referrer">
<title>memgate map</title><style>{STYLE}</style></head><body>
<header><h1>memgate map</h1>
<div class="row"><select id="project" aria-label="Project"></select><button id="view">Map / table</button>
<span class="legend"><span><i class="sw good"></i>on disk / exists ✓</span><span><i class="sw bad"></i>gone / missing ✕</span>
<span><i class="sw unk"></i>unknown ?</span><span><i class="sw ring"></i>old auto-memory file</span><span><i class="sw rec"></i>record (red ring: held)</span><span>dashed line: links straight to the record, past the middle column</span>
<span>Click a node to show what it links to and its full text; click again to clear. Archived records are not shown.</span></span></div>
<p id="note"></p>
</header>
<svg id="map" width="1200" role="img" aria-label="Records and their conversations"></svg>
<table id="table" class="hidden"></table>
<div id="tip"></div>
<pre id="detail" class="hidden" tabindex="0" aria-label="Selected item"></pre>
<script type="application/json" id="data">{blob}</script>
<script>{SCRIPT}</script>
</body></html>
"""


def write_map(projects, claude_projects, home, errors=None):
    target = Path(home) / "map.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    errors = set() if errors is None else errors
    data = build(projects, claude_projects, errors)
    mem.atomic_write(target, page(data, len(errors)))
    return target
