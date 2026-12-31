"""Memory universe: every active memgate record from every project on one graph. Two views link the
records: shared uncommon words, and meaning, read from the fingerprints embed.py saved beside the stores
(meaning.json). Each record links to its closest few in each view. Read-only on the stores; it writes
one HTML page."""
import json
import math
import re
from pathlib import Path

import graph
import mem

HERE = Path(__file__).resolve().parent
MODEL = "ibm-granite/granite-embedding-small-english-r2"
MEANING_FILE = "meaning.json"
NEIGHBOURS = 3  # each record links to its closest three in a view; a link either end chose is drawn once
SHOWN_WORDS = 6
WORD_RE = re.compile(r"[a-z][a-z0-9]{2,}")
STOP = frozenset("""
about above after again against all also and any are aren as because been before being below between
both but can cannot could did didn does doesn doing don down during each else even ever every few for
from further had has have having her here hers him his how however into its itself just let like made
make many may more most much must neither nor not now off once only other our ours out over own per
rather same she should since some still such than that the their theirs them then there these they
this those though through too under until upon use used uses using very via was way were what when
where whether which while who whom whose why will with within without would yet you your yours
one two three first new get gets got set sets say says said see seen also
""".split())


def record_text(key, statement):
    """The text both views read for a record: its key, then its statement."""
    return f"{key}: {statement}"


def records(projects):
    """One entry per active record that parses, in project then key order, and the count that didn't."""
    out, skipped = [], 0
    for p in projects:
        for r in sorted(p.active, key=lambda r: r.key):
            try:
                fields = mem.parse(r.text)
            except mem.Refused:
                skipped += 1
                continue
            statement = fields.get("statement", "")
            out.append({"id": f"{graph.folder_name(p.path)}/{r.key}", "project": str(p.path), "key": r.key,
                        "kind": r.kind, "valid": r.valid, "statement": statement,
                        "text": record_text(r.key, statement)})
    return out, skipped


def words(text):
    return {w for w in WORD_RE.findall(text.lower()) if w not in STOP}


def nearest(scores, n):
    """The links drawn from per-record scores: each record keeps its NEIGHBOURS best partners with a
    score above zero; ties go to the earlier record. scores[(i, j)] has i < j."""
    best = {}
    for i in range(n):
        mine = sorted(((s, j if a == i else a) for (a, j), s in scores.items() if i in (a, j) and s > 0),
                      key=lambda t: (-t[0], t[1]))
        for s, j in mine[:NEIGHBOURS]:
            best[(min(i, j), max(i, j))] = s
    return best


def word_links(recs):
    """Links by shared uncommon words: each word weighs log(N / records that use it), so a word every
    record uses counts for nothing, and a pair's score is the cosine of those weights."""
    sets = [words(r["text"]) for r in recs]
    df = {}
    for s in sets:
        for w in s:
            df[w] = df.get(w, 0) + 1
    n = len(recs)
    weight = {w: math.log(n / c) for w, c in df.items() if c > 1}
    norm = [math.sqrt(sum(weight.get(w, 0) ** 2 for w in s)) for s in sets]
    scores = {}
    for i in range(n):
        for j in range(i + 1, n):
            shared = sets[i] & sets[j]
            if shared and norm[i] and norm[j]:
                scores[(i, j)] = sum(weight.get(w, 0) ** 2 for w in shared) / (norm[i] * norm[j])
    out = []
    for (i, j), s in sorted(nearest(scores, n).items()):
        top = sorted((w for w in sets[i] & sets[j] if w in weight), key=lambda w: (-weight[w], w))[:SHOWN_WORDS]
        out.append({"a": i, "b": j, "w": round(s, 4), "label": "shared words: " + ", ".join(top)})
    return out


