"""Self-contained offline Side-by-Side visual document review studio HTML (served on GET /)."""

REVIEW_UI_HTML = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>unidock — Проверка эталонных слепков</title>
<style>
  :root { --bg:#0f172a; --panel:#1e293b; --border:#334155; --text:#e2e8f0; --muted:#94a3b8; --ok:#22c55e; --warn:#f59e0b; --err:#ef4444; --acc:#38bdf8; }
  * { box-sizing: border-box; }
  body { margin:0; font-family: system-ui, -apple-system, sans-serif; background:var(--bg); color:var(--text); height:100vh; display:flex; flex-direction:column; }
  header { padding:10px 16px; border-bottom:1px solid var(--border); display:flex; align-items:center; gap:12px; background:#0b1220; }
  header h1 { font-size:15px; margin:0; font-weight:600; }
  .pill { font-size:12px; padding:2px 8px; border-radius:999px; background:#1e293b; border:1px solid var(--border); }
  .pill.gold_verified { border-color:var(--ok); color:#86efac; }
  .pill.silver { border-color:var(--warn); color:#fcd34d; }
  .pill.disputed { border-color:var(--err); color:#fca5a5; }
  main { flex:1; display:flex; min-height:0; }
  aside { width:290px; border-right:1px solid var(--border); display:flex; flex-direction:column; background:#0b1220; }
  aside .filters { padding:8px; display:flex; gap:6px; border-bottom:1px solid var(--border); }
  aside select, aside input, header input { background:var(--panel); color:var(--text); border:1px solid var(--border); border-radius:4px; padding:4px 6px; font-size:12px; }
  .doc-list { flex:1; overflow:auto; }
  .doc-item { padding:8px 10px; border-bottom:1px solid #1e293b; cursor:pointer; font-size:12px; }
  .doc-item:hover, .doc-item.active { background:#1e293b; }
  .doc-item .top { display:flex; justify-content:space-between; align-items:center; gap:6px; }
  .doc-item .meta { color:var(--muted); font-size:11px; margin-top:2px; }
  .workspace { flex:1; display:flex; flex-direction:column; min-width:0; }
  .toolbar { padding:8px 12px; border-bottom:1px solid var(--border); display:flex; flex-wrap:wrap; align-items:center; gap:8px; background:var(--panel); font-size:12px; }
  button { background:#334155; color:var(--text); border:1px solid #475569; border-radius:4px; padding:4px 10px; font-size:12px; cursor:pointer; }
  button:hover { background:#475569; }
  button.primary { background:#0284c7; border-color:#38bdf8; }
  button.approve { background:#15803d; border-color:#22c55e; }
  button.dispute { background:#991b1b; border-color:#ef4444; }
  .split { flex:1; display:flex; min-height:0; }
  .pane-left { width:48%; border-right:1px solid var(--border); overflow:auto; padding:10px; background:#0b1220; }
  .pane-right { flex:1; overflow:auto; padding:10px 14px; }
  .page-stage { position:relative; display:inline-block; background:#fff; }
  .page-stage img { display:block; max-width:100%; height:auto; }
  .bbox { position:absolute; border:2px solid #38bdf8; background:rgba(56,189,248,0.12); cursor:pointer; }
  .bbox.table { border-color:#3b82f6; background:rgba(59,130,246,0.10); }
  .bbox.paragraph { border-color:#22c55e; background:rgba(34,197,94,0.10); }
  .bbox.header, .bbox.title { border-color:#f59e0b; background:rgba(245,158,11,0.12); }
  .bbox.footnote { border-color:#a855f7; background:rgba(168,85,247,0.12); }
  .bbox.stamp, .bbox.signature, .bbox.unreadable { border-color:#ef4444; background:rgba(239,68,68,0.14); }
  .bbox.selected { border-width:3px; box-shadow:0 0 0 2px #fff; z-index:10; }
  .banner { background:#2a1f0b; border:1px solid #92400e; padding:8px 10px; border-radius:4px; margin-bottom:10px; font-size:12px; }
  .banner.gap { background:#2a1215; border-color:#991b1b; }
  .block-card { border:1px solid var(--border); border-radius:6px; padding:8px 10px; margin-bottom:10px; background:#141d2f; }
  .block-card.selected { border-color:var(--acc); box-shadow:0 0 0 1px var(--acc); }
  .block-hdr { display:flex; justify-content:space-between; align-items:center; font-size:11px; color:var(--muted); margin-bottom:6px; gap:6px; }
  .block-text { width:100%; background:#0f172a; color:var(--text); border:1px solid var(--border); border-radius:4px; padding:6px; font-size:12px; font-family:inherit; resize:vertical; min-height:36px; }
  .tbl-wrap { overflow:auto; max-height:420px; border:1px solid var(--border); border-radius:4px; }
  table.grid { border-collapse:collapse; width:100%; font-size:11px; }
  table.grid td { border:1px solid #334155; padding:3px 5px; vertical-align:top; min-width:48px; }
  table.grid td.crit { background:#172554; }
  table.grid td.st-zero { color:#7dd3fc; }
  table.grid td.st-gap { background:#450a0a; color:#fca5a5; }
  table.grid td[contenteditable="true"]:focus { outline:2px solid var(--acc); background:#0f172a; }
  .badge { font-size:10px; padding:1px 5px; border-radius:4px; background:#334155; color:#cbd5e1; }
  .badge.gap { background:#7f1d1d; color:#fecaca; }
  .badge.hidden { background:#4c1d95; color:#ddd6fe; }
  .badge.zero { background:#0c4a6e; color:#bae6fd; }
  .badge.absent { background:#3f3f46; color:#d4d4d8; }
  pre.raw { background:#020617; border:1px solid var(--border); padding:10px; font-size:11px; overflow:auto; max-height:320px; }
  .msg { font-size:12px; color:#86efac; }
  .msg.err { color:#fca5a5; }
</style>
</head>
<body>
<header>
  <h1>unidock Review Studio</h1>
  <span id="progress" class="pill">0 / 0 gold_verified</span>
  <span style="margin-left:auto;font-size:12px;color:#94a3b8">Ревьюер:</span>
  <input id="reviewer" placeholder="Имя ревьюера" value="">
  <span id="statusMsg" class="msg"></span>
</header>
<main>
  <aside>
    <div class="filters">
      <select id="filterStatus" style="flex:1">
        <option value="">Все статусы</option>
        <option value="silver">silver</option>
        <option value="gold_verified">gold_verified</option>
        <option value="disputed">disputed</option>
      </select>
      <select id="filterFmt" style="width:86px">
        <option value="">Формат</option>
        <option value="pdf">pdf</option>
        <option value="jpg">jpg</option>
        <option value="xlsx">xlsx</option>
        <option value="xls">xls</option>
        <option value="docx">docx</option>
        <option value="gsfx">gsfx</option>
      </select>
    </div>
    <div id="docList" class="doc-list"></div>
  </aside>
  <section class="workspace">
    <div class="toolbar">
      <strong id="curTitle">Выберите документ слева</strong>
      <span id="curStatus" class="pill"></span>
      <span id="curModel" style="color:#94a3b8"></span>
      <span style="margin-left:auto;display:flex;gap:6px;align-items:center">
        <button id="btnPrevPage">&larr;</button>
        <span id="pageLabel">Стр. - / -</span>
        <button id="btnNextPage">&rarr;</button>
        <a id="btnDownload" href="#" style="text-decoration:none"><button type="button">Скачать оригинал</button></a>
        <button id="btnToggleJson">JSON</button>
        <button id="btnSave" class="primary">Сохранить правки</button>
        <button id="btnApprove" class="approve">Подтвердить эталон</button>
        <button id="btnDispute" class="dispute">Спорный</button>
      </span>
    </div>
    <div class="split">
      <div class="pane-left" id="paneLeft"><div style="color:#64748b;font-size:13px">Оригинал появится здесь.</div></div>
      <div class="pane-right" id="paneRight"><div style="color:#64748b;font-size:13px">Спарсенные блоки и таблицы появятся здесь.</div></div>
    </div>
  </section>
</main>
<script>
const state = { docs: [], cur: null, pageIdx: 0, selectedBlock: null, edits: [], showJson: false };
const $ = id => document.getElementById(id);
function msg(text, isErr=false){ const el=$('statusMsg'); el.textContent=text; el.className='msg'+(isErr?' err':''); }
async function api(url, opts={}){
  const r = await fetch(url, opts);
  const d = await r.json();
  if(!r.ok) throw new Error(d.error || ('HTTP '+r.status));
  return d;
}
async function loadList(){
  const qs = new URLSearchParams();
  if($('filterStatus').value) qs.set('status', $('filterStatus').value);
  if($('filterFmt').value) qs.set('fmt', $('filterFmt').value);
  const data = await api('/v1/review/documents?'+qs.toString());
  state.docs = data.documents;
  $('progress').textContent = `${data.approved} / ${data.total} gold_verified`;
  const box = $('docList'); box.innerHTML = '';
  for(const d of data.documents){
    const el = document.createElement('div');
    el.className = 'doc-item' + (state.cur && state.cur.doc_id===d.doc_id ? ' active':'');
    el.innerHTML = `<div class="top"><strong>${d.doc_id}</strong><span class="pill ${d.status}">${d.status}</span></div>
      <div class="meta">${d.format} · стр:${d.pages} · блоков:${d.blocks} · gap:${d.gaps}${d.discrepancies?` · расх:${d.discrepancies}`:''}</div>`;
    el.onclick = () => openDoc(d.doc_id);
    box.appendChild(el);
  }
}
async function openDoc(docId){
  try {
    state.cur = await api('/v1/review/documents/'+encodeURIComponent(docId));
    state.pageIdx = 0; state.edits = []; state.selectedBlock = null;
    renderDoc(); loadList(); msg('');
  } catch(e){ msg(e.message, true); }
}
function selectBlock(bid){
  state.selectedBlock = bid;
  document.querySelectorAll('.bbox').forEach(x=>x.classList.toggle('selected', x.dataset.bid===bid));
  document.querySelectorAll('.block-card').forEach(x=>{
    const hit = x.dataset.bid===bid; x.classList.toggle('selected', hit);
    if(hit) x.scrollIntoView({behavior:'smooth', block:'nearest'});
  });
}
function recordEdit(edit){
  state.edits = state.edits.filter(e=>!(e.page===edit.page && e.block_id===edit.block_id && e.field===edit.field && e.row===edit.row && e.col===edit.col));
  state.edits.push(edit);
  msg(`Несохранённых правок: ${state.edits.length}`);
}
function renderDoc(){
  const cur = state.cur; if(!cur) return;
  const snap = cur.snapshot; const pages = snap.pages || [];
  const pg = pages[state.pageIdx] || {page:1, width_mpt:595000, height_mpt:842000, blocks:[]};
  $('curTitle').textContent = `${cur.doc_id} (${cur.format})`;
  $('curStatus').textContent = snap.status;
  $('curStatus').className = 'pill '+snap.status;
  const prov = snap.provenance || {};
  $('curModel').textContent = `${prov.generator||''} · ${prov.model||''}${prov.reviewer?' · rev:'+prov.reviewer:''}`;
  $('pageLabel').textContent = `Стр. ${pg.page} / ${pages.length}`;
  $('btnDownload').href = '/v1/review/documents/'+encodeURIComponent(cur.doc_id)+'/original';

  const left = $('paneLeft'); left.innerHTML = '';
  if(cur.is_visual){
    const stage = document.createElement('div'); stage.className = 'page-stage';
    const img = document.createElement('img');
    img.src = `/v1/review/documents/${encodeURIComponent(cur.doc_id)}/pages/${pg.page}/render?dpi=150`;
    stage.appendChild(img);
    const w = pg.width_mpt || 1, h = pg.height_mpt || 1;
    for(const b of (pg.blocks||[])){
      const bb = b.bbox || [0,0,0,0];
      const div = document.createElement('div');
      div.className = `bbox ${b.role}`; div.dataset.bid = b.block_id;
      div.title = `${b.role}: ${(b.text||'').slice(0,80)}`;
      div.style.left = (bb[0]/w*100)+'%'; div.style.top = (bb[1]/h*100)+'%';
      div.style.width = Math.max(0.5,(bb[2]-bb[0])/w*100)+'%';
      div.style.height = Math.max(0.5,(bb[3]-bb[1])/h*100)+'%';
      div.onclick = ()=>selectBlock(b.block_id);
      stage.appendChild(div);
    }
    left.appendChild(stage);
  } else {
    left.innerHTML = `<div class="banner">Формат <strong>${cur.format}</strong>: нажмите «Скачать оригинал», чтобы открыть рядом в Excel/LibreOffice.<br>Показана часть/лист <strong>${pg.page}</strong> из ${pages.length}.</div>`;
  }

  const right = $('paneRight'); right.innerHTML = '';
  if((pg.global_modifiers||[]).length){
    const bn = document.createElement('div'); bn.className='banner';
    bn.textContent = 'Модификаторы: ' + pg.global_modifiers.map(m=>`${m.kind}=${m.factor} (${m.scope})`).join(' · ');
    right.appendChild(bn);
  }
  const discs = (prov.discrepancies||[]);
  if(discs.length){
    const bn = document.createElement('div'); bn.className='banner gap';
    bn.textContent = `Расхождения/gap (${discs.length}): ` + discs.slice(0,5).map(d=>d.reason||d.type).join(', ');
    right.appendChild(bn);
  }
  for(const b of (pg.blocks||[])){
    const card = document.createElement('div');
    card.className = 'block-card'; card.dataset.bid = b.block_id;
    const hdr = document.createElement('div'); hdr.className = 'block-hdr';
    const badges = [b.role, b.criticality, b.visibility!=='visible'?b.visibility:'', b.value_state||''].filter(Boolean)
      .map(t=>`<span class="badge ${t}">${t}</span>`).join(' ');
    hdr.innerHTML = `<span>${badges} <code>${b.address_ref||b.block_id}</code></span><span>${b.block_id}</span>`;
    hdr.onclick = ()=>selectBlock(b.block_id);
    card.appendChild(hdr);
    if(b.table && Array.isArray(b.table.cells)){
      const wrap = document.createElement('div'); wrap.className = 'tbl-wrap';
      const tbl = document.createElement('table'); tbl.className = 'grid';
      const map = new Map();
      for(const c of b.table.cells) map.set(`${c.row}:${c.col}`, c);
      for(let r=0; r<b.table.rows; r++){
        const tr = document.createElement('tr');
        for(let c=0; c<b.table.cols; c++){
          const cell = map.get(`${r}:${c}`);
          if(!cell){ tr.appendChild(document.createElement('td')); continue; }
          const td = document.createElement('td');
          if(cell.rowspan>1) td.rowSpan = cell.rowspan;
          if(cell.colspan>1) td.colSpan = cell.colspan;
          if(cell.critical) td.classList.add('crit');
          if(cell.value_state) td.classList.add('st-'+cell.value_state);
          td.textContent = cell.text || '';
          td.contentEditable = 'true';
          td.title = `${cell.address_ref||''} ${cell.value_state||''}`;
          td.onblur = ()=>{
            if(td.textContent !== (cell.text||'')){
              recordEdit({page:pg.page, block_id:b.block_id, field:'cell_text', row:cell.row, col:cell.col, value:td.textContent});
            }
          };
          tr.appendChild(td);
        }
        tbl.appendChild(tr);
      }
      wrap.appendChild(tbl); card.appendChild(wrap);
    } else {
      const ta = document.createElement('textarea'); ta.className = 'block-text';
      ta.value = b.text || '';
      ta.onchange = ()=>recordEdit({page:pg.page, block_id:b.block_id, field:'text', value:ta.value});
      card.appendChild(ta);
    }
    right.appendChild(card);
  }
  if(state.showJson){
    const pre = document.createElement('pre'); pre.className = 'raw';
    pre.textContent = JSON.stringify(snap, null, 2);
    right.appendChild(pre);
  }
}
$('filterStatus').onchange = loadList;
$('filterFmt').onchange = loadList;
$('btnPrevPage').onclick = ()=>{ if(state.cur && state.pageIdx>0){ state.pageIdx--; renderDoc(); } };
$('btnNextPage').onclick = ()=>{ if(state.cur && state.pageIdx<state.cur.snapshot.pages.length-1){ state.pageIdx++; renderDoc(); } };
$('btnToggleJson').onclick = ()=>{ state.showJson = !state.showJson; renderDoc(); };
$('btnSave').onclick = async ()=>{
  if(!state.cur || !state.edits.length) return msg('Нет правок');
  const rev = $('reviewer').value.trim(); if(!rev) return msg('Укажите имя ревьюера', true);
  try {
    const res = await api(`/v1/review/documents/${encodeURIComponent(state.cur.doc_id)}/amendments`, {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({reviewer: rev, edits: state.edits}),
    });
    state.edits = []; msg(`Сохранено правок: ${res.count}`); openDoc(state.cur.doc_id);
  } catch(e){ msg(e.message, true); }
};
async function changeStatus(st){
  if(!state.cur) return;
  const rev = $('reviewer').value.trim(); if(!rev) return msg('Укажите имя ревьюера', true);
  try {
    await api(`/v1/review/documents/${encodeURIComponent(state.cur.doc_id)}/status`, {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({status: st, reviewer: rev}),
    });
    msg(`Статус обновлён: ${st}`); openDoc(state.cur.doc_id);
  } catch(e){ msg(e.message, true); }
}
$('btnApprove').onclick = ()=>changeStatus('gold_verified');
$('btnDispute').onclick = ()=>changeStatus('disputed');
loadList();
</script>
</body>
</html>
"""
