'use strict';
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const NEXT = { recu: 'en_traitement', en_traitement: 'vise', vise: 'signe', signe: 'archive' };
const LABEL = { recu: 'Reçu', en_traitement: 'En traitement', vise: 'Visé',
                signe: 'Signé', archive: 'Archivé', rejete: 'Rejeté' };

/* ── Session : l'identité vient du serveur, pas du client ── */
initialiserSession().then((u) => { appliquerDroits(u); }).catch(() => {});

/* ── Onglets ─────────────────────────────────────────────── */
document.querySelectorAll('.tab').forEach((t) => t.addEventListener('click', () => {
  document.querySelectorAll('.tab').forEach((x) => x.classList.remove('active'));
  document.querySelectorAll('.panel').forEach((x) => x.classList.remove('active'));
  t.classList.add('active');
  $('#' + t.dataset.tab).classList.add('active');
  if (t.dataset.tab === 'tableau') loadDashboard();
  if (t.dataset.tab === 'parapheur') loadParapheur();
  if (t.dataset.tab === 'reseau') loadReseau();
  if (t.dataset.tab === 'courrier') loadCourrier();
  if (t.dataset.tab === 'taxonomie') loadTaxonomie();
}));

const api = async (path, opts = {}) => {
  const r = await fetch(path, Object.assign({ credentials: 'same-origin' }, opts));
  if (r.status === 401 && !path.startsWith('/api/auth/')) { afficherConnexion(); }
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

/* ── Le circuit, dessiné ─────────────────────────────────────
   Cinq étapes, toujours les mêmes, toujours dans le même ordre : l'agent
   voit d'un coup d'œil ce qui est fait et ce qui reste, sans lire une
   étiquette « visé » et deviner ce qu'elle implique. Le serveur décide de
   l'état de chaque étape ; l'affichage ne fait que le rendre. */
const ETAPES = [
  ['recu', 'Reçu'], ['en_traitement', 'En traitement'], ['vise', 'Visé'],
  ['signe', 'Signé'], ['archive', 'Archivé'],
];

const filChaine = (chaine) => {
  if (!chaine || !chaine.etapes) return '';
  if (chaine.rejete) {
    // une seule croix : répéter ✗ sur les quatre étapes restantes dirait
    // « quatre échecs » là où il n'y a qu'une décision
    return `<div class="chaine rejete" title="Ce document a été rejeté">
      <span class="etape fait"><i>✓</i>Reçu</span><span class="fleche">→</span>
      <span class="etape hors"><i>✗</i>Rejeté</span>
      <span class="attente">${esc(chaine.attente || '')}</span></div>`;
  }
  const morceaux = [];
  ETAPES.forEach(([cle, libelle], i) => {
    const etat = (chaine.etapes.find((x) => x.cle === cle) || {}).etat || 'a_venir';
    const titre = etat === 'courant' ? 'Étape en cours'
                : etat === 'fait' ? 'Fait' : 'À venir';
    morceaux.push(
      `<span class="etape ${etat}" title="${titre}">` +
      `<i>${etat === 'fait' ? '✓' : etat === 'courant' ? '●' : i + 1}</i>` +
      `${libelle}</span>`);
    if (i < ETAPES.length - 1) morceaux.push('<span class="fleche">→</span>');
  });
  const reste = chaine.attente ? `<span class="attente">${esc(chaine.attente)}</span>` : '';
  return `<div class="chaine">${morceaux.join('')}${reste}</div>`;
};

/* Ce que la machine a pu lire de la pièce. Le silence serait le pire des
   états : un scan non lu n'est pas trouvable, et l'agent qui chercherait
   « Ogooué » dans un courrier scanné conclurait à tort qu'il n'existe pas.
   La pastille ne promet que ce qui a été fait. */
const pastilleTexte = (d) => {
  const etat = d.ocr_etat, voie = d.ocr_voie;
  if (!etat) return '';
  const p = (c, titre, mot) =>
    `<span class="${c}"${titre ? ` title="${titre}"` : ''}>${mot}</span>`;
  if (etat === 'fait') {
    if (voie === 'natif') return p('texte-lu', 'Le texte de la pièce est cherchable', '⌕ texte lu');
    if (voie === 'ocr') return p('texte-lu', 'Texte reconnu par OCR', '⌕ texte reconnu');
    if (voie === 'vide') return p('texte-vide', 'Aucun texte exploitable', '— sans texte');
    return '';
  }
  if (etat === 'sans_moteur')
    return p('texte-attente', "Scan non lu : le moteur OCR n'est pas installé sur ce serveur", '⌕ à océriser');
  if (etat === 'echec')
    return p('texte-echec', 'La lecture a échoué ; elle sera retentée', '⌕ lecture à repasser');
  if (etat === 'en_cours') return p('texte-attente', '', '⌕ lecture en cours…');
  if (etat === 'a_traiter') return p('texte-attente', 'En attente du travailleur', '⌕ à océriser');
  return '';
};

/* L'accusé sur la fiche : parti (à qui, quand) ou resté (pourquoi). */
const filAccuse = (accuses) => {
  if (!accuses || !accuses.length) return '';
  const libelle = { envoye: 'accusé envoyé', refuse: 'accusé non envoyé',
                    echec: 'accusé non parti', desactive: 'accusé non envoyé',
                    non_tente: 'accusé non tenté' };
  return '<div class="accuses">' + accuses.map((a) =>
    `<div class="accuse ${esc(a.etat || 'non_tente')}">` +
    `<b>${esc(libelle[a.etat] || a.etat || '?')}</b> · ${esc(a.destinataire || 'inconnu')} · ` +
    `${esc((a.envoye_le || a.recu_le || '').slice(0, 16).replace('T', ' '))}` +
    (a.motif ? ` · <span class="pourquoi">${esc(a.motif)}</span>` : '') +
    '</div>').join('') + '</div>';
};

const docCard = (d, extrait) => `
  <article class="doc">
    <h3>${esc(d.title)}</h3>
    <div class="ref">${esc(d.reference || '—')}</div>
    ${filChaine(d.chaine)}
    <div class="meta">
      <span class="badge ${esc(d.classification)}">${esc(d.classification)}</span>
      <span>${esc(d.correspondent || '')}</span>
      <span>${esc((d.doc_date || '').slice(0, 10))}</span>
      ${d.folder_path ? `<span class="dossier">📁 ${esc(d.folder_path)}</span>` : ''}
      ${d.has_file || d.size_bytes ? '<span>🔒 SHA‑256</span>' : ''}
      ${pastilleTexte(d)}
    </div>
    ${extrait ? `<div class="extrait">${extrait}</div>` : ''}
    ${filAccuse(d.accuses)}
    ${actionLien(d)}
    ${actionAgent(d)}
  </article>`;

/* Le greffier : il propose, l'agent décide. Chaque ligne montre la preuve,
   la confiance de la règle, et rien n'est écrit avant le clic. */
const LIBELLE_CHAMP = {
  doc_type: 'Type', reference_officielle: 'Réf. officielle',
  doc_date: 'Date', montant: 'Montant', correspondent: 'Correspondant',
  resume: 'Résumé',
};

const actionAgent = (d) => `
  <div class="greffier" data-id="${d.id}">
    <button class="btn-greffier" data-id="${d.id}">✍️ Lire la pièce</button>
    <div class="greffier-sortie" hidden></div>
  </div>`;

const dessinerGreffier = (racine, r) => {
  const props = r.propositions || [];
  const loin = (r.distant && r.distant.propositions) || [];
  if (!props.length && !loin.length) {
    racine.innerHTML = `<p class="greffier-vide">Le greffier n'a rien su lire
      dans cette pièce${r.motif ? ' — ' + esc(r.motif) : ''}. Les champs se
      remplissent à la main.</p>`;
    racine.hidden = false;
    return;
  }
  const ligne = (p, source) => `
    <label class="prop">
      <input type="checkbox" data-champ="${esc(p.champ)}"
             data-source="${source}" ${p.confiance >= 0.5 ? 'checked' : ''}>
      <span class="prop-champ">${esc(LIBELLE_CHAMP[p.champ] || p.champ)}</span>
      <span class="prop-valeur">${esc(p.valeur)}</span>
      <span class="prop-conf ${p.confiance >= 0.75 ? 'sure' :
        p.confiance >= 0.5 ? 'moyenne' : 'faible'}"
        title="confiance dans la règle">${Math.round(p.confiance * 100)} %</span>
      <span class="prop-source">« ${esc(p.source)} »</span>
      <span class="prop-regle">${esc(p.regle)}</span>
    </label>`;
  let html = '<div class="props">' + props.map((p) => ligne(p, 'local')).join('') + '</div>';
  if (loin.length) {
    html += `<p class="greffier-distant">Modèle distant
      (${esc(r.distant.modele || 'non nommé')}) — vérifiez la citation.</p>
      <div class="props distantes">${loin.map((p) => ligne(p, 'distant')).join('')}</div>`;
  }
  html += `<div class="greffier-pied">
    <button class="btn-appliquer">Appliquer la sélection</button>
    <span class="greffier-bilan"></span></div>`;
  if (r.doublons && r.doublons.length) {
    html += `<div class="doublons"><strong>Doublon probable :</strong> ` +
      r.doublons.map((x) =>
        `n° ${x.id} — ${esc(x.title)} (${esc(x.reference || 'sans référence')})`
      ).join(', ') + '</div>';
  }
  racine.innerHTML = html;
  racine.hidden = false;
};

/* ── Lien permanent pour l'ERP ───────────────────────────────
   Deux formes, décidées par le serveur :

     document public  → un lien ouvert : rien à saisir, c'est ce qui convient
                        à une circulaire ou à un arrêté ;
     tout le reste    → un lien protégé par un code : l'adresse circule
                        (sauvegardes, journaux du proxy, exports Sage), mais
                        elle seule n'ouvre rien.

   Le geste est réservé aux viseurs ; c'est le serveur qui tranche, et
   l'affichage ne fait que ne pas proposer l'impossible. */
const actionLien = (d) => {
  if ((window.KELI_NIVEAU ?? 0) < 2) return '';
  return `<div class="lien-erp">
      <button class="btn-lien" data-id="${d.id}">🔗 Lien pour l'ERP</button>
      <span class="lien-sortie"></span>
    </div>`;
};

/* Copie dans le presse-papiers, avec repli par sélection : en http (et non
   https), l'API clipboard est refusée par le navigateur. */
const copier = async (texte, el) => {
  try {
    await navigator.clipboard.writeText(texte);
    el.textContent = 'Copié';
  } catch (_) {
    const plage = document.createRange();
    plage.selectNodeContents(el.previousElementSibling);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(plage);
    el.textContent = 'Sélectionné — Ctrl+C';
  }
};

document.addEventListener('click', async (ev) => {
  const btn = ev.target.closest('.btn-lien');
  if (!btn) return;
  const sortie = btn.parentElement.querySelector('.lien-sortie');
  btn.disabled = true;
  sortie.innerHTML = '<em>Création du lien…</em>';
  try {
    const r = await api(`/api/records/${btn.dataset.id}/liens`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ libelle: 'lien ERP' }),
    });
    const protege = r.protection === 'code';
    let html =
      '<code class="url-lien">' + esc(r.url) + '</code>' +
      '<button class="btn-copier" data-quoi="url">Copier l\'adresse</button>';
    if (protege) {
      html += '<div class="code-lien"><span class="tag-code">Code d\'accès</span>' +
        '<code class="code-valeur">' + esc(r.code) + '</code>' +
        '<button class="btn-copier" data-quoi="code">Copier</button></div>' +
        '<span class="note-lien">Transmettez l\'adresse <b>et</b> ce code au ' +
        'destinataire : il ne s\'affiche qu\'une fois, et sans lui la pièce ' +
        'reste fermée. Dix erreurs verrouillent le lien — il faudra en refaire un.</span>';
    } else {
      html += '<span class="note-lien">Collez cette adresse dans le champ pièce ' +
        'jointe de l\'écriture Sage ou SAP. Elle reste valable après un ' +
        'renommage ou un reclassement.</span>';
    }
    html += '<span class="note-journal">' +
      '<a href="#" class="voir-journal">Voir les consultations</a></span>';
    sortie.innerHTML = html;
    sortie.querySelectorAll('.btn-copier').forEach((b) => {
      b.addEventListener('click', () =>
        copier(b.dataset.quoi === 'code' ? r.code : r.url, b));
    });
    sortie.querySelector('.voir-journal').addEventListener('click', async (e) => {
      e.preventDefault();
      const j = await api(`/api/records/${btn.dataset.id}/liens`);
      const ligne = (j.liens || []).find((l) => l.id === r.id) || { journal: [] };
      const entrees = (ligne.journal || []);
      e.target.parentElement.innerHTML = entrees.length
        ? '<b>Consultations</b><ul class="journal-lien">' + entrees.map((c) =>
            `<li>${esc(c.at.slice(0, 16).replace('T', ' '))} · ${esc(c.ip)} · ${esc(c.acteur)}</li>`
          ).join('') + '</ul>'
        : '<em>Aucune consultation pour l\'instant.</em>';
    });
  } catch (err) {
    sortie.innerHTML = '<em>' + esc(err.message || 'lien impossible') + '</em>';
  } finally {
    btn.disabled = false;
  }
});