def read_meaning(path, errors=None):
    """The saved fingerprints, or None when there are none yet or the file can't be used."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        if errors is not None:
            errors.add(Path(path))
        return None
    if not isinstance(data, dict) or not isinstance(data.get("records"), dict):
        if errors is not None:
            errors.add(Path(path))
        return None
    return data


def meaning_links(recs, saved):
    """Links by meaning: the cosine of two records' saved fingerprints. A record whose text changed since
    its fingerprint was saved has none, so it gets no meaning links until embed.py runs again."""
    vec = {}
    if saved and saved.get("model") == MODEL:
        for i, r in enumerate(recs):
            entry = saved["records"].get(r["id"])
            if isinstance(entry, dict) and entry.get("sha") == mem.sha256(r["text"]) and isinstance(entry.get("vec"), list):
                v = entry["vec"]
                size = math.sqrt(sum(x * x for x in v))
                if size:
                    vec[i] = [x / size for x in v]
    scores = {}
    have = sorted(vec)
    for a, i in enumerate(have):
        for j in have[a + 1:]:
            scores[(i, j)] = sum(x * y for x, y in zip(vec[i], vec[j]))
    links = [{"a": i, "b": j, "w": round(s, 4), "label": f"meaning similarity {s:.2f}"}
             for (i, j), s in sorted(nearest(scores, len(recs)).items())]
    return links, set(vec)


def build(projects, home, errors=None):
    errors = set() if errors is None else errors
    recs, skipped = records(projects)
    saved = read_meaning(Path(home) / MEANING_FILE, errors)
    meaning, fresh = meaning_links(recs, saved)
    counts = {}
    for r in recs:
        counts[r["project"]] = counts.get(r["project"], 0) + 1
    order = sorted(counts, key=lambda p: (-counts[p], p))
    nodes = [{k: r[k] for k in ("id", "project", "key", "kind", "valid", "statement")} | {"meaning": i in fresh}
             for i, r in enumerate(recs)]
    run = f'"{HERE / "embed-venv" / "Scripts" / "python.exe"}" -I "{HERE / "embed.py"}"'
    return {"projects": [{"path": p, "name": Path(p).name or p, "records": counts[p]} for p in order],
            "nodes": nodes, "views": {"words": word_links(recs), "meaning": meaning},
            "meaning": {"saved": bool(saved), "model": (saved or {}).get("model", ""), "made": (saved or {}).get("made", ""),
                        "fresh": len(fresh), "run": run},
            "skipped": skipped}


STYLE = """
:root{color-scheme:light;--bg:#fff;--fg:#191919;--dim:#666;--line:#d4d4d4;--cross:#8a8a8a;--panel:#f6f6f6;
--p1:#257de0;--p2:#f47230;--p3:#00b894;--unk:#8a8a8a;--bad:#dc3c3d}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#191919;--fg:#efefef;--dim:#9c9c9c;--line:#3c3c3c;
--cross:#7a7a7a;--panel:#242424;--p1:#338ced;--p2:#e76624;--p3:#00a888;--unk:#8a8a8a}}
body{margin:0;font:13px system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{position:sticky;top:0;background:var(--bg);padding:10px 16px;border-bottom:1px solid var(--line);z-index:2}
header h1{font-size:16px;margin:0 0 6px}
.row{display:flex;gap:14px;align-items:center;flex-wrap:wrap}
.legend{display:flex;gap:12px;flex-wrap:wrap;color:var(--dim)}.legend span{display:inline-flex;align-items:center;gap:4px}
.seg button{border:1px solid var(--line);background:var(--bg);color:var(--fg);padding:3px 10px;cursor:pointer}
.seg button[aria-pressed=true]{background:var(--fg);color:var(--bg)}
.seg button:disabled{opacity:.4;cursor:default}
#stats,#note{color:var(--dim);margin:6px 0 0}
svg text{fill:var(--fg);font-size:11px;paint-order:stroke;stroke:var(--bg);stroke-width:3px}
svg line{stroke:var(--line);stroke-width:1}
svg line.cross{stroke:var(--cross)}
svg line.hit{stroke:transparent;stroke-width:8;cursor:help}
svg line.on{stroke:var(--fg);stroke-width:2}
svg .off{opacity:.12}
svg g.node{cursor:pointer}
svg g.nomean path{opacity:.3}
#tip{position:fixed;pointer-events:none;background:var(--panel);border:1px solid var(--line);padding:6px 8px;
max-width:420px;white-space:pre-wrap;display:none;z-index:3}
#detail{position:fixed;right:12px;bottom:12px;width:min(480px,45vw);max-height:60vh;overflow:auto;margin:0;
background:var(--panel);border:1px solid var(--line);padding:8px 10px;white-space:pre-wrap;font:inherit;z-index:3}
table{border-collapse:collapse;margin:12px 16px}
td,th{text-align:left;padding:3px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--dim);font-weight:600}
.hidden{display:none}
"""

SCRIPT = r"""
const DOC = JSON.parse(document.getElementById('data').textContent), N = DOC.nodes.length;
const NS = 'http://www.w3.org/2000/svg', W = 1200, H = 780;
const svg = document.getElementById('map'), tip = document.getElementById('tip'), detail = document.getElementById('detail');
const table = document.getElementById('table'), stats = document.getElementById('stats'), note = document.getElementById('note');
const SHAPES = ['M-5,0a5,5 0 1,0 10,0a5,5 0 1,0 -10,0', 'M-4.5,-4.5h9v9h-9z', 'M0,-6L5.5,4.5H-5.5z', 'M0,-6L6,0L0,6L-6,0z',
                'M-6,-2h12v4h-12z', 'M-2,-6h4v12h-4z'];
