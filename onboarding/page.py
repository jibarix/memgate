# page(out_dir): one self-contained HTML page from out_dir/items.json. Loaded by meta_memory.py.
import html as _html


def page(out_dir, name="items.json"):
    data = Path(out_dir, name).read_text(encoding="utf-8")
    blob = data.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    return """<!doctype html><html lang="en"><meta charset="utf-8"><title>Meta-memory map</title>
<style>
:root{--bg:#fff;--fg:#191919;--fg2:#666;--grid:#e6e6e6;--s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600}
@media (prefers-color-scheme: dark){:root{--bg:#191919;--fg:#efefef;--fg2:#9c9c9c;--grid:#383838;--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05}}
body{margin:16px;background:var(--bg);color:var(--fg);font:13px system-ui,sans-serif}
h1{font-size:17px;margin:0 0 4px} p.note{color:var(--fg2);margin:0 0 10px}
.row{display:flex;gap:12px;align-items:center;margin-bottom:8px;flex-wrap:wrap}
.legend span{display:inline-flex;align-items:center;gap:5px;margin-right:12px}
svg text{fill:var(--fg2);font-size:11px} .grid{stroke:var(--grid)}
.link{stroke:var(--fg2);stroke-opacity:.35;stroke-width:1.5;fill:none}
.link.on{stroke:var(--fg);stroke-opacity:.9;stroke-width:2}
.dot{stroke:var(--bg);stroke-width:2;cursor:pointer} .dot.dim{opacity:.15}
#tip{position:fixed;pointer-events:none;background:var(--bg);color:var(--fg);border:1px solid var(--grid);
 padding:6px 8px;border-radius:4px;max-width:420px;display:none;box-shadow:0 2px 6px #0003}
#groups{margin-top:14px} #groups li{margin:4px 0;cursor:pointer} #groups li.on{font-weight:600}
table{border-collapse:collapse;margin-top:10px} td,th{border-bottom:1px solid var(--grid);padding:3px 6px;text-align:left;vertical-align:top}
</style>
<h1>Meta-memory map: <span id="ws"></span></h1>
<p class="note">Each dot is one memory, placed by repository and date. A line joins two memories in
different repositories that share uncommon words (similarity &ge; <span id="min"></span>): shared wording,
not proven shared meaning. Click a group below to highlight it. Read-only prototype.</p>
<div class="row legend" id="legend"></div>
<div class="row"><button id="view">Map / table</button></div>
<div id="chart"></div><div id="tablebox" hidden></div>
<h2 style="font-size:15px">Asks seen in more than one repository</h2><ol id="groups"></ol>
<div id="tip"></div>
<script id="data" type="application/json">""" + blob + """</script>
<script>
const D=JSON.parse(document.getElementById('data').textContent), I=D.items;
document.getElementById('ws').textContent=D.workspace; document.getElementById('min').textContent=D.min;
const ST={'old file':['var(--s1)','old auto-memory file'],'active':['var(--s2)','memgate, loads now'],
 'held':['var(--s2)','memgate, held'],'retired':['var(--s3)','memgate, retired (moved or dropped)'],'ask':['var(--s4)','your message with a memory signal (square)']};
const lg=document.getElementById('legend');
(I.some(i=>i.status=='ask')?[['old file'],['active'],['retired'],['ask']]:[['old file'],['active'],['retired']]).forEach(([k])=>{const s=document.createElement('span');
 s.innerHTML=`<svg width="12" height="12"><circle cx="6" cy="6" r="5" fill="${ST[k][0]}"/></svg>`;
 s.append(ST[k][1]); lg.appendChild(s)});
const repos=[...new Set(I.map(i=>i.repo))].sort((a,b)=>I.filter(i=>i.repo==b).length-I.filter(i=>i.repo==a).length);
const dated=I.filter(i=>i.date).map(i=>+new Date(i.date)); const t1=Math.max(...dated), t0=Math.max(Math.min(...dated), t1-100*864e5);
const L=170,R=60,T=24,RH=26,W=Math.max(900,innerWidth-60),H=T+RH*repos.length+30;
const B=40, x=d=>+new Date(d)<t0 ? L+B/2 : L+B+(W-L-B-R)*((+new Date(d)-t0)/((t1-t0)||1)), y=r=>T+RH*repos.indexOf(r)+RH/2;
const ns='http://www.w3.org/2000/svg', svg=document.createElementNS(ns,'svg');
svg.setAttribute('width',W); svg.setAttribute('height',H); svg.setAttribute('role','img');
svg.setAttribute('aria-label','Memories by repository and date, with links between similar ones');
const el=(n,a,p=svg)=>{const e=document.createElementNS(ns,n);for(const k in a)e.setAttribute(k,a[k]);p.appendChild(e);return e};
repos.forEach(r=>{el('line',{x1:L,x2:W-R,y1:y(r),y2:y(r),class:'grid'});
 const t=el('text',{x:L-8,y:y(r)+4,'text-anchor':'end'});t.textContent=r});
{const t=el('text',{x:L+2,y:H-10});t.textContent='earlier'}
const months=[];for(let d=new Date(new Date(t0).getFullYear(),new Date(t0).getMonth()+1,1);d<=t1;d.setMonth(d.getMonth()+1,1))months.push(new Date(d));
months.forEach(m=>{if(+m<t0)return;const xx=x(m.toISOString().slice(0,10));
 el('line',{x1:xx,x2:xx,y1:T-6,y2:H-24,class:'grid'});
 const t=el('text',{x:xx+3,y:H-10});t.textContent=m.toISOString().slice(0,7)});
// spread same-day dots in a row a little so they don't hide each other
const seen={};I.forEach(i=>{const k=i.repo+i.date;seen[k]=(seen[k]||0)+1;i.dy=((seen[k]-1)%3-1)*6});
const pos=i=>[i.date?x(i.date):L-2,y(i.repo)+i.dy];
const links=D.pairs.map(p=>{const[a1,b1]=pos(I[p.a]),[a2,b2]=pos(I[p.b]);
 const e=el('path',{d:`M${a1},${b1} C${(a1+a2)/2},${b1} ${(a1+a2)/2},${b2} ${a2},${b2}`,class:'link'});e.p=p;return e});
const tip=document.getElementById('tip');
const dots=I.map(i=>{const[cx,cy]=pos(i);const c=i.status=='ask'?el('rect',{x:cx-4,y:cy-4,width:8,height:8,class:'dot',fill:ST.ask[0]}):el('circle',{cx,cy,r:5,class:'dot',fill:ST[i.status][0]});
 if(i.status=='retired'){c.style.fill='var(--bg)';c.style.stroke=ST.retired[0];c.style.strokeWidth=2.5}
 c.i=i;c.onmousemove=e=>{tip.style.display='block';tip.style.left=Math.min(e.clientX+12,innerWidth-440)+'px';tip.style.top=e.clientY+12+'px';
  tip.innerHTML='';const b=document.createElement('b');b.textContent=`${i.repo} · ${i.key}`;tip.append(b,document.createElement('br'),
  `${i.date||'no date'} · ${ST[i.status][1]}${i.retired?' · '+i.retired:''}`,document.createElement('br'),i.title)};
 c.onmouseleave=()=>tip.style.display='none';return c});
document.getElementById('chart').appendChild(svg);
const gl=document.getElementById('groups');let cur=-1;
D.groups.forEach((G,n)=>{const g=G.members||G;const rs=[...new Set(g.map(k=>I[k].repo))];const li=document.createElement('li');
 const words={};D.pairs.filter(p=>g.includes(p.a)).forEach(p=>p.words.forEach(w=>words[w]=(words[w]||0)+1));
 const nm=g.filter(k=>I[k].status!='ask').length;
 li.textContent=G.name?`${G.name}: ${rs.length} repositories, ${nm} memories, ${g.length-nm} messages (${rs.join(', ')})`:`${rs.length} repositories, ${g.length} memories: ${Object.entries(words).sort((a,b)=>b[1]-a[1]).slice(0,6).map(w=>w[0]).join(', ')} (${rs.join(', ')})`;
 li.onclick=()=>{cur=cur==n?-1:n;[...gl.children].forEach((c,m)=>c.classList.toggle('on',m==cur));
  dots.forEach(d=>d.classList.toggle('dim',cur>=0&&!g.includes(d.i.id)));
  links.forEach(l=>l.classList.toggle('on',cur>=0&&g.includes(l.p.a)))};gl.appendChild(li)});
const tb=document.getElementById('tablebox');
tb.innerHTML='<table><thead><tr><th>Date</th><th>Repository</th><th>Memory</th><th>Status</th><th>What it says</th></tr></thead><tbody></tbody></table>';
[...I].sort((a,b)=>(a.date||'').localeCompare(b.date||'')).forEach(i=>{const tr=document.createElement('tr');
 [i.date,i.repo,i.key,ST[i.status][1]+(i.retired?' ('+i.retired+')':''),i.title].forEach(v=>{const td=document.createElement('td');td.textContent=v||'';tr.appendChild(td)});
 tb.querySelector('tbody').appendChild(tr)});
document.getElementById('view').onclick=()=>{const c=document.getElementById('chart');c.hidden=!c.hidden;tb.hidden=!tb.hidden};
</script></html>"""
