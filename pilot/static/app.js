'use strict';
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const NEXT = { recu: 'en_traitement', en_traitement: 'vise', vise: 'signe', signe: 'archive' };
const LABEL = { recu: 'Reçu', en_traitement: 'En traitement', vise: 'Visé',
                signe: 'Signé', archive: 'Archivé', rejete: 'Rejeté' };

/* ── Onglets ─────────────────────────────────────────────── */
document.querySelectorAll('.tab').forEach((t) => t.addEventListener('click', () => {
  document.querySelectorAll('.tab').forEach((x) => x.classList.remove('active'));
  document.querySelectorAll('.panel').forEach((x) => x.classList.remove('active'));
  t.classList.add('active');
  $('#' + t.dataset.tab).classList.add('active');
  if (t.dataset.tab === 'tableau') loadDashboard();
}));

const api = async (path, opts = {}) => {
  const r = await fetch(path, opts);
  const ct = r.headers.get('content-type') || '';
  if (!r.ok) {
    let m = r.status + ' ' + r.statusText;
    if (ct.includes('json')) { try { m = (await r.json()).erreur || m; } catch (e) {} }
    throw new Error(m);
  }
  return ct.includes('json') ? r.json() : r.text();
};

/* ── Poids réel de l'application (argument « bande passante ») ── */
(async () => {
  try {
    const files = ['/static/app.css', '/static/app.js'];
    const page = await api('/');
    let bytes = new TextEncoder().encode(page).length;
    for (const f of files) {
      const t = await api(f);
      bytes += new TextEncoder().encode(t).length;
    }
    const kb = (bytes / 1024).toFixed(1);
    $('#net-size').textContent = kb + ' Ko au total';
    $('#footer-boot').textContent = 'Interface complète : ' + kb + ' Ko';
  } catch (e) { $('#net-size').textContent = '—'; }
})();

/* ── Recherche ───────────────────────────────────────────── */
$('#search-form').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const q = $('#q').value.trim();
  const c = $('#classif').value;
  const box = $('#results');
  if (!q) { box.innerHTML = ''; return; }
  box.innerHTML = '<p class="hint">Recherche…</p>';
  try {
    const data = await api('/api/search?q=' + encodeURIComponent(q) + '&hab=' + c);
    if (!data.resultats.length) {
      box.innerHTML = '<p class="hint">Aucun document ne correspond à « ' + esc(q) + ' ».</p>';
      return;
    }
    box.innerHTML = data.resultats.map((d) => docCard(d, d.extrait)).join('');
  } catch (e) { box.innerHTML = '<p class="msg err">' + esc(e.message) + '</p>'; }
});

const docCard = (d, extrait) => `
  <article class="doc">
    <h3>${esc(d.title)}</h3>
    <div class="ref">${esc(d.reference || '—')}</div>
    <div class="meta">
      <span class="badge ${esc(d.classification)}">${esc(d.classification)}</span>
      <span class="badge status">${esc(LABEL[d.status] || d.status)}</span>
      <span>${esc(d.correspondent || '')}</span>
      <span>${esc((d.doc_date || '').slice(0, 10))}</span>
      ${d.has_file || d.size_bytes ? '<span>🔒 SHA‑256</span>' : ''}
    </div>
    ${extrait ? `<div class="extrait">${extrait}</div>` : ''}
  </article>`;

/* ── Dépôt ───────────────────────────────────────────────── */
$('#depot-form').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const msg = $('#depot-msg');
  msg.className = 'msg';
  msg.textContent = 'Enregistrement…';
  const payload = {
    title: f.title.value, reference: f.reference.value || null,
    doc_type: f.doc_type.value, correspondent: f.correspondent.value || null,
    doc_date: f.doc_date.value || null, classification: f.classification.value,
    body: f.body.value || null, actor: 'agent.web',
  };
  try {
    const rec = await api('/api/records', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const file = f.file.files[0];
    if (file) {
      const buf = await file.arrayBuffer();
      await api('/api/records/' + rec.id + '/file', {
        method: 'POST',
        headers: { 'X-Filename': encodeURIComponent(file.name), 'X-Actor': 'agent.web' },
        body: buf,
      });
    }
    msg.textContent = 'Enregistré : ' + rec.reference + (file ? ' (empreinte SHA‑256 calculée)' : '');
    f.reset();
  } catch (e) { msg.className = 'msg err'; msg.textContent = e.message; }
});

/* ── Tableau de bord + circuit ───────────────────────────── */
async function loadDashboard() {
  try {
    const s = await api('/api/stats');
    const st = s.par_statut || {};
    $('#stats').innerHTML = [
      ['Documents', s.documents],
      ['Volume', (s.volume_octets / 1024).toFixed(1) + ' Ko'],
      ['À traiter', st.recu || 0],
      ['Visés', st.vise || 0],
      ['Signés', st.signe || 0],
      ['Entrées journal', s.piste_audit],
    ].map(([k, v]) => `<div class="stat"><b>${v}</b><span>${k}</span></div>`).join('');

    const data = await api('/api/records');
    $('#record-list').innerHTML = data.resultats.map((d) => {
      const nxt = NEXT[d.status];
      return docCard(d) + (nxt ? `<div class="actions">
        <button data-id="${d.id}" data-to="${nxt}">Passer à « ${LABEL[nxt]} »</button>
      </div>` : '');
    }).join('') || '<p class="hint">Aucun document.</p>';

    document.querySelectorAll('.actions button').forEach((b) => b.addEventListener('click', async () => {
      try {
        await api('/api/records/' + b.dataset.id + '/transitions', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ vers: b.dataset.to, actor: 'agent.web' }),
        });
        loadDashboard();
      } catch (e) { alert(e.message); }
    }));
  } catch (e) { $('#record-list').innerHTML = '<p class="msg err">' + esc(e.message) + '</p>'; }
}

/* ── Synchronisation différentielle ──────────────────────── */
$('#sync-btn').addEventListener('click', async () => {
  const msg = $('#sync-msg');
  msg.className = 'msg';
  msg.textContent = 'Synchronisation…';
  try {
    const since = $('#sync-since').value || '1970-01-01T00:00:00Z';
    const r = await api('/api/sync?since=' + encodeURIComponent(since));
    const bytes = new TextEncoder().encode(JSON.stringify(r)).length;
    $('#sync-since').value = r.cursor;
    msg.textContent = r.count + ' document(s) modifié(s) · ' + (bytes / 1024).toFixed(1) +
      ' Ko transférés · curseur ' + r.cursor;
  } catch (e) { msg.className = 'msg err'; msg.textContent = e.message; }
});

/* ── Vérification d'intégrité ────────────────────────────── */
$('#hash-btn').addEventListener('click', async () => {
  const out = $('#hash-out');
  out.textContent = '…';
  try {
    const id = $('#hash-id').value;
    const r = await api('/api/records/' + id + '/audit');
    const d = await api('/api/records/' + id);
    out.textContent = 'Référence : ' + d.reference +
      '\nSHA‑256 : ' + (d.sha256 || '(aucun fichier)') +
      '\nVersion : ' + d.version + ' · Maj : ' + d.updated_at + '\n\n' +
      r.piste.map((a) => a.at + '  ' + a.action + '  par ' + a.actor).join('\n');
  } catch (e) { out.textContent = e.message; }
});
