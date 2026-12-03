/* Vues rares, chargées à la demande. `api`, `esc`, `$` viennent de app.js. */
/* Échéances : le retard est un fait, la priorité un jugement. */
const BANDE = { haute: 'haute', moyenne: 'moyenne', routine: 'routine' };

// Ces écouteurs sont posés à l'exécution du fichier, alors que les vues
// sont chargées à la demande : un identifiant absent ferait planter TOUT le
// fichier, y compris les fonctions déclarées plus haut. On ne parie donc pas
// sur le DOM — on vérifie, et on le dit si l'écran a changé de forme.
const sur = (sel, ev, fn) => {
  const el = document.querySelector(sel);
  if (!el) {
    console.warn('KELI : élément absent, écouteur non posé —', sel);
    return;
  }
  el.addEventListener(ev, fn);
};


const pluriel = (n, mot) => `${n} ${mot}${n > 1 ? 's' : ''}`;

async function loadEcheances() {
  try {
    const e = await api('/api/echeances');
    const [nR, nP] = [e.en_retard.length, e.echeance_proche.length];
    $('#ech-resume').innerHTML = nR
      ? `<b class="dang">${pluriel(nR, 'pièce')} en retard</b>` +
        (nP ? `, ${nP} dont l'échéance approche.` : '.') +
        (e.sans_date ? ` ${e.sans_date} sans date mesurable.` : '')
      : (nP ? `${pluriel(nP, 'échéance')} proche${nP > 1 ? 's' : ''}, rien de dépassé.`
            : 'Rien en retard. Le service est à jour.');

    // en retard : ce qu'elle a de TROP ; sinon : ce qu'il lui RESTE. Même
    // nombre, sens opposé — les confondre est l'erreur classique.
    const ligne = (x, classe) => `
      <div class="ech-ligne ${classe}">
        <span class="ech-jours"><b>${x.etat === 'depasse' ? x.jours - x.delai : x.reste}</b>
          <em>${x.etat === 'depasse' ? 'j de trop' : 'j restants'}</em></span>
        <div class="ech-corps"><strong>${esc(x.title)}</strong>
          <span class="ech-meta">${esc(x.reference || '')} · ${esc(x.doc_type || '')}
            · ${esc(x.classification)} · attend ${esc(x.attente || 'une suite')}
            · ${x.jours} j dans cet état (délai ${x.delai} j)</span></div>
      </div>`;
    $('#ech-retard').innerHTML = nR
      ? '<h3 class="dang">En retard : le délai est dépassé</h3>' +
        e.en_retard.map((x) => ligne(x, 'retard')).join('') : '';
    $('#ech-proche').innerHTML = nP
      ? '<h3>Échéance proche : il est encore temps</h3>' +
        e.echeance_proche.map((x) => ligne(x, 'proche')).join('') : '';

    const f = await api('/api/a-traiter');
    $('#ech-file').innerHTML = (f.file || []).map((x) => {
      const p = x.priorite || {};
      const faits = (p.facteurs || []).filter((y) => y.poids).map((y) =>
        `<span class="ech-facteur" title="${esc(y.motif)}">+${y.poids} ${esc(y.facteur)}</span>`
      ).join('') || '<em>pièce banale, dans les délais</em>';
      return `<div class="ech-tache ${esc(p.bande || '')}">
        <div class="ech-tete"><span class="ech-score">${p.score ?? 0}</span>
          <strong>${esc(x.title)}</strong>
          <span class="ech-bande">${esc(p.bande || '')}</span></div>
        <div class="ech-meta">${esc(x.reference || '')} · ${esc(x.status)}
          · attend ${esc(x.attente || 'une suite')}</div>
        <div class="ech-facteurs">${faits}</div></div>`;
    }).join('') || '<p class="hint">Aucune pièce ouverte.</p>';

    // le réglage des délais n'est proposé qu'à qui peut l'exercer ; le
    // serveur refuse de toute façon (403)
    if ((window.KELI_NIVEAU ?? 0) < 3) return;
    $('#ech-delais-carte').hidden = false;
    $('#ech-delais').innerHTML = Object.entries(e.delais || {})
      .sort((a, b) => b[1] - a[1]).map(([code, jours]) => `
        <label class="delai-ligne"><span>${esc(code)}</span>
          <input type="number" min="1" max="365" value="${jours}"
                 data-type="${esc(code)}"> <em>jours</em></label>`).join('') +
      '<button id="ech-delais-enreg" type="button">Enregistrer les délais</button>';
    $('#ech-delais-enreg').addEventListener('click', async () => {
      const delais = {};
      document.querySelectorAll('#ech-delais input').forEach((i) => {
        delais[i.dataset.type] = Number(i.value);
      });
      try {
        const r = await api('/api/echeances/delais', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ delais }),
        });
        const n = (r.changes || []).length;
        $('#ech-delais-msg').textContent = n
          ? `${pluriel(n, 'délai')} modifié(s) — ${r.en_retard_apres} en retard après réglage.`
          : 'Aucun changement.';
        loadEcheances();
      } catch (err) { $('#ech-delais-msg').textContent = err.message; }
    });
  } catch (e) {
    $('#ech-resume').innerHTML = '<span class="dang">' + esc(e.message) + '</span>';
  }
}

