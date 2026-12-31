"""Theme x repository map with coverage, time and repeated asks. Read-only.
Usage: python -I matrix.py OUT_DIR   (reads groups.json and dims.json; writes map-4d.html)"""
import json, sys
from pathlib import Path

out = Path(sys.argv[1])
g = json.loads((out / "groups.json").read_text(encoding="utf-8"))
dims = json.loads((out / "dims.json").read_text(encoding="utf-8"))
items = [{"t": i["theme"], "r": i["repo"], "d": i["date"], "s": i["src"], "a": i.get("ask") or "",
          "w": i["what"][:260]} for i in g["items"] if i["theme"]]
data = {"rows": dims["rows"], "items": items}
blob = json.dumps(data, ensure_ascii=False).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")

HTML = """<!doctype html><html lang="en"><meta charset="utf-8"><title>Meta-memory: themes x repositories</title>
<style>
:root{--bg:#fff;--fg:#191919;--fg2:#666;--grid:#e6e6e6;--full:#1757ac;--part:#519ced;--none:#519ced;--rep:#f47230;--mem:#257de0;--ask:#f2a600}
@media (prefers-color-scheme: dark){:root{--bg:#191919;--fg:#efefef;--fg2:#9c9c9c;--grid:#383838;--full:#9dc8f7;--part:#2370cd;--none:#2370cd;--rep:#e76624;--mem:#338ced;--ask:#d28e05}}
body{margin:16px;background:var(--bg);color:var(--fg);font:13px system-ui,sans-serif}
h1{font-size:17px;margin:0 0 4px} p.note{color:var(--fg2);margin:0 0 10px;max-width:1100px}
.legend span{display:inline-flex;align-items:center;gap:5px;margin-right:14px}
svg text{fill:var(--fg2);font-size:11px} svg text.nm{fill:var(--fg);cursor:pointer} .grid{stroke:var(--grid)}
.rowbg{fill:transparent;cursor:pointer} .rowbg:hover,.rowbg.on{fill:var(--grid)}
#tip{position:fixed;pointer-events:none;background:var(--bg);color:var(--fg);border:1px solid var(--grid);
 padding:6px 8px;border-radius:4px;max-width:440px;display:none;box-shadow:0 2px 6px #0003}
table{border-collapse:collapse;margin-top:8px} td,th{border-bottom:1px solid var(--grid);padding:3px 6px;text-align:left;vertical-align:top}
#detail h2{font-size:15px;margin:16px 0 4px} .rep{color:var(--rep);font-weight:600}
</style>
<h1>Recurring asks: themes &times; repositories &times; time, with coverage</h1>
<p class="note">Rows: themes a model found in your memories and flagged messages. <b>Global</b>: are they in your
global rules or skill descriptions. <b>When</b>: each item on the last 100 days (dots: memories, squares: messages;
orange: asked again after a memory already said it). <b>Repository cells</b>: circle size is how many items; fill is
whether that repository's own CLAUDE.md / AGENTS.md covers the theme; an orange ring marks a repeat there.
Coverage is a model's judgement. Click a row for its items. Read-only prototype.</p>
<div class="legend" id="legend"></div>
<div id="chart"></div><div id="detail"></div><div id="tip"></div>
<script id="data" type="application/json">""" + blob + """</script>
<script>
const D=JSON.parse(document.getElementById('data').textContent), rows=D.rows, I=D.items;
const repos=[...new Set(I.map(i=>i.r))].sort((a,b)=>I.filter(i=>i.r==b).length-I.filter(i=>i.r==a).length);
const rep=new Set(rows.flatMap(r=>r.repeated.map(x=>r.theme+'|'+x.repo+'|'+x.asked_again)));
const ns='http://www.w3.org/2000/svg',el=(n,a,p)=>{const e=document.createElementNS(ns,n);for(const k in a)e.setAttribute(k,a[k]);p.appendChild(e);return e};
const lg=document.getElementById('legend');
const sw=(svg,label)=>{const s=document.createElement('span');s.innerHTML=`<svg width="14" height="14">${svg}</svg>`;s.append(label);lg.appendChild(s)};
sw('<circle cx="7" cy="7" r="5.5" fill="var(--full)"/>','covered');sw('<circle cx="7" cy="7" r="5.5" fill="var(--part)"/>','partly covered');
sw('<circle cx="7" cy="7" r="5" fill="var(--bg)" stroke="var(--none)" stroke-width="2"/>','not covered (gap)');
sw('<circle cx="7" cy="7" r="5" fill="var(--fg2)" fill-opacity=".55"/>','repository has no CLAUDE.md / AGENTS.md');
sw('<circle cx="7" cy="7" r="5" fill="none" stroke="var(--rep)" stroke-width="2.5"/>','asked again after a memory said it');
const NW=330,GW=70,TW=260,CW=28,RH=24,TOP=118,W=NW+GW+TW+16+CW*repos.length+20,H=TOP+RH*rows.length+10;
const svg=document.createElementNS(ns,'svg');svg.setAttribute('width',W);svg.setAttribute('height',H);svg.setAttribute('role','img');
svg.setAttribute('aria-label','Themes by repository with coverage, time and repeated asks');
const dates=I.filter(i=>i.d).map(i=>+new Date(i.d)),t1=Math.max(...dates),t0=t1-100*864e5;
const tx=d=>{const v=+new Date(d);return NW+GW+8+(TW-40)*Math.max(0,(v-t0)/(t1-t0))};
const cx=k=>NW+GW+TW+16+CW*k+CW/2, cy=n=>TOP+RH*n+RH/2;
{const a=el('text',{x:NW+GW/2,y:TOP-8,'text-anchor':'middle'},svg);a.textContent='Global';
 const b=el('text',{x:NW+GW+TW/2,y:TOP-8,'text-anchor':'middle'},svg);b.textContent='When (last 100 days)';
 for(let d=new Date(new Date(t0).getFullYear(),new Date(t0).getMonth()+1,1);+d<=t1;d.setMonth(d.getMonth()+1,1)){
  const x=tx(d.toISOString().slice(0,10));el('line',{x1:x,x2:x,y1:TOP,y2:H-10,class:'grid'},svg);
  const t=el('text',{x:x+2,y:TOP-22},svg);t.textContent=d.toISOString().slice(5,7)+'/'+d.toISOString().slice(2,4)}}
repos.forEach((r,k)=>{const t=el('text',{x:cx(k)+3,y:TOP-6,transform:`rotate(-55 ${cx(k)+3} ${TOP-6})`},svg);t.textContent=r});
const tip=document.getElementById('tip');
const hover=(e,f)=>{f.onmousemove=ev=>{tip.style.display='block';tip.style.left=Math.min(ev.clientX+12,innerWidth-460)+'px';tip.style.top=ev.clientY+12+'px';tip.textContent='';e().forEach((l,n)=>{if(n)tip.append(document.createElement('br'));tip.append(l)})};f.onmouseleave=()=>tip.style.display='none'};
let cur=-1;const bgs=[];
rows.forEach((r,n)=>{const y=cy(n),its=I.filter(i=>i.t==r.theme);
 const bg=el('rect',{x:0,y:y-RH/2,width:W,height:RH,class:'rowbg'},svg);bgs.push(bg);bg.onclick=()=>show(n);
 el('line',{x1:NW+GW,x2:W-10,y1:y,y2:y,class:'grid'},svg);
 const nm=el('text',{x:NW-8,y:y+4,'text-anchor':'end',class:'nm'},svg);nm.textContent=r.name.length>52?r.name.slice(0,51)+'…':r.name;nm.onclick=()=>show(n);
 const gc=r.global.coverage||'none';
 const gm=gc=='none'?el('circle',{cx:NW+GW/2,cy:y,r:6,fill:'var(--bg)',stroke:'var(--none)','stroke-width':2},svg):el('circle',{cx:NW+GW/2,cy:y,r:7,fill:gc=='full'?'var(--full)':'var(--part)'},svg);
 hover(()=>[`Global: ${gc}`,r.global.where||'',r.global.missing?'Missing: '+r.global.missing:''],gm);
 its.filter(i=>i.d&&+new Date(i.d)>=t0).forEach(i=>{const x=tx(i.d),isr=rep.has(r.theme+'|'+i.r+'|'+i.d)&&i.s=='ask';
  const m=i.s=='ask'?el('rect',{x:x-3,y:y-3,width:6,height:6,fill:isr?'var(--rep)':'var(--ask)'},svg):el('circle',{cx:x,cy:y,r:3.2,fill:'var(--mem)'},svg);
  hover(()=>[`${i.d} · ${i.r} · ${i.s=='ask'?'your message':'memory'}${isr?' · asked again':''}`,i.a||i.w],m)});
 repos.forEach((rp,k)=>{const c=its.filter(i=>i.r==rp).length;if(!c)return;const cov=r.local[rp];
  const rad=Math.min(11,3.5+2.2*Math.sqrt(c)),x=cx(k);let m;
  if(cov=='no file')m=el('circle',{cx:x,cy:y,r:rad-1,fill:'var(--fg2)','fill-opacity':.55},svg);
  else if(cov=='full'||cov=='partial')m=el('circle',{cx:x,cy:y,r:rad,fill:cov=='full'?'var(--full)':'var(--part)'},svg);
  else m=el('circle',{cx:x,cy:y,r:rad-1,fill:'var(--bg)',stroke:'var(--none)','stroke-width':2},svg);
  const nr=r.repeated.filter(x=>x.repo==rp).length;
  if(nr)el('circle',{cx:x,cy:y,r:rad+3,fill:'none',stroke:'var(--rep)','stroke-width':2.5,'pointer-events':'none'},svg);
  hover(()=>[`${rp}: ${c} item${c>1?'s':''} (${its.filter(i=>i.r==rp&&i.s=='memory').length} memories)`,`Repository files: ${cov}`,nr?`Asked again after a memory said it: ${nr}`:''],m)})});
document.getElementById('chart').appendChild(svg);
function show(n){cur=cur==n?-1:n;bgs.forEach((b,k)=>b.classList.toggle('on',k==cur));const dt=document.getElementById('detail');dt.textContent='';if(cur<0)return;
 const r=rows[n],h=document.createElement('h2');h.textContent=r.name;dt.appendChild(h);
 const p=document.createElement('p');p.textContent=`Global rules: ${r.global.coverage} — ${r.global.where||''}${r.global.missing?' · Missing: '+r.global.missing:''}`;dt.appendChild(p);
 const tb=document.createElement('table');tb.innerHTML='<thead><tr><th>Date</th><th>Repository</th><th>Kind</th><th>The ask</th><th>Text</th></tr></thead>';const bd=document.createElement('tbody');
 I.filter(i=>i.t==r.theme).sort((a,b)=>(a.d||'').localeCompare(b.d||'')).forEach(i=>{const tr=document.createElement('tr'),isr=rep.has(r.theme+'|'+i.r+'|'+i.d)&&i.s=='ask';
  [i.d,i.r,(i.s=='ask'?'message':'memory')+(isr?' (asked again)':''),i.a,i.w].forEach((v,k)=>{const td=document.createElement('td');td.textContent=v||'';if(k==2&&isr)td.className='rep';tr.appendChild(td)});bd.appendChild(tr)});
 tb.appendChild(bd);dt.appendChild(tb);dt.scrollIntoView({behavior:'smooth'})}
</script></html>"""
(out / "map-4d.html").write_text(HTML, encoding="utf-8")
print("map-4d.html written")