/* Le greffier : lire, montrer, laisser choisir, appliquer. */
document.addEventListener('click', async (ev) => {
  const btn = ev.target.closest('.btn-greffier');
  if (!btn) return;
  const boite = btn.closest('.greffier');
  const sortie = boite.querySelector('.greffier-sortie');
  btn.disabled = true;
  sortie.hidden = false;
  sortie.innerHTML = '<em>Lecture de la pièce…</em>';
  try {
    const r = await api(`/api/records/${btn.dataset.id}/propositions`);
    dessinerGreffier(sortie, r);
  } catch (err) {
    sortie.innerHTML = '<em>' + esc(err.message || 'lecture impossible') + '</em>';
  } finally {
    btn.disabled = false;
  }
});

document.addEventListener('click', async (ev) => {
  const btn = ev.target.closest('.btn-appliquer');
  if (!btn) return;
  const boite = btn.closest('.greffier-sortie');
  const bilan = btn.parentElement.querySelector('.greffier-bilan');
  const cases = [...boite.querySelectorAll('.prop input:checked')];
  if (!cases.length) {
    bilan.textContent = 'Cochez au moins un champ.';
    return;
  }
  btn.disabled = true;
  bilan.textContent = 'Application…';
  try {
    const r = await api(`/api/records/${btn.dataset.id}/propositions`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        acceptes: cases.map((c) => c.dataset.champ),
        source: cases.some((c) => c.dataset.source === 'distant') ? 'distant' : 'local',
      }),
    });
    const n = (r.appliques || []).length;
    bilan.innerHTML = n
      ? `✔ ${n} champ${n > 1 ? 's' : ''} appliqué${n > 1 ? 's' : ''} — ` +
        (r.appliques || []).map((c) =>
          `<b>${esc(LIBELLE_CHAMP[c.champ] || c.champ)}</b> : ${esc(c.apres)}`
        ).join(', ')
      : 'Rien à changé : les champs étaient déjà en place.';
    cases.forEach((c) => { c.checked = false; });
    // la fiche affichée est périmée : on la recharge sans déplacer l'agent
    if (n && typeof loadDashboard === 'function') {
      const y = window.scrollY;
      await loadDashboard();
      window.scrollTo(0, y);
    }
  } catch (err) {
    bilan.textContent = err.message || 'application impossible';
  } finally {
    btn.disabled = false;
  }
});