/* ── Boîte aux lettres ───────────────────────────────────── */
async function loadCourrier() {
  const boite = $('#courrier-etat');
  const texte = $('#courrier-texte');
  try {
    const d = await api('/api/courriels');
    loadAccuses();
    loadAnnonces();
    loadRelances();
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

sur('#courrier-refresh', 'click', loadCourrier);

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



sur('#accuse-refresh', 'click', loadAccuses);
sur('#accuse-reprendre', 'click', async () => {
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
sur('#accuse-switch', 'change', async (ev) => {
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

sur('#eml-form', 'submit', async (ev) => {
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




async function loadAnnonces() {
  const carte = $('#annonce-card');
  if (!carte) return;
  try {
    const d = await api('/api/annonces?statut=toutes'), e = d.etat || {};
    carte.hidden = !e.en_attente && !e.confirmees && !e.ignorees;
    if (carte.hidden) return;
    $('#annonce-resume').innerHTML = [
      e.en_attente ? `<b class="dang">${pluriel(e.en_attente, 'dossier')} à traiter</b>` : '',
      e.confirmees ? `${e.confirmees} confirmé(s)` : '',
      e.ignorees ? `${e.ignorees} fausse(s) alerte(s)` : '',
    ].filter(Boolean).join(' · ') + '.';
    $('#annonce-msg').textContent = '';
    const lignes = (d.annonces || []).slice(0, 20);
    $('#annonce-liste').innerHTML = lignes.length ? lignes.map((x) => {
      const clos = !!x.decision, sur = x.statut === 'manquante';
      const quoi = (x.manquantes || []).map((m) => `<code>${esc(m)}</code>`).join(', ')
        || 'aucun nom reçu ne correspond à une annonce';
      const fait = x.decision === 'confirmee' ? 'Manque confirmé' : 'Fausse alerte';
      const tete = clos
        ? `${fait} le ${esc((x.traite_le || '').slice(0, 10))} par ${esc(x.traite_par || '')}`
        : esc(x.expediteur || '');
      const corps = clos
        ? quoi
        : (sur ? `Annoncées ${x.annoncees} · reçues ${x.recues}. <b>Manque :</b> ` : 'À vérifier : ') + quoi;
      return `<div class="ann-ligne ${clos ? '' : sur ? 'sur' : 'doute'}">
        <b title="${esc(x.source || '')}">${esc(x.sujet || '(sans objet)')}</b>
        <div class="ann-regle">${tete}</div>
        <div class="ann-corps">${corps}</div>
        ${clos ? '' : `<div class="ann-actes"><button type="button" data-ann="${x.id}" data-d="confirmee">Confirmer</button>
        <button type="button" class="ghost" data-ann="${x.id}" data-d="ignoree">Fausse alerte</button></div>`}</div>`;
    }).join('') : '<p class="hint">Rien à trancher.</p>';
  } catch (e) { carte.hidden = false; $('#annonce-resume').textContent = e.message; }
}

$('#annonce-liste')?.addEventListener('click', async (ev) => {
  const b = ev.target.closest('button[data-ann]');
  if (!b) return;
  const msg = $('#annonce-msg');
  msg.className = 'msg';
  msg.textContent = 'Enregistrement…';
  try {
    await api('/api/annonces/' + b.dataset.ann + '/trancher', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ decision: b.dataset.d }),
    });
    await loadAnnonces();
    msg.textContent = b.dataset.d === 'confirmee' ? 'Manque confirmé.' : 'Fausse alerte enregistrée.';
  } catch (e) { msg.className = 'msg err'; msg.textContent = e.message; }
});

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

/* Relances : l'écran montre ce qui est dû, le serveur prépare la lettre,
   l'agent l'envoie. Aucune relance ne part d'ici sans un clic sur une lettre
   qu'il vient de lire. */
async function loadRelances() {
  const c = $('#relance-card');
  try {
    const d = await api('/api/relances'), e = d.etat || {};
    c.hidden = !d.dues.length;
    if (c.hidden) return;
    $('#relance-resume').innerHTML = (e.dues
        ? `<b class="dang">${e.dues} dossier(s) à relancer</b>` : 'Rien à relancer aujourd\'hui') +
      (e.en_attente ? ` · ${e.en_attente} en attente de délai` : '') +
      (e.envoyees ? ` · ${e.envoyees} partie(s)` : '');
    // un dossier trop récent n'est pas une relance à faire : il s'affiche
    // avec son délai, sans bouton. Le montrer évite qu'on croie le manque
    // oublié ; le montrer « relançable » ferait écrire trop tôt.
    $('#relance-liste').innerHTML = d.dues.map((x) => `
      <div class="ann-ligne ${x.due ? 'sur' : 'doute'}">
        <b>${esc(x.sujet || x.title || '')}</b>
        <div class="ann-regle">${esc(x.destinataire || 'sans adresse')} · ${x.jours} jours
          ${x.due ? '' : '· pas encore dû'}</div>
        <div class="ann-corps">${(x.manquantes || []).map((m) => `<code>${esc(m)}</code>`).join(', ')}</div>
        ${x.due ? `<div class="ann-actes"><button type="button" data-rel="${x.id}"
          data-niv="${x.niveau}">Lire la lettre</button></div>` : ''}
      </div>`).join('');
  } catch (e) { c.hidden = false; $('#relance-resume').textContent = e.message; }
}

$('#relance-liste')?.addEventListener('click', async (ev) => {
  const b = ev.target.closest('button[data-rel]');
  if (!b) return;
  const L = $('#relance-lettre'), msg = $('#relance-msg');
  msg.className = 'msg';
  msg.textContent = '';
  try {
    const r = await api(`/api/relances/apercu?annonce=${b.dataset.rel}&niveau=${b.dataset.niv}`);
    L.textContent = r.corps;
    L.hidden = false;
    const envoi = $('#relance-envoyer');
    envoi.dataset.rel = b.dataset.rel;
    envoi.dataset.niv = b.dataset.niv;
    envoi.hidden = false;
  } catch (e) { msg.className = 'msg err'; msg.textContent = e.message; }
});

$('#relance-envoyer')?.addEventListener('click', async (ev) => {
  const b = ev.target, msg = $('#relance-msg');
  msg.className = 'msg';
  msg.textContent = 'Envoi…';
  try {
    const r = await api(`/api/relances/${b.dataset.rel}/envoyer`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ niveau: b.dataset.niv }),
    });
    msg.textContent = r.etat === 'envoye' ? 'Partie à ' + r.destinataire : 'Échec : ' + r.motif;
    $('#relance-lettre').hidden = true;
    b.hidden = true;
    loadRelances();
  } catch (e) { msg.className = 'msg err'; msg.textContent = e.message; }
});