const proj = {}; DOC.projects.forEach((p, i) => proj[p.path] = {i, name: p.name,
  colour: i < 3 ? 'var(--p' + (i + 1) + ')' : 'var(--unk)', shape: SHAPES[i % SHAPES.length]});
const legend = document.getElementById('legend');
DOC.projects.forEach(p => { const s = document.createElement('span'), m = document.createElementNS(NS, 'svg');
  m.setAttribute('width', 14); m.setAttribute('height', 14); m.setAttribute('viewBox', '-7 -7 14 14');
  el('path', {d: proj[p.path].shape, fill: proj[p.path].colour}, m); s.appendChild(m);
  s.appendChild(document.createTextNode(p.name + ' (' + p.records + ')')); legend.appendChild(s); });
function el(name, attrs, parent) { const e = document.createElementNS(NS, name);
  for (const k in attrs) e.setAttribute(k, attrs[k]); parent.appendChild(e); return e; }
// A force layout: records push apart, links pull together, a weak pull keeps everything near the middle.
// It starts from fixed places, so the same records always give the same picture.
function layout(edges, start) {
  const x = new Float64Array(N), y = new Float64Array(N);
  for (let i = 0; i < N; i++) { if (start) { x[i] = start[i][0]; y[i] = start[i][1]; }
    else { const r = 300 * Math.sqrt((i + .5) / N), a = i * 2.39996; x[i] = r * Math.cos(a); y[i] = r * Math.sin(a); } }
  let t = 30;
  for (let it = 0; it < 400; it++) {
    const fx = new Float64Array(N), fy = new Float64Array(N);
    for (let i = 0; i < N; i++) for (let j = i + 1; j < N; j++) {
      const dx = x[i] - x[j], dy = y[i] - y[j], d2 = Math.max(dx * dx + dy * dy, 1), f = 1600 / d2;
      fx[i] += dx * f; fy[i] += dy * f; fx[j] -= dx * f; fy[j] -= dy * f; }
    for (const e of edges) { const dx = x[e.b] - x[e.a], dy = y[e.b] - y[e.a], d = Math.sqrt(dx * dx + dy * dy) || 1,
      f = (d - 40) * 0.08 * (0.5 + e.w); fx[e.a] += dx / d * f; fy[e.a] += dy / d * f; fx[e.b] -= dx / d * f; fy[e.b] -= dy / d * f; }
    for (let i = 0; i < N; i++) { fx[i] -= x[i] * 0.012; fy[i] -= y[i] * 0.012;
      const len = Math.sqrt(fx[i] * fx[i] + fy[i] * fy[i]) || 1, s = Math.min(len, t) / len; x[i] += fx[i] * s; y[i] += fy[i] * s; }
    t = Math.max(t * 0.985, 0.5); }
  let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity;
  for (let i = 0; i < N; i++) { x0 = Math.min(x0, x[i]); x1 = Math.max(x1, x[i]); y0 = Math.min(y0, y[i]); y1 = Math.max(y1, y[i]); }
  const k = Math.min((W - 160) / ((x1 - x0) || 1), (H - 60) / ((y1 - y0) || 1));
  return Array.from({length: N}, (_, i) => [80 + (x[i] - x0) * k, 30 + (y[i] - y0) * k]);
}
const VIEWS = {words: {name: 'word overlap', edges: DOC.views.words}, meaning: {name: 'meaning', edges: DOC.views.meaning}};
VIEWS.words.pos = layout(VIEWS.words.edges);
// The meaning layout starts from the word layout, so switching shows how each record moves.
VIEWS.meaning.pos = layout(VIEWS.meaning.edges, VIEWS.words.pos.map(([a, b]) => [a - W / 2, b - H / 2]));
svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
const edgeLayer = el('g', {}, svg), nodeLayer = el('g', {}, svg);
let view = 'words', focused = null, pos = VIEWS.words.pos.map(p => p.slice());
const groups = DOC.nodes.map((n, i) => { const g = el('g', {class: 'node'}, nodeLayer), P = proj[n.project];
  el('circle', {r: 10, fill: 'transparent'}, g); el('path', {d: P.shape, fill: P.colour}, g);
  const t = el('text', {x: 9, y: 4, class: 'hidden'}, g); t.textContent = n.key;
  g.addEventListener('mousemove', ev => show(ev, nodeInfo(i, false)));
  g.addEventListener('mouseenter', () => t.classList.remove('hidden'));
  g.addEventListener('mouseleave', () => { tip.style.display = 'none'; labels(); });
  g.addEventListener('click', () => { focused = focused === i ? null : i; tip.style.display = 'none'; apply(); });
  return g; });