/* ── Taxonomie : écran d'administration ───────────────────── */
async function loadTaxonomie() {
  const box = $('#types-liste');
  const annee = new Date().getFullYear();
  try {
    const d = await api('/api/types');
    const types = d.types || [];
    box.innerHTML = types.map((t) => `
      <div class="type-ligne${t.actif ? '' : ' inactif'}" data-code="${esc(t.code)}">
        <div class="type-lib">
          <strong>${esc(t.libelle)}</strong>
          <em>${esc(t.prefixe)}/${annee}/${String(t.numero).padStart(4, '0')}</em>
        </div>
        <input class="type-prefixe" value="${esc(t.prefixe)}" maxlength="8"
               aria-label="Préfixe de ${esc(t.libelle)}">
        <button class="type-actif" data-actif="${t.actif}">
          ${t.actif ? 'Désactiver' : 'Réactiver'}
        </button>
      </div>`).join('') || '<p class="hint">Aucun type.</p>';

    box.querySelectorAll('.type-ligne').forEach((ligne) => {
      const code = ligne.dataset.code;
      ligne.querySelector('.type-actif').addEventListener('click', async (ev) => {
        const actif = ev.target.dataset.actif === '1';
        try {
          await api('/api/types/' + code, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ actif: !actif }),
          });
          loadTaxonomie();
          chargerTypes();
        } catch (e) { alert(e.message); }
      });
      ligne.querySelector('.type-prefixe').addEventListener('change', async (ev) => {
        try {
          await api('/api/types/' + code, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ prefixe: ev.target.value.trim() }),
          });
          loadTaxonomie();
        } catch (e) { alert(e.message); loadTaxonomie(); }
      });
    });
  } catch (e) { box.innerHTML = '<p class="msg err">' + esc(e.message) + '</p>'; }
}

