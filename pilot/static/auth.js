/* ── Authentification ──────────────────────────────────────
   Le jeton de session vit dans un cookie HttpOnly : le JavaScript
   ne peut ni le lire ni le falsifier. L'écran de connexion ne fait
   que déclencher la session côté serveur.                        */
'use strict';

function afficherConnexion() {
  if (document.getElementById('voile-connexion')) return;
  const v = document.createElement('div');
  v.id = 'voile-connexion';
  v.innerHTML = `
    <form id="form-connexion" autocomplete="on">
      <div class="marque-connexion">
        <span class="logo" aria-hidden="true">◈</span>
        <div>
          <h2>KELI</h2>
          <p>Noyau documentaire souverain</p>
        </div>
      </div>
      <label>Identifiant
        <input name="username" id="cx-user" autocomplete="username"
               autocapitalize="none" spellcheck="false" required>
      </label>
      <label>Mot de passe
        <input name="password" id="cx-pass" type="password"
               autocomplete="current-password" required>
      </label>
      <p class="msg" id="cx-msg" role="status"></p>
      <button type="submit" id="cx-go">Se connecter</button>
      <p class="note-connexion">
        Toute action est enregistrée sous votre identité et scellée dans
        le journal d'audit. Ne partagez pas votre compte.
      </p>
    </form>`;
  document.body.appendChild(v);
  const champ = document.getElementById('cx-user');
  if (champ) champ.focus();

  document.getElementById('form-connexion').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const msg = document.getElementById('cx-msg');
    const go = document.getElementById('cx-go');
    msg.className = 'msg';
    msg.textContent = 'Vérification…';
    go.disabled = true;
    try {
      const r = await fetch('/api/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({
          username: document.getElementById('cx-user').value.trim(),
          password: document.getElementById('cx-pass').value,
        }),
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.erreur || 'Connexion refusée');
      msg.textContent = 'Bienvenue ' + (d.utilisateur.full_name || d.utilisateur.username);
      // on recharge pour que chaque panneau reparte d'un état propre
      setTimeout(() => location.reload(), 350);
    } catch (e) {
      msg.className = 'msg err';
      msg.textContent = e.message;
      go.disabled = false;
      document.getElementById('cx-pass').value = '';
      document.getElementById('cx-pass').focus();
    }
  });
}

/* Bandeau d'identité + déconnexion, une fois la session établie. */
async function initialiserSession() {
  try {
    const r = await fetch('/api/auth/moi', { credentials: 'same-origin' });
    if (r.status === 401) { afficherConnexion(); return null; }
    const { utilisateur: u } = await r.json();
    const barre = document.createElement('div');
    barre.id = 'barre-identite';
    barre.innerHTML =
      '<span class="qui">' + (u.full_name || u.username) +
      ' <em>' + u.role + ' · ' + u.classification + '</em></span>' +
      '<button id="btn-deconnexion" title="Fermer la session">Quitter</button>';
    document.querySelector('header').appendChild(barre);
    document.body.classList.add('session-ouverte');

    document.getElementById('btn-deconnexion').addEventListener('click', async () => {
      await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' });
      location.reload();
    });
    return u;
  } catch (e) {
    afficherConnexion();
    return null;
  }
}

/* L'habilitation réelle vient du serveur : on ne propose à l'agent que
   les actions qu'il peut réellement exercer. */
function appliquerDroits(u) {
  if (!u) return;
  const rang = { lecteur: 0, redacteur: 1, viseur: 2, administrateur: 3 };
  const niveau = rang[u.role] ?? 0;
  const masquer = (sel, minimum) => {
    const el = document.querySelector(sel);
    if (el && niveau < minimum) el.remove();
  };
  masquer('.tab[data-tab="depot"]', 1);      // déposer
  masquer('.tab[data-tab="parapheur"]', 2);  // viser
  masquer('.tab[data-tab="tableau"]', 1);
  masquer('#tab-taxonomie', 3);              // administrer la taxonomie
  masquer('#accuse-card', 3);                // régler le relais des accusés
  // le rôle est retenu pour les gestes qui n'ont pas d'onglet à masquer,
  // comme la création d'un lien permanent depuis une carte de document
  window.KELI_ROLE = u.role;
  window.KELI_NIVEAU = niveau;
}