function show(ev, text) { tip.textContent = text; tip.style.display = 'block';
  tip.style.left = Math.min(ev.clientX + 14, innerWidth - 440) + 'px'; tip.style.top = (ev.clientY + 14) + 'px'; }
function links(i, v) { return VIEWS[v].edges.filter(e => e.a === i || e.b === i)
  .map(e => { const o = DOC.nodes[e.a === i ? e.b : e.a]; return '  ' + o.key + ' (' + proj[o.project].name + '): ' + e.label; }); }
function nodeInfo(i, full) { const n = DOC.nodes[i], s = n.statement;
  const out = [n.key, proj[n.project].name + ' · ' + n.kind + ' · ' + n.valid];
  if (!n.meaning) out.push('meaning: not computed for this text yet');
  out.push('', full || s.length < 400 ? s : s.slice(0, 399) + '…');
  if (full) for (const v of ['words', 'meaning']) out.push('', VIEWS[v].name + ' links:', ...(links(i, v).length ? links(i, v) : ['  none']));
  return out.join('\n'); }
function place() { groups.forEach((g, i) => g.setAttribute('transform', 'translate(' + pos[i][0].toFixed(1) + ',' + pos[i][1].toFixed(1) + ')')); }
let lines = [];
function drawEdges() { edgeLayer.textContent = '';
  lines = VIEWS[view].edges.map(e => { const [x1, y1] = pos[e.a], [x2, y2] = pos[e.b];
    const cross = DOC.nodes[e.a].project !== DOC.nodes[e.b].project, a = {x1, y1, x2, y2};
    const line = el('line', Object.assign({class: cross ? 'cross' : ''}, a), edgeLayer);
    const hit = el('line', Object.assign({class: 'hit'}, a), edgeLayer);
    hit.addEventListener('mousemove', ev => show(ev, DOC.nodes[e.a].key + ' ↔ ' + DOC.nodes[e.b].key + '\n' + e.label));
    hit.addEventListener('mouseleave', () => tip.style.display = 'none');
    return {e, line}; }); }
function labels() { const keep = near();
  groups.forEach((g, i) => g.querySelector('text').classList.toggle('hidden', !(keep && keep.has(i)))); }
function near() { if (focused === null) return null; const keep = new Set([focused]);
  VIEWS[view].edges.forEach(e => { if (e.a === focused) keep.add(e.b); if (e.b === focused) keep.add(e.a); }); return keep; }
function apply() { const keep = near();
  groups.forEach((g, i) => { g.classList.toggle('off', !!keep && !keep.has(i)); g.classList.toggle('nomean', view === 'meaning' && !DOC.nodes[i].meaning); });
  lines.forEach(({e, line}) => { const on = !!keep && (e.a === focused || e.b === focused);
    line.classList.toggle('on', on); line.classList.toggle('off', !!keep && !on); });
  labels(); detail.classList.toggle('hidden', focused === null);
  if (focused !== null) detail.textContent = nodeInfo(focused, true);
  const cross = VIEWS[view].edges.filter(e => DOC.nodes[e.a].project !== DOC.nodes[e.b].project).length;
  stats.textContent = N + ' records in ' + DOC.projects.length + ' projects · ' + VIEWS[view].name + ': '
    + VIEWS[view].edges.length + ' links, ' + cross + ' of them across projects';
  fillTable(); }