$('#type-form').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const msg = $('#type-msg');
  msg.className = 'msg';
  msg.textContent = 'Création…';
  try {
    const t = await api('/api/types', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        code: f.code.value.trim().toLowerCase(),
        libelle: f.libelle.value.trim(),
        prefixe: f.prefixe.value.trim() || null,
      }),
    });
    msg.textContent = 'Type « ' + t.libelle + ' » créé (préfixe ' + t.prefixe + ').';
    f.reset();
    loadTaxonomie();
    chargerTypes();
  } catch (e) { msg.className = 'msg err'; msg.textContent = e.message; }
});

/* ── Taxonomie : les types sont ceux que l'administration a retenus ── */
async function chargerTypes() {
  const select = $('#depot-type');
  if (!select) return;
  try {
    const d = await api('/api/types');
    const actifs = (d.types || []).filter((t) => t.actif);
    select.innerHTML = actifs.map((t) =>
      '<option value="' + esc(t.code) + '">' + esc(t.libelle) + '</option>').join('');
  } catch (e) { /* le formulaire reste utilisable avec les valeurs par défaut */ }
}
chargerTypes();

/* ── Dépôt ───────────────────────────────────────────────── */
$('#depot-form').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const msg = $('#depot-msg');
  msg.className = 'msg';
  msg.textContent = 'Enregistrement…';
  const payload = {
    title: f.title.value, reference: (f.reference && f.reference.value) || null,
    doc_type: f.doc_type.value,
    correspondent: (f.correspondent && f.correspondent.value) || null,
    doc_date: (f.doc_date && f.doc_date.value) || null,
    classification: f.classification ? f.classification.value : 'interne',
    body: (f.body && f.body.value) || null,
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
        headers: { 'X-Filename': encodeURIComponent(file.name) },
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
          body: JSON.stringify({ vers: b.dataset.to }),
        });
        loadDashboard();
      } catch (e) { alert(e.message); }
    }));
  } catch (e) { $('#record-list').innerHTML = '<p class="msg err">' + esc(e.message) + '</p>'; }
}

