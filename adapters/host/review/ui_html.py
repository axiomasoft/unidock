"""Self-contained XSS-hardened offline Side-by-Side visual document review studio HTML."""

from __future__ import annotations

import html

_REVIEW_UI_TEMPLATE = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="unidock-token" content="__AUTH_TOKEN__">
<title>unidock — Проверка эталонных слепков</title>
<style__CSP_NONCE_ATTR__>
  :root { --bg:#0f172a; --panel:#1e293b; --border:#334155; --text:#e2e8f0; --muted:#94a3b8; --ok:#22c55e; --warn:#f59e0b; --err:#ef4444; --acc:#38bdf8; }
  * { box-sizing: border-box; }
  body { margin:0; font-family: system-ui, -apple-system, sans-serif; background:var(--bg); color:var(--text); height:100vh; display:flex; flex-direction:column; }
  header { padding:10px 16px; border-bottom:1px solid var(--border); display:flex; align-items:center; gap:12px; background:#0b1220; }
  header h1 { font-size:15px; margin:0; font-weight:600; }
  .pill { font-size:12px; padding:2px 8px; border-radius:999px; background:#1e293b; border:1px solid var(--border); }
  .pill.gold_verified { border-color:var(--ok); color:#86efac; }
  .pill.silver { border-color:var(--warn); color:#fcd34d; }
  .pill.disputed { border-color:var(--err); color:#fca5a5; }
  .hdr-spacer { margin-left:auto; font-size:12px; color:#94a3b8; }
  .toolbar-actions { margin-left:auto; display:flex; gap:6px; align-items:center; }
  .muted-note { color:#64748b; font-size:13px; }
  .muted-model { color:#94a3b8; }
  .flt-status { flex:1; }
  .flt-fmt { width:86px; }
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
  .bbox.hovered { border-color:#38bdf8; border-width:3px; background:rgba(56,189,248,0.22); z-index:9; }
  .banner { background:#2a1f0b; border:1px solid #92400e; padding:8px 10px; border-radius:4px; margin-bottom:10px; font-size:12px; }
  .banner.gap { background:#2a1215; border-color:#991b1b; }
  .block-card { border:1px solid var(--border); border-radius:6px; padding:8px 10px; margin-bottom:10px; background:#141d2f; }
  .block-card.selected { border-color:var(--acc); box-shadow:0 0 0 1px var(--acc); }
  .block-card.hovered { border-color:#7dd3fc; background:#18243a; }
  .block-hdr { display:flex; justify-content:space-between; align-items:center; font-size:11px; color:var(--muted); margin-bottom:6px; gap:6px; }
  .block-text { width:100%; background:#0f172a; color:var(--text); border:1px solid var(--border); border-radius:4px; padding:6px; font-size:12px; font-family:inherit; resize:vertical; min-height:36px; }
  .tbl-wrap { overflow:auto; max-height:420px; border:1px solid var(--border); border-radius:4px; }
  table.grid { border-collapse:collapse; width:100%; font-size:11px; }
  table.grid td { border:1px solid #334155; padding:3px 5px; vertical-align:top; min-width:48px; }
  table.grid td.crit { background:#172554; }
  table.grid td.st-zero { color:#7dd3fc; }
  table.grid td.st-gap { background:#450a0a; color:#fca5a5; }
  table.grid td.row-num, table.grid th.col-hdr { background:#0b1220; color:#64748b; text-align:center; border:1px solid #334155; padding:2px 5px; font-weight:600; user-select:none; }
  table.grid td.band-cell { background:#1e1b4b; color:#c4b5fd; padding:4px 8px; font-size:11px; }
  table.grid tr.hidden-exp td { background:#121826; color:#cbd5e1; }
  .tbl-meta { font-size:11px; color:#94a3b8; margin-bottom:4px; }
  table.grid td[contenteditable="true"]:focus { outline:2px solid var(--acc); background:#0f172a; }
  .badge { font-size:10px; padding:1px 5px; border-radius:4px; background:#334155; color:#cbd5e1; margin-right:4px; }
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
  <span class="hdr-spacer">Ревьюер:</span>
  <input id="reviewer" placeholder="Имя ревьюера" value="">
  <span id="statusMsg" class="msg"></span>
</header>
<main id="workspace">
  <aside>
    <div class="filters">
      <select id="filterStatus" class="flt-status">
        <option value="">Все статусы</option>
        <option value="silver">silver</option>
        <option value="gold_verified">gold_verified</option>
        <option value="disputed">disputed</option>
      </select>
      <select id="filterFmt" class="flt-fmt">
        <option value="">Тип</option>
      </select>
    </div>
    <div id="docList" class="doc-list"></div>
  </aside>
  <section class="workspace">
    <div class="toolbar">
      <strong id="curTitle">Выберите документ слева</strong>
      <span id="curStatus" class="pill"></span>
      <span id="curModel" class="muted-model"></span>
      <span class="toolbar-actions">
        <button id="btnPrevPage">&larr;</button>
        <span id="pageLabel">Стр. - / -</span>
        <button id="btnNextPage">&rarr;</button>
        <button id="btnDownload" type="button">Скачать оригинал</button>
        <button id="btnToggleHidden" hidden>Скрытые (0)</button>
        <button id="btnToggleJson">JSON</button>
        <button id="btnSave" class="primary">Сохранить правки</button>
        <button id="btnApprove" class="approve">Лично сверил этот файл. Подтвердить</button>
        <button id="btnDispute" class="dispute">Спорный</button>
      </span>
    </div>
    <div class="split">
      <div class="pane-left" id="paneLeft"><div class="muted-note">Оригинал появится здесь.</div></div>
      <div class="pane-right" id="paneRight"><div class="muted-note">Спарсенные блоки и таблицы появятся здесь.</div></div>
    </div>
  </section>
</main>
<script__CSP_NONCE_ATTR__>
const state = { docs: [], knownFormats: new Set(), cur: null, overlays: null, pageIdx: 0, printPage: 1, selectedBlock: null, hoveredBlock: null, edits: [], showJson: false, showHidden: false, expandedBands: new Map(), objUrl: null };
const OFFICE_FMTS = new Set(['rtf','docx','doc','xlsx','xlsm','xlsb','xls','ods']);
const TEXT_FMTS = new Set(['txt','csv','xml','gge','mge','json','md']);
const $ = id => document.getElementById(id);
const AUTH_TOKEN = (document.querySelector('meta[name="unidock-token"]')?.getAttribute('content') || '');
const SAFE_CLASS_RE = /^[a-z0-9_-]{1,32}$/i;
function isOfficeDoc(cur){ return !!(cur && !cur.is_visual && cur.has_original && OFFICE_FMTS.has(String(cur.format||'').toLowerCase())); }
function isTextDoc(cur){ return !!(cur && !cur.is_visual && cur.has_original && TEXT_FMTS.has(String(cur.format||'').toLowerCase())); }
function safeClass(v){ const s = String(v || ''); return SAFE_CLASS_RE.test(s) ? s : ''; }
function authHeaders(extra={}){ const h = {...extra}; if(AUTH_TOKEN) h['X-Unidock-Token'] = AUTH_TOKEN; return h; }
function msg(text, isErr=false){ const el=$('statusMsg'); el.textContent=String(text||''); el.className='msg'+(isErr?' err':''); }
async function api(url, opts={}){
  const r = await fetch(url, {...opts, headers: authHeaders(opts.headers || {})});
  const d = await r.json();
  if(r.status===412) throw new Error('Снимок изменился. Откройте его заново и проверьте изменения.');
  if(!r.ok) throw new Error(d.error || ('HTTP '+r.status));
  if(d.schema==='review-document/1') d.revision = r.headers.get('ETag');
  return d;
}
function syncFormatSelect(docs){
  const sel = $('filterFmt');
  const prev = sel.value;
  for(const d of docs){
    const f = String(d.format || '').trim().toLowerCase();
    if(f) state.knownFormats.add(f);
  }
  const frag = document.createDocumentFragment();
  const allOpt = document.createElement('option');
  allOpt.value = '';
  allOpt.textContent = 'Тип';
  frag.appendChild(allOpt);
  for(const f of [...state.knownFormats].sort()){
    const opt = document.createElement('option');
    opt.value = f;
    opt.textContent = f.toUpperCase();
    frag.appendChild(opt);
  }
  sel.replaceChildren(frag);
  sel.value = state.knownFormats.has(prev) ? prev : '';
}
async function loadList(){
  const qs = new URLSearchParams();
  if($('filterStatus').value) qs.set('status', $('filterStatus').value);
  if($('filterFmt').value) qs.set('fmt', $('filterFmt').value);
  const data = await api('/v1/review/documents?'+qs.toString());
  state.docs = data.documents;
  syncFormatSelect(data.documents);
  $('progress').textContent = `${data.approved} / ${data.total} gold_verified`;
  const box = $('docList'); box.replaceChildren();
  for(const d of data.documents){
    const el = document.createElement('div');
    el.className = 'doc-item' + (state.cur && state.cur.doc_id===d.doc_id ? ' active':'');
    const top = document.createElement('div'); top.className = 'top';
    const strong = document.createElement('strong'); strong.textContent = String(d.doc_id || '');
    const pill = document.createElement('span');
    pill.className = 'pill ' + safeClass(d.status);
    pill.textContent = String(d.status || '');
    top.append(strong, pill);
    const meta = document.createElement('div'); meta.className = 'meta';
    const discTxt = d.discrepancies ? ` · расх:${d.discrepancies}` : '';
    meta.textContent = `${String(d.format||'')} · стр:${d.pages} · блоков:${d.blocks} · gap:${d.gaps}${discTxt}`;
    el.append(top, meta);
    el.onclick = () => openDoc(d.doc_id);
    box.appendChild(el);
  }
}
async function openDoc(docId){
  if($('workspace').inert || (state.edits.length && !confirm('Отменить несохранённые правки?'))) return;
  $('workspace').inert = true;
  try {
    state.cur = await api('/v1/review/documents/'+encodeURIComponent(docId));
    state.pageIdx = 0; state.printPage = 1; state.edits = []; state.selectedBlock = null; state.hoveredBlock = null; state.overlays = null; state.expandedBands.clear();
    if(state.cur.has_original && (state.cur.is_visual || isOfficeDoc(state.cur))){
      const current = state.cur;
      api('/v1/review/documents/'+encodeURIComponent(docId)+'/overlays').then(ov=>{ if(state.cur===current){ state.overlays = ov; renderDoc(); } }).catch(()=>{});
    }
    await renderDoc(); loadList(); msg('');
  } catch(e){ msg(e.message, true); } finally { $('workspace').inert = false; }
}
function hoverBlock(bid){
  state.hoveredBlock = bid;
  document.querySelectorAll('.bbox').forEach(x=>x.classList.toggle('hovered', !!bid && x.dataset.bid===bid));
  document.querySelectorAll('.block-card').forEach(x=>x.classList.toggle('hovered', !!bid && x.dataset.bid===bid));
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
async function loadVisualImg(img, url){
  if(!AUTH_TOKEN){ img.src = url; return; }
  const r = await fetch(url, {headers: authHeaders()});
  if(!r.ok) throw new Error('HTTP '+r.status);
  const blob = await r.blob();
  if(state.objUrl) URL.revokeObjectURL(state.objUrl);
  state.objUrl = URL.createObjectURL(blob);
  img.src = state.objUrl;
}
function colLetters(idx){ let n = idx + 1, s = ''; while(n > 0){ const r = (n - 1) % 26; s = String.fromCharCode(65 + r) + s; n = Math.floor((n - 1) / 26); } return s; }
function renderSparseTable(cur, pg, b, card){
  const t = b.table, cells = t.cells || [], hidCols = new Set(t.hidden_cols || []), bands = [...(t.hidden_bands || [])].sort((a,x)=>a.row_start-x.row_start);
  const map = new Map(), popSet = new Set(), usedCols = new Set();
  for(const c of cells){ map.set(`${c.row}:${c.col}`, c); popSet.add(c.row); usedCols.add(c.col); for(let dr=1; dr<(c.rowspan||1); dr++) popSet.add(c.row+dr); }
  const visCols = [];
  for(let c=0; c<(t.cols||0); c++){ if(!hidCols.has(c) && ((t.cols||0)<=40 || usedCols.has(c))) visCols.push(c); }
  if(!visCols.length && usedCols.size) visCols.push(...[...usedCols].sort((a,x)=>a-x));
  const popRows = [...popSet].sort((a,x)=>a-x), part = String(b.address_ref || b.block_id || '').split(':')[0];
  if((t.hidden_cols||[]).length || t.print_area){
    const meta = document.createElement('div'); meta.className = 'tbl-meta';
    meta.textContent = [(t.hidden_cols||[]).length?`Скрытых столбцов: ${t.hidden_cols.length}`:'', t.print_area?`Область печати: ${t.print_area}`:''].filter(Boolean).join(' · ');
    card.appendChild(meta);
  }
  const wrap = document.createElement('div'); wrap.className = 'tbl-wrap';
  const tbl = document.createElement('table'); tbl.className = 'grid';
  const htr = document.createElement('tr');
  const h0 = document.createElement('th'); h0.className = 'col-hdr'; h0.textContent = '№'; htr.appendChild(h0);
  for(const vc of visCols){ const th = document.createElement('th'); th.className = 'col-hdr'; th.textContent = colLetters(vc); htr.appendChild(th); }
  tbl.appendChild(htr);
  const spanCount = visCols.length + 1;
  const appendBand = (band) => {
    const bkey = `${b.block_id}:${band.row_start}-${band.row_end}`;
    const btr = document.createElement('tr'), btd = document.createElement('td');
    btd.colSpan = spanCount; btd.className = 'band-cell';
    const exp = state.expandedBands.get(bkey);
    const lbl = document.createElement('span');
    lbl.textContent = `${exp?'▾':'▸'} Скрыто ${band.row_count} строк (${band.row_start+1}–${band.row_end+1}): ${band.nonzero_count||0} ненулевых, ${band.error_count||0} ошибок `;
    const btn = document.createElement('button'); btn.type = 'button'; btn.textContent = exp ? 'Свернуть' : 'Показать';
    btn.onclick = async () => {
      if(state.expandedBands.has(bkey)){ state.expandedBands.delete(bkey); renderDoc(); return; }
      try {
        const res = await api(`/v1/review/documents/${encodeURIComponent(cur.doc_id)}/hidden-rows?part=${encodeURIComponent(part)}&row_start=${band.row_start}&row_end=${band.row_end}&limit=1000`);
        state.expandedBands.set(bkey, res); renderDoc();
      } catch(e){ msg(e.message, true); }
    };
    btd.append(lbl, btn); btr.appendChild(btd); tbl.appendChild(btr);
    if(exp && Array.isArray(exp.rows)){
      for(const er of exp.rows){
        const rtr = document.createElement('tr'); rtr.className = 'hidden-exp';
        const rnum = document.createElement('td'); rnum.className = 'row-num'; rnum.textContent = String(er.row + 1); rtr.appendChild(rnum);
        const cmap = new Map((er.cells||[]).map(x=>[x.col, x]));
        for(const vc of visCols){ const td = document.createElement('td'); td.textContent = (cmap.get(vc)||{}).text || ''; rtr.appendChild(td); }
        tbl.appendChild(rtr);
      }
    }
  };
  let bi = 0;
  for(const r of popRows){
    while(bi < bands.length && bands[bi].row_start < r){ appendBand(bands[bi]); bi++; }
    const tr = document.createElement('tr');
    const rnum = document.createElement('td'); rnum.className = 'row-num'; rnum.textContent = String(r + 1); tr.appendChild(rnum);
    for(let vi=0; vi<visCols.length; vi++){
      const c = visCols[vi], cell = map.get(`${r}:${c}`);
      if(!cell){ tr.appendChild(document.createElement('td')); continue; }
      const td = document.createElement('td');
      const cs = cell.colspan || 1;
      if(cell.rowspan>1) td.rowSpan = cell.rowspan;
      if(cs>1){ let eff = 0; while(vi+eff<visCols.length && visCols[vi+eff]<c+cs) eff++; if(eff>1){ td.colSpan = eff; vi += eff-1; } }
      if(cell.critical) td.classList.add('crit');
      if(cell.value_state){ const sc = safeClass(cell.value_state); if(sc) td.classList.add('st-'+sc); }
      td.textContent = cell.text || ''; td.contentEditable = 'true'; td.title = `${cell.address_ref||''} ${cell.value_state||''}`;
      td.oninput = ()=>{ cell.text = td.textContent; recordEdit({page:pg.page, block_id:b.block_id, field:'cell_text', row:cell.row, col:cell.col, value:td.textContent}); };
      tr.appendChild(td);
    }
    tbl.appendChild(tr);
  }
  while(bi < bands.length){ appendBand(bands[bi]); bi++; }
  wrap.appendChild(tbl); card.appendChild(wrap);
}
async function renderDoc(){
  const cur = state.cur; if(!cur) return;
  const snap = cur.snapshot; const pages = snap.pages || [];
  const pg = pages[state.pageIdx] || {page:1, width_mpt:595000, height_mpt:842000, blocks:[]};
  $('curTitle').textContent = `${String(cur.doc_id||'')} (${String(cur.format||'')})`;
  $('curStatus').textContent = String(snap.status||'');
  $('curStatus').className = 'pill ' + safeClass(snap.status);
  const prov = snap.provenance || {};
  $('curModel').textContent = `${prov.generator||''} · ${prov.model||''}${prov.reviewer?' · rev:'+prov.reviewer:''}`;
  $('pageLabel').textContent = `Стр. ${pg.page} / ${pages.length}`;

  const left = $('paneLeft'); left.replaceChildren();
  const useOfficeRender = isOfficeDoc(cur);
  if(cur.is_visual || useOfficeRender){
    const stage = document.createElement('div'); stage.className = 'page-stage';
    const img = document.createElement('img');
    const targetPno = useOfficeRender ? state.printPage : pg.page;
    const renderUrl = `/v1/review/documents/${encodeURIComponent(cur.doc_id)}/pages/${targetPno}/render?dpi=150`;
    loadVisualImg(img, renderUrl).catch(e=>msg(e.message, true));
    stage.appendChild(img);
    const ovPage = (state.overlays && Array.isArray(state.overlays.pages)) ? state.overlays.pages.find(p=>p.page===targetPno) : null;
    const w = (ovPage && ovPage.width_mpt) || pg.width_mpt || 1;
    const h = (ovPage && ovPage.height_mpt) || pg.height_mpt || 1;
    const boxes = (ovPage && ovPage.boxes) ? ovPage.boxes : (cur.is_visual ? (pg.blocks||[]) : []);
    for(const b of boxes){
      const bb = b.bbox || [0,0,0,0];
      const div = document.createElement('div');
      div.className = 'bbox ' + safeClass(b.role) + (state.selectedBlock===b.block_id?' selected':'') + (state.hoveredBlock===b.block_id?' hovered':'');
      div.dataset.bid = String(b.block_id||'');
      const rowInfo = (b.row !== null && b.row !== undefined) ? ` · стр.${b.row + 1}` : '';
      div.title = `${String(b.role||'')}: ${String(b.block_id||'')}${rowInfo}`;
      div.style.left = (bb[0]/w*100)+'%'; div.style.top = (bb[1]/h*100)+'%';
      div.style.width = Math.max(0.5,(bb[2]-bb[0])/w*100)+'%';
      div.style.height = Math.max(0.5,(bb[3]-bb[1])/h*100)+'%';
      div.onmouseenter = ()=>hoverBlock(b.block_id);
      div.onmouseleave = ()=>hoverBlock(null);
      div.onclick = ()=>{
        if(b.snapshot_page && b.snapshot_page !== pg.page){
          const idx = pages.findIndex(p=>p.page===b.snapshot_page);
          if(idx>=0){ state.pageIdx = idx; state.selectedBlock = b.block_id; renderDoc(); return; }
        }
        selectBlock(b.block_id);
      };
      stage.appendChild(div);
    }
    left.appendChild(stage);
  } else if(isTextDoc(cur)) {
    const pre = document.createElement('pre'); pre.className = 'raw';
    pre.textContent = 'Загрузка оригинала...';
    left.appendChild(pre);
    const url = '/v1/review/documents/'+encodeURIComponent(cur.doc_id)+'/original';
    fetch(url, {headers: authHeaders()}).then(r=>{
      if(!r.ok) throw new Error('HTTP '+r.status);
      return r.text();
    }).then(txt=>{
      if(state.cur && state.cur.doc_id===cur.doc_id) pre.textContent = txt;
    }).catch(e=>{ pre.textContent = 'Ошибка загрузки: '+e.message; });
  } else {
    const bn = document.createElement('div'); bn.className = 'banner';
    const fStrong = document.createElement('strong'); fStrong.textContent = String(cur.format||'');
    const pStrong = document.createElement('strong'); pStrong.textContent = String(pg.page);
    bn.append('Формат ', fStrong, ': нажмите «Скачать оригинал», чтобы открыть рядом в Excel/LibreOffice.', document.createElement('br'), 'Показана часть/лист ', pStrong, ` из ${pages.length}.`);
    left.appendChild(bn);
  }

  const right = $('paneRight'); right.replaceChildren();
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
  const allBlocks = pg.blocks || [];
  const hiddenCount = allBlocks.filter(b => b.visibility === 'hidden').length;
  const hBtn = $('btnToggleHidden');
  hBtn.hidden = hiddenCount === 0;
  hBtn.textContent = `Скрытые (${hiddenCount}): ${state.showHidden ? 'ВКЛ' : 'ВЫКЛ'}`;
  for(const b of allBlocks){
    if(b.visibility === 'hidden' && !state.showHidden) continue;
    const card = document.createElement('div');
    card.className = 'block-card' + (state.selectedBlock===b.block_id?' selected':'') + (state.hoveredBlock===b.block_id?' hovered':'');
    card.dataset.bid = String(b.block_id||'');
    card.onmouseenter = ()=>hoverBlock(b.block_id);
    card.onmouseleave = ()=>hoverBlock(null);
    const hdr = document.createElement('div'); hdr.className = 'block-hdr';
    const leftSpan = document.createElement('span');
    for(const t of [b.role, b.criticality, b.visibility!=='visible'?b.visibility:'', b.value_state||''].filter(Boolean)){
      const badge = document.createElement('span');
      badge.className = 'badge ' + safeClass(t);
      badge.textContent = String(t);
      leftSpan.appendChild(badge);
    }
    const addrCode = document.createElement('code');
    addrCode.textContent = String(b.address_ref || b.block_id || '');
    leftSpan.appendChild(addrCode);
    const rightSpan = document.createElement('span');
    rightSpan.textContent = String(b.block_id || '');
    hdr.append(leftSpan, rightSpan);
    hdr.onclick = ()=>selectBlock(b.block_id);
    card.appendChild(hdr);
    if(b.table && Array.isArray(b.table.cells)){
      renderSparseTable(cur, pg, b, card);
    } else {
      const ta = document.createElement('textarea'); ta.className = 'block-text';
      ta.value = b.text || '';
      ta.oninput = ()=>{ b.text = ta.value; recordEdit({page:pg.page, block_id:b.block_id, field:'text', value:ta.value}); };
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
$('btnPrevPage').onclick = ()=>{
  if(!state.cur) return;
  if(isOfficeDoc(state.cur)){ if(state.printPage>1){ state.printPage--; renderDoc(); } return; }
  if(state.pageIdx>0){ state.pageIdx--; renderDoc(); }
};
$('btnNextPage').onclick = ()=>{
  if(!state.cur) return;
  if(isOfficeDoc(state.cur)){
    const maxP = (state.overlays && state.overlays.total_pages) || 1;
    if(state.printPage<maxP){ state.printPage++; renderDoc(); }
    return;
  }
  if(state.pageIdx<state.cur.snapshot.pages.length-1){ state.pageIdx++; renderDoc(); }
};
$('btnToggleHidden').onclick = ()=>{ state.showHidden = !state.showHidden; renderDoc(); };
$('btnToggleJson').onclick = ()=>{ state.showJson = !state.showJson; renderDoc(); };
$('btnDownload').onclick = async ()=>{
  if(!state.cur) return;
  const url = '/v1/review/documents/'+encodeURIComponent(state.cur.doc_id)+'/original';
  if(!AUTH_TOKEN){ window.location.assign(url); return; }
  try {
    const r = await fetch(url, {headers: authHeaders()});
    if(!r.ok) throw new Error('HTTP '+r.status);
    const blob = await r.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = String(state.cur.doc_id || 'original');
    a.click();
    setTimeout(()=>URL.revokeObjectURL(a.href), 2000);
  } catch(e){ msg(e.message, true); }
};
async function submitReview(status){
  const cur = state.cur;
  if(!cur || $('workspace').inert) return;
  if(!cur.revision) return msg('Нужна актуальная версия снимка. Откройте документ заново.', true);
  if(status && state.edits.length) return msg('Сначала сохраните правки и сверьте документ заново.', true);
  if(!status && !state.edits.length) return msg('Нет правок');
  const reviewer = $('reviewer').value.trim(); if(!reviewer) return msg('Укажите имя ревьюера', true);
  const action = status ? 'status' : 'amendments';
  const body = status ? {status, reviewer, review_scope: status==='gold_verified' ? 'individual' : undefined} : {reviewer, edits:state.edits};
  $('workspace').inert = true;
  try {
    await api(`/v1/review/documents/${encodeURIComponent(cur.doc_id)}/${action}`, {
      method:'POST', headers:{'Content-Type':'application/json','If-Match':cur.revision}, body:JSON.stringify(body),
    });
    state.edits = []; cur.revision = null;
  } catch(e){ return msg(e.message, true); } finally { $('workspace').inert = false; }
  await openDoc(cur.doc_id);
}
$('btnSave').onclick = ()=>submitReview();
$('btnApprove').onclick = ()=>submitReview('gold_verified');
$('btnDispute').onclick = ()=>submitReview('disputed');
loadList();
</script>
</body>
</html>
"""


def render_review_ui_html(*, auth_token: str | None = None, csp_nonce: str | None = None) -> str:
    """Render XSS-safe Review Studio HTML with optional escaped auth token and CSP nonce."""
    safe_token = html.escape(auth_token or "", quote=True)
    nonce_attr = f' nonce="{html.escape(csp_nonce, quote=True)}"' if csp_nonce else ""
    return _REVIEW_UI_TEMPLATE.replace("__AUTH_TOKEN__", safe_token).replace("__CSP_NONCE_ATTR__", nonce_attr)


REVIEW_UI_HTML: str = render_review_ui_html()

__all__ = ["REVIEW_UI_HTML", "render_review_ui_html"]