function fillTable() { table.textContent = ''; const head = table.insertRow();
  ['Record', 'Project', 'Linked record', 'Project', 'Why linked'].forEach(t => { const th = document.createElement('th'); th.textContent = t; head.appendChild(th); });
  VIEWS[view].edges.forEach(e => { const a = DOC.nodes[e.a], b = DOC.nodes[e.b], row = table.insertRow();
    [a.key, proj[a.project].name, b.key, proj[b.project].name, e.label].forEach(v => row.insertCell().textContent = v); }); }
function setView(v) { if (v === view) return; view = v; edgeLayer.textContent = ''; lines = [];
  document.querySelectorAll('.seg button').forEach(b => b.setAttribute('aria-pressed', b.dataset.view === v));
  const from = pos.map(p => p.slice()), to = VIEWS[v].pos, t0 = performance.now();
  (function step(now) { const k = Math.min((now - t0) / 900, 1), s = k < .5 ? 2 * k * k : 1 - Math.pow(-2 * k + 2, 2) / 2;
    pos = from.map((p, i) => [p[0] + (to[i][0] - p[0]) * s, p[1] + (to[i][1] - p[1]) * s]); place();
    if (k < 1) requestAnimationFrame(step); else { drawEdges(); apply(); } })(t0);
  apply(); }
document.querySelectorAll('.seg button').forEach(b => b.addEventListener('click', () => setView(b.dataset.view)));
const M = DOC.meaning, mb = document.querySelector('.seg button[data-view=meaning]');
if (!M.saved) { mb.disabled = true; note.textContent = 'Meaning view: no saved fingerprints yet. To compute them, run: ' + M.run; }
else note.textContent = 'Meaning: ' + M.model + ', saved ' + M.made + '; ' + M.fresh + ' of ' + N + ' records current'
  + (M.fresh < N ? '. Records changed since then have no meaning links until you run: ' + M.run : '.');
if (DOC.skipped) note.textContent += ' ' + DOC.skipped + ' record(s) could not be read as records and are not shown.';
if (DOC.unreadable) note.textContent += ' ' + DOC.unreadable + ' item(s) could not be read.';
document.getElementById('table-view').addEventListener('click', () => { svg.classList.toggle('hidden'); table.classList.toggle('hidden'); });
place(); drawEdges(); apply();
if (location.hash === '#meaning' && M.saved) { view = 'meaning'; pos = VIEWS.meaning.pos.map(p => p.slice()); place(); drawEdges();
  document.querySelectorAll('.seg button').forEach(b => b.setAttribute('aria-pressed', b.dataset.view === 'meaning')); apply(); }
"""


def page(data, unreadable=0):
    """The universe as one HTML page, built like graph.page: record text goes in only as escaped JSON
    and is drawn with textContent, and the policy lets only this page's own script and style run."""
    blob = json.dumps(data | {"unreadable": unreadable}, ensure_ascii=False).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    policy = (f"default-src 'none'; script-src {graph.csp_hash(SCRIPT)}; style-src {graph.csp_hash(STYLE)}; "
              "img-src 'none'; form-action 'none'; base-uri 'none'")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{policy}">
<meta name="referrer" content="no-referrer">
<title>memgate universe</title><style>{STYLE}</style></head><body>
<header><h1>memgate universe</h1>
<div class="row"><span class="seg" role="group" aria-label="Link records by"><button data-view="words" aria-pressed="true">Word overlap</button><button data-view="meaning" aria-pressed="false">Meaning</button></span>
<button id="table-view">Map / table</button><span class="legend" id="legend"></span></div>
<div class="row legend"><span>Each record links to its closest three. Stronger line: the two records are in different projects.</span>
<span>Hover a line for why it links; click a record for its text and links; click again to clear. Faded in the meaning view: its text changed since the fingerprints were saved.</span></div>
<p id="stats"></p><p id="note"></p>
</header>
<svg id="map" width="100%" role="img" aria-label="Every record, linked to the records most like it"></svg>
<table id="table" class="hidden"></table>
<div id="tip"></div>
<pre id="detail" class="hidden" tabindex="0" aria-label="Selected record"></pre>
<script type="application/json" id="data">{blob}</script>
<script>{SCRIPT}</script>
</body></html>
"""


def write_universe(projects, home, errors=None):
    target = Path(home) / "universe.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    errors = set() if errors is None else errors
    data = build(projects, home, errors)
    mem.atomic_write(target, page(data, len(errors)))
    return target