/* ── Boîte aux lettres ───────────────────────────────────── */
async function loadCourrier() {
  const boite = $('#courrier-etat');
  const texte = $('#courrier-texte');
  try {
    const d = await api('/api/courriels');
    loadAccuses();
    const b = d.boite || {};
    if (b.active) {
      boite.className = 'etat-courrier actif';
      texte.textContent = 'Relève active sur ' + b.hote + ' / ' + b.dossier +
        ' · ' + b.messages + ' message(s), ' + b.documents + ' document(s)';
    } else {
      boite.className = 'etat-courrier inactif';
      texte.textContent = b.message || 'Relève non configurée — import .eml disponible';
    }
    if (b.dernier_erreur) texte.textContent += ' · dernier incident : ' + b.dernier_erreur;

    const recents = d.recents || [];
    $('#courrier-liste').innerHTML = recents.length ? recents.map((c) =>
      '<div class="courriel' + (c.ignore ? ' ignore' : '') + '">' +
        '<div class="courriel-exp">' + esc(c.expediteur || 'inconnu') + '</div>' +
        '<div class="courriel-suj">' + esc(c.sujet || '(sans objet)') + '</div>' +
        '<div class="courriel-dat">' + esc((c.recu_le || '').slice(0, 16).replace('T', ' ')) +
          (c.ignore ? ' · écarté : ' + esc(c.motif || '') : '') +
          (c.accuse_etat && c.accuse_etat !== 'envoye'
            ? ' · accusé : ' + esc(c.accuse_etat) : '') + '</div>' +
      '</div>').join('') : '<p class="hint">Aucun courriel relevé pour le moment.</p>';
  } catch (e) {
    boite.className = 'etat-courrier inactif';
    texte.textContent = e.message;
  }
}

$('#courrier-refresh').addEventListener('click', loadCourrier);

/* Accusés : le serveur décide. */
async function loadAccuses() {
  const carte = $('#accuse-card');
  // niveau 3 = administrateur : avant d'appeler, on sait qu'on n'a pas le
  // droit. Un 403 évité vaut mieux qu'un 403 expliqué dans une console.
  if (!carte || (window.KELI_NIVEAU ?? 0) < 3) return;
  try {
    const d = await api('/api/accuses');
    carte.hidden = false;
    const r = d.relais || {};
    const etat = $('#accuse-etat');
    const texte = $('#accuse-texte');
    if (r.actif) {
      etat.className = 'etat-courrier actif';
      texte.textContent = r.hote + ':' + r.port + ' · ' + r.securite +
        (r.authentifie ? ' · authentifié' : '') + ' · depuis ' + r.expediteur;
    } else {
      etat.className = 'etat-courrier inactif';
      texte.textContent = r.message || 'Relais non configuré';
    }
    $('#accuse-switch').checked = !!d.actif;
    const c = d.comptes || {};
    const noms = { envoye: 'envoyés', refuse: 'retenus', echec: 'en échec',
                   desactive: 'coupés', non_tente: 'non tentés' };
    $('#accuse-comptes').textContent = Object.keys(noms).filter((k) => c[k])
      .map((k) => c[k] + ' ' + noms[k]).join(' · ') || 'Aucun courriel traité.';
    // La file : ce qui attend un relais ou une reprise. Un échec n'est pas
    // une impasse, mais il faut le dire et donner le moyen d'agir.
    const f = d.file || {}, b = $('#accuse-reprendre');
    $('#accuse-file').textContent = f.en_echec
      ? f.en_echec + ' en échec · ' + (f.dues ? f.dues + ' à reprendre'
          : 'reprise programmée') + ' · ' + f.max_essais + ' essais (' +
        (f.delais_minutes || []).join('/', ) + ' min)' : '';
    // Le bouton reste proposé dès qu'il y a un échec, même si l'échéance
    // n'est pas encore due : l'administrateur qui vient de régler un relais
    // veut pouvoir vérifier tout de suite, sans attendre cinq minutes.
    b.hidden = !f.en_echec;
  } catch (e) {
    // 403 : la carte reste cachée ; l'agent n'a pas à voir un réglage
    if (!/403|refus/i.test(e.message)) {
      carte.hidden = false;
      $('#accuse-texte').textContent = e.message;
    }
  }
}

$('#accuse-refresh').addEventListener('click', loadAccuses);
$('#accuse-reprendre').addEventListener('click', async () => {
  const msg = $('#accuse-msg');
  msg.className = 'msg';
  msg.textContent = 'Reprise en cours…';
  try {
    const r = await api('/api/accuses/reprendre', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
    msg.textContent = r.envoyes + ' envoyé(s) · ' + r.encore_en_echec + ' encore en échec' +
      (r.abandonnes ? ' · ' + r.abandonnes + ' abandonné(s)' : '');
    loadAccuses();
  } catch (e) { msg.className = 'msg err'; msg.textContent = e.message; }
});
$('#accuse-switch').addEventListener('change', async (ev) => {
  const msg = $('#accuse-msg');
  msg.className = 'msg';
  const actif = ev.target.checked;
  msg.textContent = actif ? 'Activation…' : 'Coupure…';
  try {
    await api('/api/accuses/reglage', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ actif }),
    });
    msg.textContent = actif ? 'Les accusés repartent.' : 'Envoi des accusés suspendu.';
    loadAccuses();
  } catch (e) {
    msg.className = 'msg err';
    msg.textContent = e.message;
    ev.target.checked = !actif;      // l'écran ne doit pas mentir sur l'état
  }
});

$('#eml-form').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const msg = $('#eml-msg');
  const file = f.eml.files[0];
  if (!file) return;
  msg.className = 'msg';
  msg.textContent = 'Analyse du message…';
  try {
    const buf = await file.arrayBuffer();
    const r = await api('/api/courriels', {
      method: 'POST', headers: { 'Content-Type': 'message/rfc822' }, body: buf,
    });
    if (r.deja_vu) {
      msg.className = 'msg';
      msg.textContent = 'Message déjà enregistré : aucun doublon créé.';
    } else if (r.ignore) {
      msg.className = 'msg err';
      msg.textContent = 'Message écarté — ' + (r.motif || 'aucune pièce exploitable');
    } else {
      msg.textContent = r.documents.length + ' document(s) créé(s) : ' +
        r.documents.map((d) => d.reference).join(', ') +
        (r.motif ? ' · ' + r.motif : '');
    }
    f.reset();
    loadCourrier();
  } catch (e) { msg.className = 'msg err'; msg.textContent = e.message; }
});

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


/* ── Parapheur ───────────────────────────────────────────── */
let P_SELECTED = null;

async function loadParapheur() {
  const box = $('#p-list');
  box.innerHTML = '<p class="hint">Chargement…</p>';
  try {
    const data = await api('/api/parapheur/a-traiter');
    if (!data.documents.length) {
      box.innerHTML = '<p class="hint">Aucun document en attente de visa.</p>';
      return;
    }
    box.innerHTML = data.documents.map((d) => `
      <article class="doc" data-id="${d.id}">
        <h3>${esc(d.title)}</h3>
        <div class="ref">${esc(d.reference || '—')}</div>
        ${filChaine(d.chaine)}
        <div class="meta">
          <span class="badge status">${esc(LABEL[d.status] || d.status)}</span>
          <span>${d.visas} visa(s)</span>
        </div>
        <div class="actions">
          <button data-visa="${d.id}">Apposer un visa sur ce document</button>
          <button class="ghost" data-pdf="${d.id}">Annexe de visa</button>
          <button class="ghost" data-bord="${d.id}">Bordereau (QR)</button>
        </div>
      </article>`).join('');

    box.querySelectorAll('[data-visa]').forEach((b) => b.addEventListener('click', () => {
      P_SELECTED = b.dataset.visa;
      document.querySelectorAll('.doc').forEach((el) => el.classList.remove('selected'));
      b.closest('.doc').classList.add('selected');
      $('#p-msg').textContent = 'Document ' + P_SELECTED + ' sélectionné. Renseignez un visa ci-dessus.';
      $('#p-visa-form').scrollIntoView({ behavior: 'smooth', block: 'center' });
    }));
    box.querySelectorAll('[data-pdf]').forEach((b) => b.addEventListener('click',
      () => window.open('/api/records/' + b.dataset.pdf + '/parapheur.pdf', '_blank')));
    box.querySelectorAll('[data-bord]').forEach((b) => b.addEventListener('click',
      () => window.open('/api/records/' + b.dataset.bord + '/bordereau.pdf', '_blank')));
  } catch (e) {
    box.innerHTML = '<p class="msg err">' + esc(e.message) + '</p>';
  }
}

$('#p-visa-btn').addEventListener('click', async () => {
  const msg = $('#p-msg');
  msg.className = 'msg';
  if (!P_SELECTED) { msg.className = 'msg err'; msg.textContent = 'Choisissez d\'abord un document ci-dessous.'; return; }
  const body = {
    role: $('#p-role').value,
    signer_name: $('#p-name') ? $('#p-name').value.trim() : undefined,
    signer_title: $('#p-title') ? $('#p-title').value.trim() || null : null,
    type_visa: $('#p-type').value,
  };
  msg.textContent = 'Apposition…';
  try {
    const v = await api('/api/records/' + P_SELECTED + '/visas', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    msg.textContent = 'Visa apposé : ' + v.signer_name + ' (' + v.role + ') · empreinte ' + v.empreinte.slice(0, 12) + '…';
    loadParapheur();
  } catch (e) { msg.className = 'msg err'; msg.textContent = e.message; }
});


/* ── Lecteur réseau ──────────────────────────────────────── */
async function loadReseau() {
  const origin = location.origin;
  const host = location.hostname;
  $('#x-win').textContent = 'net use Z: ' + origin + '/dav /persistent:yes';
  $('#x-mac').textContent = 'Finder → Aller → Se connecter au serveur → ' + origin + '/dav';
  $('#x-lin').textContent = 'sudo mount -t davfs ' + origin + '/dav /mnt/keli';
  try {
    const d = await api('/api/arborescence');
    const h = d.hotfolder;
    if (h) {
      $('#hot-state').innerHTML = [
        ['État', h.actif ? 'actif' : 'arrêté'],
        ['Traités', h.traites],
        ['Échecs', h.echecs],
      ].map(([k, v]) => `<div class="stat"><b>${v}</b><span>${k}</span></div>`).join('');
      $('#hot-path').textContent = 'Dossier surveillé : ' + h.chemin;
    } else {
      $('#hot-state').innerHTML = '<p class="hint">Veilleur désactivé.</p>';
    }
    $('#arbo').innerHTML = d.dossiers.length
      ? d.dossiers.map((p) => `<div class="branch" style="padding-left:${(p.split('/').length - 1) * 18 + 8}px">
          📁 ${esc(p)}</div>`).join('')
      : '<p class="hint">Aucun dossier.</p>';
  } catch (e) { $('#arbo').innerHTML = '<p class="msg err">' + esc(e.message) + '</p>'; }
}
