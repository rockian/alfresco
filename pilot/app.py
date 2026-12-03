#!/usr/bin/env python3
"""
KELI — noyau de gestion documentaire souveraine (pilote de référence)
=====================================================================

Réimplémentation minimale des capacités qui font réellement adopter un
outil de GED au Gabon, sans la dette technique d'Alfresco :

  * 1 processus, 0 dépendance externe (stdlib Python uniquement)
  * SQLite + FTS5 : recherche plein texte française insensible aux accents
    ("arrivee" trouve "arrivée") sans Solr/Elasticsearch
  * Empreinte SHA-256 par document => valeur probante / anti-falsification
  * Piste d'audit append-only (traçabilité administrative)
  * Synchronisation différentielle ("delta") pour les liaisons 3G/VSAT
  * Classement des documents (public / interne / confidentiel) et
    cloisonnement des accès (souveraineté : tout reste sur site)
  * Zéro télémétrie sortante

Lancement :
    python3 pilot/app.py [--port 8080] [--db pilot/data/keli.db]
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

import ocr
import parapheur
import smtp_out
import webdav
import qrdecode
import agent
import annonces
import relances
import auth
import echeances
import llm
import mailbox
import liens

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(APP_DIR, "static")
DEFAULT_DB = os.path.join(APP_DIR, "data", "keli.db")


# ── Politique des cookies de session ─────────────────────────
#
# Le serveur peut accepter une connexion (200) et perdre la session à la
# requête suivante : c'est arrivé, et le journal l'a montré sans ambiguïté.
#
#   POST /api/auth/login  200   (audit : « connexion admin », IP 10.12.0.56)
#   GET  /api/auth/moi    401   (aucune identité)
#
# Avec `SameSite=Strict`, un cookie n'est **jamais** transmis quand la page
# s'affiche dans un cadre d'une autre origine — cas d'un aperçu intégré, d'un
# kiosque embarqué, ou d'une GED tierce qui afficherait KELI dans une de ses
# fenêtres. La connexion réussit, la page rechargée ne reconnaît plus l'agent,
# et l'écran de connexion revient : l'agent voit une boucle, le serveur a
# répondu 200. `Lax` ne corrige rien ici : seul `SameSite=None` est transmis
# dans un cadre.
#
# `None` oblige à `Secure`, donc à HTTPS. Servir KELI en clair sur un réseau
# ne le permet pas, et ce n'est pas souhaitable : dans ce cas on garde
# `Strict`, et un déploiement embarqué se règle explicitement
# (`KELI_COOKIE_SAMESITE=none`, avec TLS devant). Le défaut suit donc le
# transport : TLS présent → `None; Secure` (le cadre marche), sinon →
# `Strict` (le jeton ne fuit pas).
#
# Le passage à `None` élargit la surface CSRF : un cookie part désormais sur
# une requête déclenchée par un autre site. Deux garde-fous le tiennent :
#   • l'interface n'envoie que du JSON, ce qu'un formulaire distant ne sait
#     pas produire (il n'émet que urlencoded, multipart ou text/plain) ;
#   • `_origine_autorisee` refuse tout changement d'état dont l'en-tête
#     `Origin`/`Referer` désigne un autre site.
COOKIE_SAMESITE_VALIDES = ("strict", "lax", "none")


def samesite_effectif(tls: bool) -> str:
    """Quelle valeur de `SameSite` convient à cette requête ?

    La règle tient en deux lignes, et chacune se justifie :

    • **HTTPS** → `None; Secure`. C'est la seule valeur transmise quand la
      page s'affiche dans un cadre d'une autre origine, et sur du TLS elle ne
      coûte rien : le cookie reste chiffré sur le réseau. Elle élargit la
      surface CSRF, tenue par le JSON obligatoire et par `_origine_autorisee`.

    • **HTTP** → `Strict`. `None` exige `Secure`, donc TLS : sur du clair, un
      cadre ne peut de toute façon pas fonctionner, il n'y a donc rien à
      perdre et tout à gagner à garder la valeur la plus fermée.

    `KELI_COOKIE_SAMESITE` (strict | lax | none) force la main, pour un
    déploiement dont le proxy ne dit pas son schéma.
    """
    force = (os.environ.get("KELI_COOKIE_SAMESITE") or "").strip().lower()
    if force in COOKIE_SAMESITE_VALIDES:
        return force
    return "none" if tls else "strict"


def cookie_session(valeur: str, max_age: int, tls: bool = False) -> str:
    """Assemble un cookie de session, avec les attributs qu'exige le contexte.

    Un seul endroit décide : le jour où l'on resserre la politique, elle vaut
    pour la connexion ET pour la déconnexion, sans en oublier une.
    """
    voulu = samesite_effectif(tls)
    morceaux = [f"keli_session={valeur}", "Path=/", "HttpOnly",
                f"SameSite={voulu.capitalize()}"]
    if voulu == "none":
        morceaux.append("Secure")   # `None` sans `Secure` est rejeté
    morceaux.append(f"Max-Age={max_age}")
    return "; ".join(morceaux)


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS records (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    reference      TEXT UNIQUE,
    title          TEXT NOT NULL,
    doc_type       TEXT NOT NULL DEFAULT 'courrier',
    direction      TEXT NOT NULL DEFAULT 'arrivee',
    correspondent  TEXT,
    doc_date       TEXT,
    classification TEXT NOT NULL DEFAULT 'interne',
    status         TEXT NOT NULL DEFAULT 'recu',
    owner          TEXT,
    tags           TEXT,
    folder_path    TEXT NOT NULL DEFAULT '',
    body           TEXT,
    filename       TEXT,
    sha256         TEXT,
    size_bytes     INTEGER NOT NULL DEFAULT 0,
    updated_at     TEXT NOT NULL,
    version        INTEGER NOT NULL DEFAULT 1,
    deleted        INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_records_updated ON records(updated_at);
CREATE INDEX IF NOT EXISTS idx_records_status  ON records(status);

CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(
    reference, title, correspondent, tags, body,
    content='records', content_rowid='id',
    tokenize="unicode61 remove_diacritics 2"
);

CREATE TRIGGER IF NOT EXISTS records_ai AFTER INSERT ON records BEGIN
  INSERT INTO records_fts(rowid, reference, title, correspondent, tags, body)
  VALUES (new.id, new.reference, new.title, new.correspondent, new.tags, new.body);
END;
CREATE TRIGGER IF NOT EXISTS records_ad AFTER DELETE ON records BEGIN
  INSERT INTO records_fts(records_fts, rowid, reference, title, correspondent, tags, body)
  VALUES ('delete', old.id, old.reference, old.title, old.correspondent, old.tags, old.body);
END;
CREATE TRIGGER IF NOT EXISTS records_au AFTER UPDATE ON records BEGIN
  INSERT INTO records_fts(records_fts, rowid, reference, title, correspondent, tags, body)
  VALUES ('delete', old.id, old.reference, old.title, old.correspondent, old.tags, old.body);
  INSERT INTO records_fts(rowid, reference, title, correspondent, tags, body)
  VALUES (new.id, new.reference, new.title, new.correspondent, new.tags, new.body);
END;

CREATE TABLE IF NOT EXISTS users (
    username        TEXT PRIMARY KEY,
    password_hash   TEXT NOT NULL,
    full_name       TEXT NOT NULL,
    fonction        TEXT,
    role            TEXT NOT NULL DEFAULT 'lecteur',
    classification  TEXT NOT NULL DEFAULT 'public',
    actif           INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    username   TEXT NOT NULL REFERENCES users(username),
    created_at TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    ip         TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(username);

CREATE TABLE IF NOT EXISTS audit (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id INTEGER,
    action    TEXT NOT NULL,
    actor     TEXT NOT NULL DEFAULT 'systeme',
    at        TEXT NOT NULL,
    detail    TEXT,
    prev_hash TEXT,
    hash      TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_record ON audit(record_id);

-- un message ne doit jamais entrer deux fois, même si la relève est rejouée
CREATE TABLE IF NOT EXISTS courriels (
    message_id  TEXT PRIMARY KEY,
    recu_le     TEXT NOT NULL,
    expediteur  TEXT,
    sujet       TEXT,
    documents   TEXT NOT NULL DEFAULT '[]',   -- identifiants créés
    ignore      INTEGER NOT NULL DEFAULT 0,
    motif       TEXT,
    -- accusé : « envoye », « refuse » (garde-fou), « echec » (relais),
    -- « desactive » (interrupteur). NULL = pas encore tenté.
    accuse_etat     TEXT,
    accuse_le       TEXT,
    accuse_motif    TEXT,
    -- file de reprise : un échec de relais n'est pas définitif. On retente
    -- selon un délai croissant, un nombre de fois borné, puis on renonce et
    -- on le dit — un accusé qui tourne en boucle est du bruit, pas du service.
    accuse_essais   INTEGER NOT NULL DEFAULT 0,
    accuse_prochain TEXT,
    accuse_derniere_tentative TEXT
);

-- Un courriel peut produire plusieurs documents (une pièce = un dossier), et
-- un accusé les cite tous. La table de liaison dit lequel, sans chercher dans
-- du texte — une référence « 0001 » ne doit pas matcher « 00010 ».
CREATE TABLE IF NOT EXISTS courriel_documents (
    message_id  TEXT NOT NULL,
    record_id   INTEGER NOT NULL,
    reference   TEXT,
    PRIMARY KEY (message_id, record_id)
);
CREATE INDEX IF NOT EXISTS idx_courriel_docs_record ON courriel_documents(record_id);

-- Les pièces annoncées dans le corps d'un message et non retrouvées dans ses
-- pièces jointes. On garde AUSSI les cas « douteux » : l'agent qui cherchera
-- plus tard pourquoi un dossier est incomplet doit pouvoir retrouver ce que
-- la machine avait remarqué sans oser l'affirmer.
CREATE TABLE IF NOT EXISTS pieces_annoncees (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id  TEXT NOT NULL,
    record_id   INTEGER,
    annoncees   INTEGER NOT NULL DEFAULT 0,
    recues      INTEGER NOT NULL DEFAULT 0,
    -- « manquante » (annonce certaine, pièce absente) · « a_verifier »
    -- (annonce probable ou renommage probable) · « ignoree » (l'agent a dit
    -- que tout était là). Le STATUT dit où en est le dossier ; la DÉCISION
    -- dit ce que l'agent en a fait, et les deux ne se confondent pas : un
    -- manque confirmé reste un manque — la pièce n'est toujours pas arrivée.
    statut      TEXT NOT NULL DEFAULT 'manquante',
    decision    TEXT,
    niveau      TEXT NOT NULL,
    manquantes  TEXT NOT NULL DEFAULT '[]',
    source      TEXT,
    regle       TEXT,
    constate_le TEXT NOT NULL,
    traite_le   TEXT,
    traite_par  TEXT,
    -- combien de fois on a réclamé cette pièce, et quand pour la dernière
    -- fois. Deux colonnes et non un compteur dans une autre table : c'est au
    -- même endroit que le manque qu'on veut savoir s'il a été relancé.
    nb_relances INTEGER NOT NULL DEFAULT 0,
    derniere_relance TEXT
);

-- Les relances parties, avec leur auteur et leur motif. Une relance est un
-- acte administratif : elle se relit, elle ne s'efface pas.
CREATE TABLE IF NOT EXISTS relances (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    annonce_id  INTEGER,
    record_id   INTEGER,
    destinataire TEXT NOT NULL,
    sujet       TEXT NOT NULL,
    niveau      TEXT NOT NULL,
    envoyee_le  TEXT NOT NULL,
    envoyee_par TEXT NOT NULL,
    etat        TEXT NOT NULL,      -- envoye | echec
    motif       TEXT
);
CREATE INDEX IF NOT EXISTS idx_relances_annonce ON relances(annonce_id);
CREATE INDEX IF NOT EXISTS idx_annoncees_statut ON pieces_annoncees(statut);
CREATE INDEX IF NOT EXISTS idx_annoncees_record ON pieces_annoncees(record_id);

-- Liens permanents : le jeton n'est stocké que haché. Un lien déjà distribué
-- reste valide après sauvegarde/restauration, mais un vol de la base ne
-- permet pas de reconstruire les adresses qui circulent.
CREATE TABLE IF NOT EXISTS liens (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    empreinte    TEXT NOT NULL UNIQUE,
    record_id    INTEGER NOT NULL,
    cree_le      TEXT NOT NULL,
    cree_par     TEXT NOT NULL,
    libelle      TEXT,
    expire_le    INTEGER,
    revoque_le   TEXT,
    revoque_par  TEXT,
    motif        TEXT,
    consultations INTEGER NOT NULL DEFAULT 0,
    derniere_le  TEXT,
    -- protection : « ouvert » (document public) ou « code » (lien protégé)
    protection   TEXT NOT NULL DEFAULT 'ouvert',
    code_empreinte TEXT,
    essais       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_liens_record ON liens(record_id);

-- Journal des consultations d'un lien : un compteur ne dit pas qui a ouvert
-- une pièce comptable, ni d'où. Le service qui a émis le lien doit pouvoir
-- répondre à « ce document a-t-il été consulté, et depuis où ? ».
CREATE TABLE IF NOT EXISTS lien_consultations (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    lien_id  INTEGER NOT NULL,
    at       TEXT NOT NULL,
    ip       TEXT,
    acteur   TEXT
);
CREATE INDEX IF NOT EXISTS idx_lien_consult_lien ON lien_consultations(lien_id);

-- Clés locales (cachet des liens publics) : conservées avec la base pour que
-- la sauvegarde d'un seul fichier suffise.
CREATE TABLE IF NOT EXISTS secrets (
    nom    TEXT PRIMARY KEY,
    valeur TEXT NOT NULL
);

-- Taxonomie des pièces : l'administration choisit ses types, ses préfixes
-- de référence et la séquence annuelle. Rien n'est figé dans le code.
CREATE TABLE IF NOT EXISTS types_document (
    code        TEXT PRIMARY KEY,          -- identifiant interne stable
    libelle     TEXT NOT NULL,             -- ce que l'agent voit
    prefixe     TEXT NOT NULL DEFAULT '',  -- préfixe de référence
    numero      INTEGER NOT NULL DEFAULT 1,-- prochain numéro de la séquence
    annee       INTEGER NOT NULL DEFAULT 0,-- année de la séquence en cours
    actif       INTEGER NOT NULL DEFAULT 1,
    ordre       INTEGER NOT NULL DEFAULT 0 -- ordre d'affichage
);

CREATE TABLE IF NOT EXISTS folders (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    path       TEXT NOT NULL UNIQUE,        -- ex. "Courrier Arrivée/2026"
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS visas (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id     INTEGER NOT NULL REFERENCES records(id) ON DELETE CASCADE,
    role          TEXT NOT NULL,
    signer_name   TEXT NOT NULL,
    signer_title  TEXT,
    type_visa     TEXT NOT NULL DEFAULT 'electronique',
    commentaire   TEXT,
    at            TEXT NOT NULL,
    signature_png BLOB,
    empreinte     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_visas_record ON visas(record_id);

CREATE TABLE IF NOT EXISTS blobs (
    record_id INTEGER PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,
    data      BLOB NOT NULL
);
"""

# Cycle de vie administratif : reçu -> en traitement -> visé -> signé -> archivé
TRANSITIONS = {
    "recu":          ["en_traitement", "rejete"],
    "en_traitement": ["vise", "rejete"],
    "vise":          ["signe"],
    "signe":         ["archive"],
    "archive":       [],
    "rejete":        [],
}

CLASSIFICATION_ORDER = {"public": 0, "interne": 1, "confidentiel": 2}
# Le circuit, dans l'ordre où il se parcourt. `rejete` n'y figure pas : c'est
# une sortie, pas une étape — l'afficher comme cinquième case donnerait à
# croire qu'on y arrive normalement.
CHAINE = ["recu", "en_traitement", "vise", "signe", "archive"]

# RLock et non Lock : _ingest() détient le verrou et attach_file() le reprend.
# Avec un Lock simple, on obtenait un interblocage silencieux — le thread du
# dossier surveillé restait vivant sans jamais rien traiter.
_db_lock = threading.RLock()
HOTFOLDER: "webdav.HotFolder | None" = None
BOITE: "mailbox.BoiteEntrante | None" = None


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(db_path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    with _db_lock, connect(db_path) as conn:
        conn.executescript(SCHEMA)
        # migration douce : bases créées avant l'ajout des dossiers
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(records)")}
        if "folder_path" not in cols:
            conn.execute("ALTER TABLE records ADD COLUMN folder_path TEXT NOT NULL DEFAULT ''")
            conn.commit()
        ensure_root_folders(conn)
        ensure_taxonomie(conn)
        reprendre_sequences(conn)
        # migration : trace de l'accusé de réception sur chaque courriel
        ccols = {r["name"] for r in conn.execute("PRAGMA table_info(courriels)")}
        if "accuse_etat" not in ccols:
            conn.execute("ALTER TABLE courriels ADD COLUMN accuse_etat TEXT")
            conn.execute("ALTER TABLE courriels ADD COLUMN accuse_le TEXT")
            conn.execute("ALTER TABLE courriels ADD COLUMN accuse_motif TEXT")
            conn.commit()
            print("[keli] migration : trace des accusés de réception ajoutée")
        # migration : file de reprise des accusés
        ccols = {r["name"] for r in conn.execute("PRAGMA table_info(courriels)")}
        if "accuse_essais" not in ccols:
            conn.execute("ALTER TABLE courriels ADD COLUMN accuse_essais "
                         "INTEGER NOT NULL DEFAULT 0")
            conn.execute("ALTER TABLE courriels ADD COLUMN accuse_prochain TEXT")
            conn.execute("ALTER TABLE courriels ADD COLUMN accuse_derniere_tentative TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_courriels_reprise "
                         "ON courriels(accuse_etat, accuse_prochain)")
            conn.commit()
            print("[keli] migration : file de reprise des accusés ajoutée")
        # migration : le suivi des relances sur chaque manque
        acols = {r["name"] for r in conn.execute("PRAGMA table_info(pieces_annoncees)")}
        if "nb_relances" not in acols:
            conn.execute("ALTER TABLE pieces_annoncees ADD COLUMN nb_relances "
                         "INTEGER NOT NULL DEFAULT 0")
            conn.execute("ALTER TABLE pieces_annoncees ADD COLUMN derniere_relance TEXT")
            conn.commit()
            print("[keli] migration : suivi des relances ajouté")
        # migration : la décision de l'agent, distincte du statut du dossier.
        # Une base créée avant cette colonne récupère ses décisions passées
        # depuis l'ancien statut, si bien qu'aucun historique ne se perd.
        acols = {r["name"] for r in conn.execute("PRAGMA table_info(pieces_annoncees)")}
        if "decision" not in acols:
            conn.execute("ALTER TABLE pieces_annoncees ADD COLUMN decision TEXT")
            conn.execute("UPDATE pieces_annoncees SET decision='ignoree' "
                         "WHERE statut='ignoree'")
            conn.execute("UPDATE pieces_annoncees SET decision='confirmee', "
                         "statut=CASE WHEN niveau='certain' THEN 'manquante' "
                         "ELSE 'a_verifier' END WHERE statut='confirmee'")
            conn.commit()
            print("[keli] migration : décision des annonces séparée du statut")
        # migration : rattraper la liaison courriel ↔ documents sur les bases
        # existantes, à partir du JSON déjà stocké (idempotent)
        deja = conn.execute("SELECT COUNT(*) n FROM courriel_documents").fetchone()["n"]
        if deja == 0:
            remplis = 0
            for r in conn.execute("SELECT message_id, documents FROM courriels "
                                  "WHERE documents != '[]'").fetchall():
                try:
                    docs = json.loads(r["documents"] or "[]")
                except (ValueError, TypeError):
                    continue
                for d in docs:
                    if d.get("id"):
                        conn.execute("INSERT OR IGNORE INTO courriel_documents"
                                     "(message_id, record_id, reference) VALUES (?,?,?)",
                                     (r["message_id"], d["id"], d.get("reference")))
                        remplis += 1
            if remplis:
                conn.commit()
                print(f"[keli] migration : {remplis} lien(s) courriel-document rattaché(s)")
        # migration : suivi du texte extrait (travailleur OCR)
        rcols = {r["name"] for r in conn.execute("PRAGMA table_info(records)")}
        if "ocr_etat" not in rcols:
            conn.execute("ALTER TABLE records ADD COLUMN ocr_etat TEXT")
            conn.execute("ALTER TABLE records ADD COLUMN ocr_le TEXT")
            conn.execute("ALTER TABLE records ADD COLUMN ocr_voie TEXT")
            conn.execute("ALTER TABLE records ADD COLUMN ocr_essais INTEGER NOT NULL DEFAULT 0")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_records_ocr ON records(ocr_etat)")
            conn.commit()
            print("[keli] migration : suivi du texte extrait ajouté")
        # migration : délais et date d'entrée dans l'état
        if "entree_etat_le" not in rcols:
            # `updated_at` change à chaque modification : une pièce bloquée
            # depuis trois mois paraît fraîche dès qu'on lui applique un champ.
            # On mesure donc l'ancienneté de l'ÉTAT, pas de la fiche.
            conn.execute("ALTER TABLE records ADD COLUMN entree_etat_le TEXT")
            # pour les pièces existantes, le mieux qu'on sache est la dernière
            # modification : ce n'est pas exact, mais c'est daté, et le contrôle
            # dira « approximatif » au lieu de mentir
            conn.execute("UPDATE records SET entree_etat_le=updated_at "
                         "WHERE entree_etat_le IS NULL")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_records_entree "
                         "ON records(entree_etat_le)")
            print("[keli] migration : date d'entrée dans l'état ajoutée")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS delais (
                   type_code  TEXT PRIMARY KEY,
                   jours      INTEGER NOT NULL,
                   modifie_le TEXT,
                   modifie_par TEXT)""")
        # le délai de chaque type, avec les valeurs de départ : un réglage
        # qu'on doit faire avant de pouvoir mesurer ne se fait jamais
        for code, jours, _motif in echeances.DELAIS_DEFAUT:
            conn.execute("INSERT OR IGNORE INTO delais(type_code, jours) VALUES (?,?)",
                         (code, jours))
        conn.commit()
        # migration : champs lus par le greffier (référence officielle, montant)
        rcols = {r["name"] for r in conn.execute("PRAGMA table_info(records)")}
        if "empreinte_texte" not in rcols:
            # l'empreinte du texte sert à repérer le doublon qu'un SHA-256
            # laisse passer (deux scans du même courrier). La calculer à
            # chaque consultation coûtait 400 lectures de texte : on la
            # range une fois, au moment où le texte est extrait.
            conn.execute("ALTER TABLE records ADD COLUMN empreinte_texte TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_records_empreinte "
                         "ON records(empreinte_texte)")
            conn.commit()
            print("[keli] migration : empreinte de texte ajoutée")
        if "reference_officielle" not in rcols:
            # deux références distinctes : la nôtre (`reference`, numérotation
            # du bureau d'ordre) et celle de la pièce. Les fusionner ferait
            # perdre l'une des deux, et c'est celle de la pièce qu'on cite
            # dans une réponse à l'administration.
            conn.execute("ALTER TABLE records ADD COLUMN reference_officielle TEXT")
            conn.execute("ALTER TABLE records ADD COLUMN montant REAL")
            conn.commit()
            print("[keli] migration : référence officielle et montant ajoutés")
        # migration : liens protégés par un code et journal des consultations
        lcols = {r["name"] for r in conn.execute("PRAGMA table_info(liens)")}
        if "protection" not in lcols:
            conn.execute("ALTER TABLE liens ADD COLUMN protection TEXT NOT NULL DEFAULT 'ouvert'")
            conn.execute("ALTER TABLE liens ADD COLUMN code_empreinte TEXT")
            conn.execute("ALTER TABLE liens ADD COLUMN essais INTEGER NOT NULL DEFAULT 0")
            conn.commit()
            print("[keli] migration liens : colonnes de protection ajoutées")
        # migration : chaîne d'audit sur une base existante
        acols = {r["name"] for r in conn.execute("PRAGMA table_info(audit)")}
        if "hash" not in acols:
            conn.execute("ALTER TABLE audit ADD COLUMN prev_hash TEXT")
            conn.execute("ALTER TABLE audit ADD COLUMN hash TEXT")
            conn.commit()
            # les entrées antérieures reçoivent un sceau, pas une réécriture
            scelle = auth.sceller_heritage(conn)
            if scelle:
                print(f"[keli] journal antérieur scellé : {scelle['entrees']} entrées, "
                      f"empreinte {scelle['empreinte'][:12]}…")


def strip_accents(text: str) -> str:
    """Normalise pour la recherche : accents retirés, casse unifiée."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()



def audit(conn: sqlite3.Connection, record_id: int | None, action: str,
          actor: str, detail: str = "") -> None:
    """Consigne une entrée dans la chaîne d'audit.

    Chaque entrée porte l'empreinte de la précédente : supprimer ou modifier
    une ligne rompt toute la suite, ce qui rend l'altération détectable par un
    simple recalcul (`auth.verify_chain`).
    """
    prev = auth.last_hash(conn)
    at = now_iso()
    h = auth.audit_hash(prev, record_id, action, actor, at, detail)
    conn.execute(
        "INSERT INTO audit(record_id, action, actor, at, detail, prev_hash, hash) "
        "VALUES (?,?,?,?,?,?,?)",
        (record_id, action, actor, at, detail, prev, h),
    )


# ─────────────────────────────────────────────────────────────── logique métier

def create_record(conn: sqlite3.Connection, payload: dict) -> dict:
    title = (payload.get("title") or "").strip()
    if not title:
        raise ValueError("le champ 'title' est obligatoire")
    classification = payload.get("classification", "interne")
    if classification not in CLASSIFICATION_ORDER:
        raise ValueError("classification invalide")
    ts = now_iso()
    cur = conn.execute(
        """INSERT INTO records(reference, title, doc_type, direction, correspondent,
                               doc_date, classification, status, owner, tags, body,
                               filename, sha256, size_bytes, updated_at, version,
                               reference_officielle, montant)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)""",
        (
            payload.get("reference"),
            title,
            payload.get("doc_type", "courrier"),
            payload.get("direction", "arrivee"),
            payload.get("correspondent"),
            payload.get("doc_date"),
            classification,
            payload.get("status", "recu"),
            payload.get("owner"),
            payload.get("tags"),
            payload.get("body"),
            None, None, 0, ts,
            payload.get("reference_officielle"), payload.get("montant"),
        ),
    )
    rid = cur.lastrowid
    if not payload.get("reference"):
        conn.execute("UPDATE records SET reference=? WHERE id=?",
                     (prochaine_reference(conn, payload.get("doc_type", "courrier")), rid))
    # la pièce entre dans son état à l'instant du dépôt : c'est cette date,
    # pas `updated_at`, qui mesurera le retard
    conn.execute("UPDATE records SET entree_etat_le=? WHERE id=?", (ts, rid))
    # règle d'héritage : le type choisit le dossier, l'agent ne le choisit pas
    if not payload.get("folder_path"):
        conn.execute("UPDATE records SET folder_path=? WHERE id=? AND folder_path=''",
                     (dossier_par_defaut(conn, payload.get("doc_type", "courrier")), rid))
    audit(conn, rid, "creation", payload.get("_actor", "inconnu"), title)
    conn.commit()
    return get_record(conn, rid)


def attach_file(conn: sqlite3.Connection, record_id: int, raw: bytes,
                filename: str, actor: str) -> dict:
    if not raw:
        raise ValueError("fichier vide")
    digest = hashlib.sha256(raw).hexdigest()
    # Une seule lecture, qui dit aussi par quelle voie : ce que le dépôt n'a
    # pas pu lire est confié à la file. Un scan reste marqué « à traiter »
    # jusqu'au passage du travailleur, au lieu de disparaître dans un corps
    # vide sans que personne ne le sache.
    body, voie = ocr.texte_de(raw, filename)
    etat_texte = (ocr.FAIT if voie in ("natif", "ocr", "vide") else
                  ocr.SANS_MOTEUR if voie == "a_ocr" else ocr.A_TRAITER)
    maintenant = now_iso()
    with _db_lock:
        conn.execute("INSERT OR REPLACE INTO blobs(record_id, data) VALUES (?,?)",
                     (record_id, raw))
        conn.execute(
            """UPDATE records SET filename=?, sha256=?, size_bytes=?,
                      body=COALESCE(NULLIF(?, ''), body),
                      ocr_etat=?, ocr_le=?, ocr_voie=?,
                      ocr_essais=0, updated_at=?, version=version+1,
                      empreinte_texte=COALESCE(NULLIF(?, ''),
                                               empreinte_texte) WHERE id=?""",
            (filename, digest, len(raw), body,
             etat_texte, maintenant, voie, maintenant,
             agent.empreinte_contenu(body) if body else "", record_id),
        )
        audit(conn, record_id, "depot_fichier", actor,
              f"{filename} ({len(raw)} o) sha256={digest[:16]}…")
        conn.commit()
    return get_record(conn, record_id)


def texte_de_piece(conn: sqlite3.Connection, record_id: int) -> str:
    """Le texte lu par l'OCR, tel que l'agent le verra.

    `body` porte déjà le texte extrait du fichier (voie native ou OCR). On ne
    relit pas le binaire : ce serait refaire le travail à chaque affichage.
    """
    row = conn.execute("SELECT body, ocr_etat FROM records WHERE id=?",
                       (record_id,)).fetchone()
    if not row or (row["ocr_etat"] or "") in ("a_traiter",):
        return ""
    return (row["body"] or "").strip()


def nom_expediteur_de(conn: sqlite3.Connection, record_id: int) -> str:
    """Le nom porté par le courriel d'arrivée, s'il y en a un.

    Un courrier reçu par messagerie connaît son expéditeur avec certitude :
    c'est une meilleure source que l'en-tête imprimé, qui sera souvent une
    armoirie ou un ministère.
    """
    # le nom affiché est porté par la fiche (`correspondent`), posé par
    # l'ingestion du courriel ; l'adresse est dans la table des courriels.
    # On ne prend le nom que s'il vient d'un courriel : une saisie manuelle
    # n'est pas une preuve.
    row = conn.execute(
        """SELECT r.correspondent FROM courriel_documents d
             JOIN records r ON r.id = d.record_id
            WHERE d.record_id=? AND COALESCE(r.correspondent,'')<>''
            LIMIT 1""", (record_id,)).fetchone()
    return (row["correspondent"] if row else "") or ""


def doublons_probables(conn: sqlite3.Connection, record_id: int,
                       texte: str) -> list[dict]:
    """Des pièces qui ressemblent à celle-ci, sans être le même fichier.

    Le SHA-256 attrape le fichier déposé deux fois. Il ne dit rien de deux
    scans du même courrier, faits par deux scanners différents : le même
    document, deux empreintes. On compare donc le texte, et on ne signale
    qu'un soupçon — c'est l'agent qui tranche.
    """
    if not texte:
        return []
    lot = conn.execute("SELECT empreinte_texte FROM records WHERE id=?",
                       (record_id,)).fetchone()
    empreinte = (lot["empreinte_texte"] if lot else "") or \
        agent.empreinte_contenu(texte)
    # l'index sur `empreinte_texte` fait le tri : on ne recalcule rien. Les
    # pièces antérieures à la colonne ont une empreinte vide — on les
    # recalcule à la première consultation, puis on les range.
    trouves = []
    for r in conn.execute(
            """SELECT id, reference, title, doc_date, correspondent, empreinte_texte
                 FROM records
                WHERE id<>? AND deleted=0
                  AND (empreinte_texte=? OR
                       (empreinte_texte IS NULL AND COALESCE(body,'')<>''))
                LIMIT 200""", (record_id, empreinte)):
        if r["empreinte_texte"] is None:
            # rattrapage : une seule fois par pièce
            texte_r = conn.execute("SELECT body FROM records WHERE id=?",
                                   (r["id"],)).fetchone()
            calc = agent.empreinte_contenu((texte_r["body"] if texte_r else "") or "")
            conn.execute("UPDATE records SET empreinte_texte=? WHERE id=?",
                         (calc, r["id"]))
            if calc != empreinte:
                continue
        trouves.append({"id": r["id"], "reference": r["reference"],
                        "title": r["title"], "doc_date": r["doc_date"],
                        "correspondent": r["correspondent"],
                        "motif": "même texte lu, fichier différent"})
    if trouves:
        conn.commit()
    return trouves


def get_record(conn: sqlite3.Connection, record_id: int) -> dict:
    row = conn.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
    if not row:
        raise KeyError(f"document {record_id} introuvable")
    d = dict(row)
    d.pop("body", None)  # le corps n'est renvoyé qu'à la demande (économie de bande passante)
    d["has_file"] = d.get("size_bytes", 0) > 0
    return d


def stem_fr(word: str) -> str:
    """Racinisation légère du français (type Snowball, sans dépendance).

    C'est ce qui remplace l'analyseur linguistique de Solr/Elasticsearch :
    « arrivee », « arrivé », « arrivée », « arriver » convergent tous vers
    la racine « arriv ». Coût : quelques microsecondes.
    """
    w = strip_accents(word)
    while len(w) > 4 and w[-1] in "esx":
        w = w[:-1]
    for suffix in ("aux", "ent", "ait", "er"):
        if len(w) - len(suffix) >= 4 and w.endswith(suffix):
            w = w[: -len(suffix)]
            break
    return w


def search(conn: sqlite3.Connection, query: str, limit: int = 20,
           max_classification: str = "confidentiel") -> list[dict]:
    """Recherche FTS5 : accents ignorés, racinisation française, préfixes."""
    q = (query or "").strip()
    if not q:
        return []
    words = re.findall(r"\w+", strip_accents(q), flags=re.UNICODE)
    if not words:
        return []
    # Chaque mot est raciné puis recherché en préfixe, les mots sont liés par AND.
    fts_query = " AND ".join(f'"{stem_fr(w)}"*' for w in words)
    allowed = [c for c, o in CLASSIFICATION_ORDER.items()
               if o <= CLASSIFICATION_ORDER.get(max_classification, 2)]
    marks = ",".join("?" for _ in allowed)
    sql = f"""
        SELECT r.*, snippet(records_fts, 4, '<mark>', '</mark>', ' … ', 14) AS extrait,
               bm25(records_fts) AS score
        FROM records_fts
        JOIN records r ON r.id = records_fts.rowid
        WHERE records_fts MATCH ?
          AND r.deleted = 0
          AND r.classification IN ({marks})
        ORDER BY score
        LIMIT ?
    """
    rows = conn.execute(sql, [fts_query, *allowed, limit]).fetchall()
    out = []
    for row in rows:
        d = dict(row)
        d.pop("body", None)
        out.append(d)
    return out


def transition(conn: sqlite3.Connection, record_id: int, target: str,
               actor: str, comment: str = "") -> dict:
    row = conn.execute("SELECT status FROM records WHERE id=?", (record_id,)).fetchone()
    if not row:
        raise KeyError(f"document {record_id} introuvable")
    current = row["status"]
    if target not in TRANSITIONS.get(current, []):
        raise ValueError(f"transition invalide : {current} → {target}")
    at = now_iso()
    conn.execute("UPDATE records SET status=?, updated_at=?, entree_etat_le=?, "
                 "version=version+1 WHERE id=?",
                 (target, at, at, record_id))
    audit(conn, record_id, f"transition:{current}->{target}", actor, comment)
    conn.commit()
    return get_record(conn, record_id)


# ───────────────────────────────────────────────────── parapheur

def add_visa(conn: sqlite3.Connection, record_id: int, payload: dict,
             signature_png: bytes | None = None) -> dict:
    """Enregistre un visa et, pour le rôle signataire, certifie le document."""
    row = conn.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
    if not row:
        raise KeyError(f"document {record_id} introuvable")
    record = dict(row)

    role = payload.get("role", "viseur")
    if role not in parapheur.ROLE_LABEL:
        raise ValueError("rôle invalide : redacteur, viseur ou signataire")
    name = (payload.get("signer_name") or "").strip()
    if not name:
        raise ValueError("le champ 'signer_name' est obligatoire")
    type_visa = payload.get("type_visa", "electronique")
    if type_visa not in ("electronique", "papier"):
        raise ValueError("type_visa invalide : electronique ou papier")

    at = now_iso()
    empreinte = hashlib.sha256(
        f"{record_id}|{role}|{name}|{at}|{record.get('sha256') or ''}".encode()
    ).hexdigest()

    cur = conn.execute(
        """INSERT INTO visas(record_id, role, signer_name, signer_title, type_visa,
                             commentaire, at, signature_png, empreinte)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (record_id, role, name, payload.get("signer_title"), type_visa,
         payload.get("commentaire"), at, signature_png, empreinte),
    )
    # l'acteur porté au journal est l'identifiant de connexion, distinct du
    # nom affiché sur le PDF : deux homonymes restent distinguables en audit.
    audit_actor = payload.get("_login") or name
    vid = cur.lastrowid
    audit(conn, record_id, f"visa:{role}", audit_actor,
          f"{role} par {name} ({type_visa}) empreinte {empreinte[:12]}")

    # le signataire fait avancer le circuit vers « signé »
    if role == "signataire" and record["status"] == "vise":
        conn.execute("UPDATE records SET status='signe', updated_at=?, "
                     "entree_etat_le=?, version=version+1 WHERE id=?",
                     (at, at, record_id))
        audit(conn, record_id, "transition:vise->signe", audit_actor,
              "visa du signataire")
    conn.commit()

    visa = dict(conn.execute("SELECT * FROM visas WHERE id=?", (vid,)).fetchone())
    visa.pop("signature_png", None)
    return visa


def list_visas(conn: sqlite3.Connection, record_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT id, record_id, role, signer_name, signer_title, type_visa,
                  commentaire, at, empreinte, (signature_png IS NOT NULL) AS a_image
           FROM visas WHERE record_id=? ORDER BY id""", (record_id,)).fetchall()
    return [dict(r) for r in rows]


def visas_raw(conn: sqlite3.Connection, record_id: int) -> list[dict]:
    """Version interne, avec l'image de signature (pour le rendu PDF)."""
    rows = conn.execute("SELECT * FROM visas WHERE record_id=? ORDER BY id",
                        (record_id,)).fetchall()
    return [dict(r) for r in rows]


def _court(ip: str) -> str:
    """Adresse IP abrégée : « 196.201.12.0 » plutôt que « 196.201.12.47 ».

    Le journal doit permettre de distinguer « consultation depuis le bureau »
    de « consultation depuis l'étranger », pas de retrouver un poste. Une
    adresse complète est une donnée personnelle (loi 025-2023, art. 27).
    """
    ip = (ip or "").strip()
    # une adresse de test (127.0.0.1) n'a rien d'une donnée personnelle : la
    # tronquer donnerait « 127.0.0.0 », qui ne veut rien dire dans un journal
    if ip in ("127.0.0.1", "::1", "localhost"):
        return "poste local"
    if ip.count(".") == 3:
        return ip.rsplit(".", 1)[0] + ".0"
    if ":" in ip:
        return ":".join(ip.split(":")[:4]) + "::"
    return ip


def e(x) -> str:
    """Échappement HTML — la page du lien est publique, donc exposée.

    Un nom de correspondant ou un titre saisis par un agent finissent dans
    du HTML servi sans authentification : sans échappement, un titre bien
    choisi exécuterait du script chez le comptable qui ouvre le lien.
    """
    return (str(x if x is not None else "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#39;"))


def reference_courte(record: dict) -> str:
    """La forme qu'on peut imprimer et recopier : le numéro, pas l'intitulé.

    Beaucoup de courriers sont enregistrés sous leur objet complet
    (« Courrier arrivé n° 0432/2026/SGG »). Imprimer cela dans une URL donne
    une adresse de 74 caractères, que le vérificateur ne recopiera jamais et
    que le PDF tronquera. On en extrait donc le numéro officiel
    (« 0432/2026/SGG »), qui est la forme utilisée à l'oral et sur le
    tampon ; l'intitulé complet reste retrouvé par find_by_reference.
    """
    ref = (record.get("reference") or "").strip()
    if not ref:
        return str(record["id"])
    m = re.search(r"\d{1,6}\s*/\s*\d{4}\s*/\s*[A-Z]{1,6}", ref)
    if m:
        return m.group(0).replace(" ", "")
    return ref


def etape_chaine(record: dict, visas: int = 0) -> dict:
    """Où en est ce document dans le circuit, et que peut-on faire ensuite ?

    L'interface n'affichait qu'une étiquette (« Visé »). Un agent qui ouvre
    un dossier a besoin de voir la chaîne entière : ce qui est fait, ce qui
    reste, et qui bloque. On renvoie donc les cinq étapes avec leur état,
    plutôt que de laisser le client recalculer une règle de gestion.
    """
    statut = record.get("status") or "recu"
    rejete = statut == "rejete"
    try:
        rang = CHAINE.index(statut)
    except ValueError:
        rang = -1                     # rejeté : hors chaîne
    etapes = []
    for i, cle in enumerate(CHAINE):
        if rejete:
            etat = "fait" if i == 0 else "hors"
        elif i < rang:
            etat = "fait"
        elif i == rang:
            etat = "courant"
        else:
            etat = "a_venir"
        etapes.append({"cle": cle, "etat": etat})
    return {
        "statut": statut,
        "etapes": etapes,
        "rang": rang,
        "total": len(CHAINE),
        "rejete": rejete,
        "suivantes": TRANSITIONS.get(statut, []),
        "visas": visas,
        # ce qui manque pour avancer, en clair : c'est ce que l'agent cherche
        "attente": ("rejeté — aucune suite" if rejete else
                    "circuit terminé" if not TRANSITIONS.get(statut) else
                    f"en attente de « {TRANSITIONS[statut][0]} »"),
    }


def verify_url(record: dict, cle: bytes | None = None) -> str:
    """URL de vérification imprimée sur le bordereau et encodée dans le QR.

    Elle porte la **référence** et son cachet, jamais l'identifiant seul :
    sans cachet, /verifier/1, /verifier/2, /verifier/3… laisseraient
    énumérer tout le fonds. Le cachet est un HMAC de la référence, recalculé
    à partir d'une clé conservée dans la base — un jeton de lien dirait
    « ce document », un cachet dit « cette référence-là ».
    """
    from urllib.parse import quote
    ref = reference_courte(record)
    url = f"{liens.base_url()}/verifier/{quote(ref, safe='')}"
    if cle:
        from auth import cachet_reference
        url += "?c=" + cachet_reference(ref, cle)
    return url


# ─────────────────────────────────────────────────── dossiers (WebDAV)

ROOT_FOLDERS = ["Courrier Arrivée", "Courrier Départ", "Pièces Comptables",
                "Ressources Humaines", "Marchés & Contrats"]

# Taxonomie par défaut : celle d'une administration gabonaise, en français.
# Elle est modifiable depuis l'administration — ce n'est qu'un point de départ.
TYPES_DEFAUT = [
    # code           libellé            préfixe  dossier de rattachement
    ("courrier",     "Courrier",         "CA",    "Courrier Arrivée"),
    ("courrier_dep", "Courrier départ",  "CD",    "Courrier Départ"),
    ("note",         "Note de service",  "NS",    "Courrier Départ"),
    ("circulaire",   "Circulaire",       "CIRC",  "Courrier Départ"),
    ("decision",     "Décision",         "DEC",   "Courrier Départ"),
    ("facture",      "Facture",          "FAC",   "Pièces Comptables"),
    ("marche",       "Marché public",     "MP",   "Marchés & Contrats"),
    ("contrat",      "Contrat",          "CTR",  "Marchés & Contrats"),
    ("personnel",    "Pièce du personnel", "RH",  "Ressources Humaines"),
    ("rapport",      "Rapport",          "RAP",   "Courrier Arrivée"),
    ("recu",         "Reçu de versement", "VR",   "Pièces Comptables"),
]


def ensure_root_folders(conn: sqlite3.Connection) -> None:
    ts = now_iso()
    for name in ROOT_FOLDERS:
        conn.execute("INSERT OR IGNORE INTO folders(path, created_at) VALUES (?,?)",
                     (name, ts))
    conn.commit()


def ensure_taxonomie(conn: sqlite3.Connection) -> None:
    """Pose la taxonomie par défaut si la table est vide.

    On n'écrase jamais un réglage existant : l'administration garde la main.
    """
    if conn.execute("SELECT 1 FROM types_document LIMIT 1").fetchone():
        return
    for i, (code, libelle, prefixe, _dossier) in enumerate(TYPES_DEFAUT):
        conn.execute(
            "INSERT INTO types_document(code, libelle, prefixe, numero, annee, actif, ordre) "
            "VALUES (?,?,?,1,0,1,?)", (code, libelle, prefixe, i))
    conn.commit()


def reprendre_sequences(conn: sqlite3.Connection) -> int:
    """Aligne les compteurs sur les références déjà attribuées.

    Une base antérieure à la taxonomie peut contenir des références « à la
    main » qui ressemblent déjà au format `PRÉFIXE/ANNÉE/NUMÉRO` (ou qui
    citent ce numéro). Sans cette reprise, le registre redémarrerait à 1 et
    délivrerait deux fois le même numéro — l'erreur la plus coûteuse dans un
    bureau d'ordre, parce qu'elle est invisible.
    """
    corriges = 0
    annee = int(now_iso()[:4])
    for t in liste_types(conn):
        prefixe = re.escape(t["prefixe"] or t["code"].upper()[:4])
        # deux écritures coexistent dans les bureaux d'ordre :
        #   CA/2026/0042   et   0432/2026/SGG   (numéro puis année)
        motifs = [re.compile(rf"{prefixe}\s*/\s*{annee}\s*/\s*(\d{{1,6}})", re.I)]
        if t["code"] == "courrier":
            # le courrier arrivé s'écrit traditionnellement « 0432/2026/SGG » :
            # numéro d'abord. On ne l'applique qu'à ce type — l'étendre aux
            # autres ferait hériter une facture du numéro du courrier.
            motifs.append(re.compile(rf"(?<!\d)(\d{{1,6}})\s*/\s*{annee}", re.I))
        plus_grand = 0
        for row in conn.execute("SELECT reference, title FROM records WHERE deleted=0"):
            for texte in (row["reference"] or "", row["title"] or ""):
                for motif in motifs:
                    for m in motif.finditer(texte):
                        plus_grand = max(plus_grand, int(m.group(1)))
        if plus_grand and (t["annee"] != annee or t["numero"] <= plus_grand):
            conn.execute("UPDATE types_document SET annee=?, numero=? WHERE code=?",
                         (annee, plus_grand + 1, t["code"]))
            corriges += 1
    conn.commit()
    return corriges


def liste_types(conn: sqlite3.Connection, actifs_seulement: bool = False) -> list[dict]:
    where = "WHERE actif=1" if actifs_seulement else ""
    return [dict(r) for r in conn.execute(
        f"SELECT code, libelle, prefixe, numero, annee, actif, ordre "
        f"FROM types_document {where} ORDER BY ordre, libelle")]


def dossier_par_defaut(conn: sqlite3.Connection, code: str) -> str:
    """Dossier où ranger un type de pièce (règle d'héritage)."""
    for c, _libelle, _prefixe, dossier in TYPES_DEFAUT:
        if c == code:
            return dossier
    return "Courrier Arrivée"


def prochaine_reference(conn: sqlite3.Connection, code: str) -> str:
    """Prend le prochain numéro et renvoie la référence administrative.

    « CA/2026/0007 » plutôt que « KELI-2026-000007 » : c'est le format qu'un
    agent inscrit dans un registre, et celui qu'un destinataire cite au
    téléphone. La séquence repart à 1 chaque année, comme un registre.

    La prise de numéro est faite d'un seul UPDATE conditionnel : deux dépôts
    simultanés ne peuvent pas obtenir le même numéro.
    """
    with _db_lock:
        row = conn.execute("SELECT prefixe, numero, annee FROM types_document "
                           "WHERE code=?", (code,)).fetchone()
        if not row:
            prefixe = code.upper()[:4]
            row = {"prefixe": prefixe, "numero": 1, "annee": 0}
        prefixe = row["prefixe"] or code.upper()[:4]
        annee = int(now_iso()[:4])
        numero = row["numero"] if row["annee"] == annee else 1
        while True:
            # UPDATE conditionnel : la base arbitre. S'il a été devancé par un
            # autre dépôt, on relit et on recommence — jamais deux fois le
            # même numéro, même sous forte concurrence.
            cur = conn.execute(
                "UPDATE types_document SET numero=numero+1, annee=? "
                "WHERE code=? AND annee=? AND numero=?",
                (annee, code, annee, numero))
            if cur.rowcount:
                break
            etat = conn.execute("SELECT annee, numero FROM types_document "
                                "WHERE code=?", (code,)).fetchone()
            if etat is None:
                raise ValueError(f"type inconnu : {code}")
            if etat["annee"] != annee:
                numero = 1
                conn.execute("UPDATE types_document SET annee=?, numero=1 WHERE code=?",
                             (annee, code))
            else:
                numero = etat["numero"]
        conn.commit()
        return f"{prefixe}/{annee}/{numero:04d}"


def all_folder_paths(conn: sqlite3.Connection) -> list[str]:
    return [r["path"] for r in conn.execute("SELECT path FROM folders ORDER BY path")]


def folder_exists(conn: sqlite3.Connection, path: str) -> bool:
    return conn.execute("SELECT 1 FROM folders WHERE path=?", (path,)).fetchone() is not None


def create_folder(conn: sqlite3.Connection, path: str) -> None:
    if not path:
        raise ValueError("chemin vide")
    parent = os.path.dirname(path).replace("\\", "/")
    if parent and not folder_exists(conn, parent):
        raise ValueError(f"le dossier parent « {parent} » n'existe pas")
    conn.execute("INSERT INTO folders(path, created_at) VALUES (?,?)", (path, now_iso()))
    conn.commit()


def delete_folder(conn: sqlite3.Connection, path: str) -> None:
    """Refuse la suppression d'un dossier non vide : on ne perd rien par
    accident depuis un lecteur réseau monté."""
    if any(p.startswith(path + "/") for p in all_folder_paths(conn)):
        raise ValueError("le dossier contient des sous-dossiers")
    n = conn.execute("SELECT COUNT(*) c FROM records WHERE folder_path=? AND deleted=0",
                     (path,)).fetchone()["c"]
    if n:
        raise ValueError(f"le dossier contient {n} document(s)")
    conn.execute("DELETE FROM folders WHERE path=?", (path,))
    conn.commit()


def ingest_file(conn: sqlite3.Connection, filename: str, data: bytes,
                folder: str, actor: str = "webdav", title: str | None = None) -> dict:
    """Crée un document depuis un fichier déposé (WebDAV, dossier surveillé).

    Le titre est dérivé du nom de fichier : c'est ce qui permet de respecter
    la « règle des 3 champs » — l'utilisateur n'a rien à saisir. Le dossier
    fournit les métadonnées que l'on aurait autrement demandées à la main.
    """
    if not data:
        raise ValueError("fichier vide")
    if webdav.should_ignore(filename):
        raise ValueError("fichier ignoré (verrou ou temporaire)")
    base = os.path.splitext(os.path.basename(filename))[0]
    clean_title = (title or base).replace("_", " ").replace("-", " ").strip() or "Sans titre"
    payload = {
        "title": clean_title,
        "reference": None,
        "doc_type": "courrier",
        "direction": "arrivee",
        "classification": "interne",
        "owner": actor,
    }
    record = create_record(conn, payload)
    conn.execute("UPDATE records SET folder_path=? WHERE id=?", (folder, record["id"]))
    conn.commit()
    record = attach_file(conn, record["id"], data, os.path.basename(filename), actor)
    return record


def courriel_deja_vu(conn: sqlite3.Connection, message_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM courriels WHERE message_id=?",
                       (message_id,)).fetchone()
    return dict(row) if row else None


def deposer_courriel(conn: sqlite3.Connection, message: dict,
                     dossier: str | None = None) -> dict:
    """Transforme un message en documents. Idempotent par Message-ID.

    Renvoie {documents: [...], ignore: bool, motif: str, deja_vu: bool}.
    Un message sans pièce jointe n'est pas une erreur : il est consigné comme
    ignoré — un bureau d'ordre doit pouvoir dire « reçu, sans suite ».
    """
    identifiant = message.get("message_id") or \
        hashlib.sha256((message.get("sujet", "") + (message.get("date") or "") +
                        (message.get("expediteur") or "")).encode()).hexdigest()
    deja = courriel_deja_vu(conn, identifiant)
    if deja:
        # Rejouer un import ne renvoie pas d'accusé : il a déjà été envoyé
        # (ou refusé) la première fois. Mais l'agent doit le savoir — sinon
        # il renverra le message « pour être sûr », et créera la boucle que
        # les garde-fous évitent.
        return {"documents": json.loads(deja["documents"] or "[]"),
                "ignore": bool(deja["ignore"]), "motif": deja["motif"],
                "deja_vu": True,
                "accuse": {"etat": deja["accuse_etat"] or "non_tente",
                           "motif": deja["accuse_motif"] or "",
                           "deja": True}}

    # le classement hérite de l'adresse réellement destinataire : c'est la
    # « métadonnée portée par le dossier », sans rien demander à l'agent
    adresse = (message.get("destinataire")
               or os.environ.get("KELI_BOITE_ADRESSE", "contrats@ged.entreprise.ga"))
    doc_type, dossier = mailbox.analyser_dossier_imap(adresse)
    retenues, refus = mailbox.choisir_pieces(message)
    sujet = mailbox.objet_document(message)
    expediteur = message.get("expediteur") or "inconnu"

    if not retenues:
        motif = "aucune pièce exploitable" + ((" — " + " ; ".join(refus)) if refus else "")
        conn.execute(
            "INSERT INTO courriels(message_id, recu_le, expediteur, sujet, documents, "
            "ignore, motif) VALUES (?,?,?,?,?,?,?)",
            (identifiant, now_iso(), expediteur, sujet, "[]", 1, motif))
        audit(conn, None, "courriel_ignore", "boite-arrivee",
              f"{expediteur} — {sujet[:80]} : {motif[:120]}")
        conn.commit()
        # Un message qui ANNONCE des pièces et n'en porte aucune est le cas
        # le plus net du contrôle — et c'est justement celui auquel la
        # branche « reçu, sans suite » s'applique. Le traiter ici n'est pas
        # une duplication : c'est le seul endroit où on sait qu'il n'y a
        # rien à ouvrir.
        controle = annonces.controler(message.get("corps") or "", [], refus)
        manque = enregistrer_annonce(conn, identifiant, [], controle)
        # « reçu, sans suite » se dit aussi : l'expéditeur doit savoir que
        # son message est arrivé et qu'il n'y avait rien à enregistrer.
        # Aucune référence à donner, mais l'information évite un appel.
        accuse = envoyer_accuse(conn, message, identifiant, [])
        return {"documents": [], "ignore": True, "motif": motif,
                "deja_vu": False, "accuse": accuse, "manque": manque}

    crees = []
    for piece in retenues:
        payload = {
            "title": sujet,
            "reference": None,
            "doc_type": doc_type,
            "direction": "arrivee",
            "correspondent": message.get("nom_expediteur") or expediteur,
            "doc_date": (message.get("date") or "")[:10] or None,
            "classification": "interne",
            "owner": expediteur,
            "body": message.get("corps") or "",
            "_actor": "boite-arrivee",
        }
        record = create_record(conn, payload)
        conn.execute("UPDATE records SET folder_path=? WHERE id=?",
                     (dossier, record["id"]))
        conn.commit()
        record = attach_file(conn, record["id"], piece["data"], piece["filename"],
                             "boite-arrivee")
        audit(conn, record["id"], "courriel_recu", "boite-arrivee",
              f"de {expediteur} — pièce {piece['filename']}")
        crees.append({"id": record["id"], "reference": record["reference"],
                      "filename": piece["filename"]})
        conn.execute("INSERT OR IGNORE INTO courriel_documents(message_id, record_id, "
                     "reference) VALUES (?,?,?)",
                     (identifiant, record["id"], record["reference"]))
        conn.commit()

    if refus:
        audit(conn, crees[0]["id"] if crees else None, "courriel_piece_refusee",
              "boite-arrivee", " ; ".join(refus)[:160])

    # Ce qui était annoncé et qui n'est pas là. Le contrôle ne bloque RIEN :
    # un courrier incomplet reste un courrier, et refuser l'enregistrement
    # pour une pièce manquante obligerait l'agent à contourner le logiciel —
    # il déposerait le fichier à la main, et le manque deviendrait invisible.
    controle = annonces.controler(message.get("corps") or "",
                                  [p["filename"] for p in retenues], refus)
    manque = enregistrer_annonce(conn, identifiant, crees, controle)

    conn.execute(
        "INSERT INTO courriels(message_id, recu_le, expediteur, sujet, documents, "
        "ignore, motif) VALUES (?,?,?,?,?,?,?)",
        (identifiant, now_iso(), expediteur, sujet,
         json.dumps(crees, ensure_ascii=False), 0, " ; ".join(refus) or None))
    conn.commit()

    # L'accusé part une fois la pièce en sûreté : si le relais tombe, le
    # document est déjà dans le circuit. L'ordre inverse perdrait le dossier
    # pour un incident de messagerie.
    accuse = envoyer_accuse(conn, message, identifiant,
                            [d["reference"] for d in crees if d.get("reference")])
    return {"documents": crees, "ignore": False, "motif": " ; ".join(refus),
            "deja_vu": False, "accuse": accuse, "manque": manque}


# ─────────────────────────────────────────── relances

def envoyer_relance(conn: sqlite3.Connection, annonce_id: int, niveau: str,
                    acteur: str) -> dict:
    """Prépare, envoie, consigne — dans cet ordre, et jamais à moitié.

    Trois refus avant l'envoi, et chacun a sa raison :
      * le manque doit avoir été CONFIRMÉ. Relancer sur un dossier « à
        vérifier », c'est réclamer une pièce qu'on n'a pas constatée absente ;
      * il faut une adresse. On n'invente pas un destinataire, et on ne
        l'écrit pas « à qui de droit » ;
      * il faut un relais configuré. Un envoi qui échoue faute de relais
        n'apprend rien à personne et laisse une trace d'échec inutile — on
        refuse AVANT de composer.

    Ce qui part est la lettre ; ce qui reste est la trace. Si l'envoi échoue,
    on l'enregistre aussi : une relance ratée doit se voir, sinon l'agent
    croit avoir relancé et le dossier attend encore deux semaines.
    """
    # La même source que l'écran : `pieces_dues` calcule l'âge, le niveau et
    # le destinataire. Recalculer ces trois choses ici en aurait fait une
    # seconde vérité — et elles ont divergé au premier essai (le destinataire
    # manquait, l'envoi a refusé).
    d = next((x for x in relances.pieces_dues(conn) if x["id"] == annonce_id), None)
    if d is None:
        row = conn.execute("SELECT id FROM pieces_annoncees WHERE id=?",
                           (annonce_id,)).fetchone()
        if not row:
            raise KeyError(f"annonce {annonce_id} introuvable")
        raise ValueError("le manque n'a pas été confirmé : rien à réclamer")
    if not d.get("manquantes"):
        raise ValueError("aucune pièce nommée : rien à réclamer")

    cfg = smtp_out.config(conn)
    if not cfg.get("configure"):
        raise ValueError("relais non configuré : la relance ne peut pas partir")
    ok, motif = smtp_out.destinataire_acceptable(
        d.get("expediteur") or "", cfg.get("expediteur", ""))
    if not ok:
        raise ValueError(f"destinataire refusé — {motif}")

    lettre = relances.rediger(d, niveau)
    courriel = smtp_out.composer(cfg, lettre["destinataire"], lettre["sujet"],
                                 [r for r in [d.get("reference")] if r],
                                 message_id_origine=d.get("message_id") or "",
                                 corps=lettre["corps"],
                                 sujet_impose=lettre["sujet"])
    try:
        resultat = smtp_out.envoyer(cfg, courriel, lettre["destinataire"])
        etat, motif_echec = ("envoye", "") if resultat.ok else \
            ("echec", f"{resultat.motif}" +
             (f" — {resultat.detail}" if resultat.detail else ""))
    except Exception as exc:            # une composition cassée se dit
        etat, motif_echec = "echec", f"composition : {exc}"[:200]

    maintenant = now_iso()
    conn.execute(
        """INSERT INTO relances(annonce_id, record_id, destinataire, sujet,
                                niveau, envoyee_le, envoyee_par, etat, motif)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (annonce_id, d.get("record_id"), lettre["destinataire"], lettre["sujet"],
         niveau, maintenant, acteur, etat, motif_echec[:240]))
    if etat == "envoye":
        conn.execute("UPDATE pieces_annoncees SET nb_relances=nb_relances+1, "
                     "derniere_relance=? WHERE id=?", (maintenant, annonce_id))
    audit(conn, d.get("record_id"),
          "relance_envoyee" if etat == "envoye" else "relance_echouee", acteur,
          f"{lettre['destinataire']} — {relances.NIVEAUX[niveau][0]} de "
          f"{', '.join(d['manquantes'])[:100]}"
          + ("" if etat == "envoye" else f" — {motif_echec[:80]}"))
    conn.commit()
    return {"id": conn.execute("SELECT last_insert_rowid() i").fetchone()["i"],
            "etat": etat, "motif": motif_echec, "niveau": niveau,
            "destinataire": lettre["destinataire"], "sujet": lettre["sujet"],
            "manquantes": d["manquantes"]}


# ─────────────────────────────────────────── pièces annoncées

def enregistrer_annonce(conn: sqlite3.Connection, message_id: str,
                        crees: list[dict], controle: dict) -> dict:
    """Range le résultat du contrôle, s'il y a quelque chose à ranger.

    On n'écrit RIEN quand tout est là, ou quand le message ne parle pas de
    pièces. Une table qui contient tous les messages ne se lit plus : elle ne
    garde que les dossiers qui demandent un regard.
    """
    if not controle or controle.get("niveau") in (None, "aucune"):
        return {"statut": "rien", "manquantes": []}
    manquantes = controle.get("manquantes") or []
    niveau = controle.get("niveau")
    # Trois cas, et un seul point d'écriture :
    #   certain + des manquantes → « manquante » : on l'affirme ;
    #   probable + des manquantes → « a_verifier » : on le soupçonne ;
    #   douteux                   → « a_verifier » : on n'a pas pu conclure.
    # Le doute n'est pas « rien » : un contrôle qui ne rend que ses certitudes
    # ne dit pas sa couverture, et on finit par croire qu'il voit tout.
    if niveau == "douteux":
        if not controle.get("recues"):
            return {"statut": "rien", "manquantes": []}
        statut = "a_verifier"
    elif manquantes:
        statut = "manquante" if niveau == "certain" else "a_verifier"
    else:
        return {"statut": "complet", "manquantes": []}

    rid = crees[0]["id"] if crees else None
    ann = controle.get("annonce") or {}
    conn.execute(
        """INSERT INTO pieces_annoncees(message_id, record_id, annoncees, recues,
                                        statut, niveau, manquantes, source, regle,
                                        constate_le)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (message_id, rid, controle.get("annoncees") or 0,
         controle.get("recues") or 0, statut, niveau,
         json.dumps(manquantes, ensure_ascii=False),
         (ann.get("source") or "")[:400],
         ((ann.get("regle") or controle.get("motif")) or "")[:200], now_iso()))
    if manquantes:
        detail = (f"{len(manquantes)} pièce(s) annoncée(s) non reçue(s) : "
                  + ", ".join(manquantes)[:160])
        audit(conn, rid, "annonce_manquante", "boite-arrivee", detail)
    conn.commit()
    return {"statut": statut, "manquantes": manquantes,
            "annoncees": controle.get("annoncees"),
            "recues": controle.get("recues"), "motif": controle.get("motif", "")}


def liste_annonces(conn: sqlite3.Connection, statut: str | None = None,
                   limite: int = 50) -> list[dict]:
    """Les dossiers incomplets, du plus récent au plus ancien."""
    where, args = "", []
    if statut:
        where = "WHERE a.statut=?"
        args.append(statut)
    rows = conn.execute(
        f"""SELECT a.*, c.sujet, c.expediteur
              FROM pieces_annoncees a
              LEFT JOIN courriels c ON c.message_id = a.message_id
              {where}
             -- les dossiers à trancher d'abord, puis les tranchés du plus
             -- récent au plus ancien. L'écran n'a pas à faire ce tri, et le
             -- faire côté serveur évite qu'un historique volumineux chasse
             -- de la liste le dossier qui attend encore.
             ORDER BY (a.decision IS NULL) DESC, COALESCE(a.traite_le, a.constate_le) DESC
             LIMIT ?""", args + [limite]).fetchall()
    sortie = []
    for r in rows:
        d = dict(r)
        try:
            d["manquantes"] = json.loads(d.get("manquantes") or "[]")
        except ValueError:
            d["manquantes"] = []
        # ce que le dossier attend, dit une fois et au bon endroit
        if d.get("decision") == "confirmee":
            d["attente"] = "manque confirmé — pièce toujours attendue"
        elif d.get("statut") == "ignoree":
            d["attente"] = "fausse alerte du contrôle"
        elif d.get("statut") == "manquante":
            d["attente"] = "la pièce annoncée manque"
        else:
            d["attente"] = "à vérifier par l'agent"
        sortie.append(d)
    return sortie


def traiter_annonce(conn: sqlite3.Connection, annonce_id: int, decision: str,
                    acteur: str, note: str = "") -> dict:
    """L'agent tranche : la pièce manque vraiment, ou elle était là.

    Deux décisions seulement, et toutes deux laissent une trace. « confirmee »
    veut dire que le bureau d'ordre a constaté l'absence — c'est un fait
    administratif, il se dit à l'expéditeur si on le relance. « ignoree » veut
    dire que la machine s'est trompée : c'est précieux, parce que c'est la
    seule mesure de la qualité du contrôle, et le seul moyen de le corriger.
    """
    if decision not in ("confirmee", "ignoree"):
        raise ValueError("décision invalide : confirmee ou ignoree")
    # statut et décision ne sont pas la même chose : un dossier « manquante »
    # qu'on confirme doit RESTER « manquante » (la pièce manque toujours) et
    # garder sa liste de pièces ; seule sa décision est prise. Écraser le
    # statut faisait disparaître de l'historique le nom de ce qui manque —
    # c'est-à-dire l'information qu'on venait de relire.
    row = conn.execute("SELECT * FROM pieces_annoncees WHERE id=?",
                       (annonce_id,)).fetchone()
    if not row:
        raise KeyError(f"annonce {annonce_id} introuvable")
    # Un dossier déjà tranché ne se tranche pas deux fois : sinon on perd la
    # trace de qui a décidé quoi, et l'historique devient un brouillon. Pour
    # revenir sur une décision, la voie est le journal d'audit, pas ce bouton.
    if row["decision"]:
        raise ValueError(f"annonce {annonce_id} déjà tranchée "
                         f"({row['decision']} par {row['traite_par']})")
    # Le statut ne change que si l'agent a dit que la machine s'était trompée :
    # un manque confirmé reste un manque, et sa liste de pièces reste lisible.
    statut = "ignoree" if decision == "ignoree" else row["statut"]
    conn.execute(
        "UPDATE pieces_annoncees SET statut=?, decision=?, traite_le=?, traite_par=? "
        "WHERE id=?",
        (statut, decision, now_iso(), acteur, annonce_id))
    manquantes = json.loads(row["manquantes"] or "[]")
    audit(conn, row["record_id"],
          "annonce_" + ("confirmee" if decision == "confirmee" else "infirmee"),
          acteur,
          (f"manque confirmé : {', '.join(manquantes)[:140]}" if decision == "confirmee"
           else f"faux positif du contrôle : {', '.join(manquantes)[:140]}")
          + (f" — {note[:80]}" if note else ""))
    conn.commit()
    # la ligne telle que l'API la rend ailleurs : « manquantes » est une liste,
    # pas la chaîne JSON stockée. Deux formes pour la même donnée obligent le
    # client à connaître le stockage — et il finirait par se tromper.
    rendu = dict(conn.execute("SELECT * FROM pieces_annoncees WHERE id=?",
                              (annonce_id,)).fetchone())
    try:
        rendu["manquantes"] = json.loads(rendu.get("manquantes") or "[]")
    except ValueError:
        rendu["manquantes"] = []
    return rendu


# ─────────────────────────────────────────── accusé de réception

# L'interrupteur d'administration. Rangé dans `secrets` : un réglage de
# service, pas une donnée métier, et il survit à la sauvegarde.
ACCUSE_REGLAGE = "accuse_reception"


def accuse_actif(conn: sqlite3.Connection) -> bool:
    """L'interrupteur, actif par défaut. `0`/`non`/`off` le coupent."""
    try:
        ligne = conn.execute("SELECT valeur FROM secrets WHERE nom=?",
                             (ACCUSE_REGLAGE,)).fetchone()
    except sqlite3.Error:
        return True
    if ligne is None:
        return True                      # défaut : activé
    return str(ligne["valeur"]).strip().lower() not in ("0", "non", "off", "false", "")


def regler_accuse(conn: sqlite3.Connection, actif: bool) -> None:
    conn.execute("INSERT INTO secrets(nom, valeur) VALUES (?,?) "
                 "ON CONFLICT(nom) DO UPDATE SET valeur=excluded.valeur",
                 (ACCUSE_REGLAGE, "1" if actif else "0"))
    conn.commit()


def _noter_accuse(conn: sqlite3.Connection, identifiant: str, etat: str,
                  motif: str) -> None:
    conn.execute("UPDATE courriels SET accuse_etat=?, accuse_le=?, accuse_motif=? "
                 "WHERE message_id=?", (etat, now_iso(), motif[:300], identifiant))
    conn.commit()


# Le plan de reprise. 5 min, 1 h, 6 h, puis une fois par jour : on ne martèle
# pas un relais en panne (c'est ainsi qu'on se fait bloquer), et on ne
# renonce pas au bout d'un incident d'un quart d'heure.
REPRISE_DELAI_MIN = [5, 60, 360, 1440]
REPRISE_MAX_ESSAIS = len(REPRISE_DELAI_MIN)     # 4 tentatives après l'échec initial


def _dans(minutes: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).replace(
        microsecond=0).isoformat().replace("+00:00", "Z")


def planifier_reprise(conn: sqlite3.Connection, identifiant: str,
                      motif: str) -> dict:
    """Un échec passager est remis en file ; un échec définitif, non.

    La distinction n'est pas cosmétique : réessayer toutes les 5 minutes
    d'écrire à une adresse qui n'existe pas fatigue le relais, et un relais
    qui reçoit trop de rejets classe l'expéditeur en indésirable. On ne
    retente donc que ce qui peut guérir : relais muet, réseau coupé, mot de
    passe changé. Une adresse invalide ne guérira pas.
    """
    ligne = conn.execute("SELECT accuse_essais, accuse_motif FROM courriels "
                         "WHERE message_id=?", (identifiant,)).fetchone()
    essais = int((ligne["accuse_essais"] if ligne else 0) or 0) + 1
    # un refus d'adresse ou un robot ne se répare pas : inutile d'insister
    définitif = any(m in (motif or "").lower() for m in (
        "adresse", "domaine", "destinataire rejeté", "expéditeur rejeté",
        "n'annonce pas starttls", "n'accepte pas starttls",
        "compte d'expédition refusé"))
    if définitif or essais > REPRISE_MAX_ESSAIS:
        conn.execute("UPDATE courriels SET accuse_essais=?, accuse_prochain=NULL, "
                     "accuse_derniere_tentative=? WHERE message_id=?",
                     (essais, now_iso(), identifiant))
        conn.commit()
        return {"reprise": False, "essais": essais,
                "motif": "échec définitif" if définitif else "tentatives épuisées"}
    # essais=1 (premier échec constaté) → 5 min ; essais=2 → 1 h ; etc.
    delai = REPRISE_DELAI_MIN[min(essais - 1, len(REPRISE_DELAI_MIN) - 1)]
    conn.execute("UPDATE courriels SET accuse_essais=?, accuse_prochain=?, "
                 "accuse_derniere_tentative=? WHERE message_id=?",
                 (essais, _dans(delai), now_iso(), identifiant))
    conn.commit()
    return {"reprise": True, "essais": essais, "dans_minutes": delai}


def reprendre_accuses(conn: sqlite3.Connection, limite: int = 10,
                      acteur: str = "file-accuses") -> dict:
    """Remet en envoi les accusés dont l'heure est venue. Renvoie le bilan.

    Appelée par le travailleur, jamais par l'écran : elle ouvre des sessions
    SMTP, qui peuvent prendre vingt secondes chacune. Une requête HTTP ne
    doit pas attendre ça.
    """
    maintenant = now_iso()
    bilan = {"en_attente": 0, "envoyes": 0, "encore_en_echec": 0,
             "abandonnes": 0, "details": []}
    # `accuse_prochain IS NULL` est inclus : un échec survenu avant la mise
    # en place de la file (ou dont l'échéance s'est perdue) ne doit pas
    # dormir indéfiniment. On le reprend, le planificateur le remettra au
    # propre ou l'abandonnera.
    lignes = conn.execute(
        """SELECT message_id, expediteur, sujet, accuse_essais, documents
           FROM courriels
           WHERE accuse_etat = 'echec'
             AND (accuse_prochain IS NULL OR accuse_prochain <= ?)
           ORDER BY coalesce(accuse_prochain, '') LIMIT ?""",
        (maintenant, limite)).fetchall()
    for ligne in lignes:
        bilan["en_attente"] += 1
        message = {"expediteur": ligne["expediteur"], "sujet": ligne["sujet"],
                   "message_id": ligne["message_id"], "entetes": {}}
        # les références sont dans le JSON des documents : on les relit pour
        # que l'accusé retardé cite les mêmes références que s'il était parti
        try:
            refs = [d.get("reference") for d in json.loads(ligne["documents"] or "[]")
                    if d.get("reference")]
        except (ValueError, TypeError):
            refs = []
        resultat = envoyer_accuse(conn, message, ligne["message_id"], refs,
                                  reprise=True)
        if resultat["etat"] == "envoye":
            bilan["envoyes"] += 1
        else:
            suite = planifier_reprise(conn, ligne["message_id"],
                                      resultat.get("motif") or "échec")
            if suite.get("reprise"):
                bilan["encore_en_echec"] += 1
            else:
                bilan["abandonnes"] += 1
                audit(conn, None, "accuse_abandonne", acteur,
                      f"{ligne['expediteur']} — {suite.get('motif')} après "
                      f"{suite.get('essais')} tentative(s)")
                conn.commit()
        bilan["details"].append({"message_id": ligne["message_id"],
                                 "etat": resultat["etat"]})
    return bilan


def etat_reprise(conn: sqlite3.Connection) -> dict:
    """Ce que la file attend, pour l'écran d'administration."""
    lignes = conn.execute(
        """SELECT COUNT(*) n,
                  SUM(CASE WHEN accuse_prochain IS NULL OR accuse_prochain <= ?
                           THEN 1 ELSE 0 END) dues
           FROM courriels WHERE accuse_etat = 'echec'""",
        (now_iso(),)).fetchone()
    return {"en_echec": lignes["n"] or 0, "dues": lignes["dues"] or 0,
            "max_essais": REPRISE_MAX_ESSAIS,
            "delais_minutes": REPRISE_DELAI_MIN}


def envoyer_accuse(conn: sqlite3.Connection, message: dict, identifiant: str,
                   references: list[str], cfg: dict | None = None,
                   reprise: bool = False) -> dict:
    """Décide, envoie, consigne. Renvoie {etat, destinataire, motif}.

    Cet envoi n'est jamais bloquant pour le dépôt : un relais lent ne doit
    pas retarder l'entrée d'un document dans le circuit. On envoie après la
    remise, et un échec se répare — la pièce, elle, est déjà enregistrée.
    """
    # la base d'abord : un relais réglé depuis l'écran s'applique aussitôt
    cfg = cfg if cfg is not None else smtp_out.config(conn)
    expediteur = message.get("expediteur") or ""
    dest = message.get("expediteur") or ""

    # 1) l'administration a-t-elle coupé l'envoi ?
    if not accuse_actif(conn):
        _noter_accuse(conn, identifiant, "desactive", "interrupteur d'administration")
        audit(conn, None, "accuse_desactive", "boite-arrivee",
              f"{dest} — envoi des accusés désactivé")
        return {"etat": "desactive", "destinataire": dest,
                "motif": "envoi des accusés désactivé"}

    # 2) un robot ne reçoit rien (RFC 3834, et le bon sens)
    refus_entete = smtp_out.empeche_par_entete(message)
    if refus_entete:
        _noter_accuse(conn, identifiant, "refuse", refus_entete)
        audit(conn, None, "accuse_refuse", "boite-arrivee", f"{dest} — {refus_entete}")
        return {"etat": "refuse", "destinataire": dest, "motif": refus_entete}

    # 3) l'adresse est-elle celle d'un humain ?
    ok, motif = smtp_out.destinataire_acceptable(dest, cfg.get("expediteur", ""))
    if not ok:
        _noter_accuse(conn, identifiant, "refuse", motif)
        audit(conn, None, "accuse_refuse", "boite-arrivee", f"{dest} — {motif}")
        return {"etat": "refuse", "destinataire": dest, "motif": motif}

    # 4) déjà envoyé ? L'idempotence est en base, pas dans l'appelant.
    deja = conn.execute(
        "SELECT accuse_etat FROM courriels WHERE message_id=?", (identifiant,)).fetchone()
    if deja is not None and deja["accuse_etat"] == "envoye":
        return {"etat": "deja", "destinataire": dest,
                "motif": "accusé déjà envoyé pour ce message"}

    # 5) pas de relais configuré : on le dit, on ne fait pas semblant
    if not cfg.get("configure"):
        _noter_accuse(conn, identifiant, "echec",
                      cfg.get("message") or "relais non configuré")
        audit(conn, None, "accuse_non_envoye", "boite-arrivee",
              f"{dest} — {cfg.get('message') or 'relais non configuré'}")
        motif_cfg = cfg.get("message") or "relais non configuré"
        # Le relais absent est justement ce qui se répare : l'administrateur
        # le règle, et les accusés en souffrance doivent repartir sans qu'on
        # les renvoie un par un. On garde donc la pièce en file, avec un
        # délai long pour ne pas balayer une file inutilement toutes les 5 min.
        if not reprise:
            conn.execute("UPDATE courriels SET accuse_essais=0, accuse_prochain=? "
                         "WHERE message_id=?", (_dans(1440), identifiant))
            conn.commit()
        return {"etat": "echec", "destinataire": dest, "motif": motif_cfg,
                "reprise": True}

    # 6) envoi
    sujet = message.get("sujet") or mailbox.objet_document(message)
    try:
        courriel = smtp_out.composer(cfg, dest, sujet, references,
                                     message_id_origine=message.get("message_id") or "")
        resultat = smtp_out.envoyer(cfg, courriel, dest)
    except Exception as exc:          # une composition cassée ne bloque rien
        _noter_accuse(conn, identifiant, "echec", f"composition : {exc}"[:200])
        audit(conn, None, "accuse_non_envoye", "boite-arrivee",
              f"{dest} — composition : {exc}"[:200])
        return {"etat": "echec", "destinataire": dest, "motif": str(exc)[:200]}

    if resultat.ok:
        _noter_accuse(conn, identifiant, "envoye", "")
        audit(conn, None, "accuse_envoye", "boite-arrivee",
              f"{dest} — {', '.join(references)}")
        return {"etat": "envoye", "destinataire": dest, "motif": "",
                "duree_ms": resultat.duree_ms}

    motif_echec = f"{resultat.motif}" + (f" — {resultat.detail}" if resultat.detail else "")
    _noter_accuse(conn, identifiant, "echec", motif_echec)
    audit(conn, None, "accuse_non_envoye", "boite-arrivee",
          f"{dest} — {motif_echec}"[:240])
    # Un relais muet n'est pas une adresse fausse : on remet en file. La
    # reprise elle-même est décidée par le planificateur, jamais ici, pour
    # qu'un échec définitif ne consomme pas quatre tentatives inutiles.
    suite = {} if reprise else planifier_reprise(conn, identifiant, motif_echec)
    return {"etat": "echec", "destinataire": dest, "motif": motif_echec,
            "reprise": suite.get("reprise"), "essais": suite.get("essais"),
            "prochain": suite.get("dans_minutes")}


def accuses_du_document(conn: sqlite3.Connection, record_id: int) -> list[dict]:
    """Les accusés envoyés à propos de cette pièce, pour la fiche.

    Le lien passe par la référence : c'est elle que l'accusé cite, et elle
    survit à la suppression du courriel d'origine.
    """
    return [dict(r) for r in conn.execute(
        """SELECT c.expediteur AS destinataire, c.sujet, c.recu_le,
                  coalesce(c.accuse_etat, 'non_tente') AS etat,
                  c.accuse_le AS envoye_le, c.accuse_motif AS motif
           FROM courriel_documents d JOIN courriels c ON c.message_id = d.message_id
           WHERE d.record_id = ? ORDER BY c.recu_le DESC LIMIT 20""",
        (record_id,))]


def folder_of(record: dict) -> str:
    return record.get("folder_path") or ""


def dav_entries(conn: sqlite3.Connection, folder: str, name: str = "") -> list[dict]:
    """Entrées enfant d'un dossier, prêtes pour le Multi-Status."""
    entries = []
    prefix = (folder + "/") if folder else ""
    for p in all_folder_paths(conn):
        # enfants DIRECTS uniquement : soit « <dossier>/<nom> », soit
        # « <nom> » à la racine. Le test précédent laissait passer tous les
        # dossiers à tous les niveaux (arborescence plate).
        if not p.startswith(prefix):
            continue
        reste = p[len(prefix):]
        if not reste or "/" in reste:
            continue
        entries.append({"name": reste, "is_dir": True, "id": None})
    rows = conn.execute(
        "SELECT id, filename, title, size_bytes, updated_at, sha256 FROM records "
        "WHERE folder_path=? AND deleted=0 ORDER BY id", (folder,)).fetchall()
    for r in rows:
        fname = r["filename"] or (r["title"] + ".pdf")
        entries.append({"name": fname, "is_dir": False, "id": r["id"],
                        "size": r["size_bytes"], "updated_at": r["updated_at"],
                        "sha256": r["sha256"]})
    return entries


def find_record_in_folder(conn: sqlite3.Connection, folder: str, fname: str):
    rows = conn.execute(
        "SELECT id FROM records WHERE folder_path=? AND deleted=0 "
        "AND (filename=? OR title=?)", (folder, fname, os.path.splitext(fname)[0])).fetchall()
    return rows[-1]["id"] if rows else None


# ─────────────────────────────────── rattachement par QR (scan entrant)

def parse_qr_payload(text: str) -> str | None:
    """Extrait la référence d'un contenu de QR.

    Le bordereau encode « KELI|<référence>|<empreinte tronquée> ». On accepte
    aussi une URL de vérification, au cas où le QR viendrait d'une autre
    source.
    """
    text = (text or "").strip()
    if text.startswith("KELI|"):
        parts = text.split("|")
        return parts[1] if len(parts) > 1 else None
    m = re.search(r"/verifier/([^/?#\s]+)", text)
    if m:
        from urllib.parse import unquote
        return unquote(m.group(1))
    return None


def find_by_reference(conn: sqlite3.Connection, ref: str):
    """Retrouve le document visé par une référence lue dans un QR.

    Trois voies, de la plus stricte à la plus tolérante : le champ
    `reference`, l'identifiant numérique, puis la référence **citée dans
    l'intitulé** — c'est le cas courant d'un courrier enregistré sous son
    objet (« Courrier arrivé n° 0432/2026/SGG ») sans champ dédié. Sans
    cette dernière voie, le scan d'une liasse créerait un doublon.
    """
    row = conn.execute("SELECT id FROM records WHERE reference=? AND deleted=0",
                       (ref,)).fetchone()
    if row:
        return row["id"]
    if ref.isdigit():
        row = conn.execute("SELECT id FROM records WHERE id=? AND deleted=0",
                           (int(ref),)).fetchone()
        if row:
            return row["id"]
    # Voie tolérante : la référence peut être noyée dans le champ `reference`
    # (« Courrier arrivé n° 0432/2026/SGG ») ou dans l'intitulé. On compare
    # après normalisation (casse, accents, ponctuation), du plus spécifique
    # au plus général, sans jamais accepter un fragment trop court.
    cible = _norm_ref(ref)
    if len(cible) >= 5:
        candidats = conn.execute(
            "SELECT id, reference, title, filename FROM records WHERE deleted=0 "
            "ORDER BY id").fetchall()
        for critere in ("reference", "title", "filename"):
            for r in candidats:
                if cible in _norm_ref(r[critere] or ""):
                    return r["id"]
    return None


def _norm_ref(texte: str) -> str:
    """Casse, accents et ponctuation neutralisés, séparés par une espace."""
    t = strip_accents(str(texte)).lower()
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " " + " ".join(t.split()) + " "


def scan_payload(filename: str, data: bytes) -> dict | None:
    """Tente de lire un QR dans un fichier scanné. Renvoie None si absent.

    On ne décode QUE le PNG : c'est ce que produisent les scanners en mode
    « Scan vers dossier », et les images multipages (TIFF, PDF) demanderaient
    un décodeur supplémentaires. Ne pas prétendre couvrir ce qu'on ne couvre
    pas fait partie de la fiabilité.
    """
    if not filename.lower().endswith(".png"):
        return None
    try:
        texte = qrdecode.decode_png(data)
    except Exception:
        return None
    if not texte:
        return None
    ref = parse_qr_payload(texte)
    if not ref:
        return None
    return {"qr": texte, "reference": ref}


def ingest_scan(conn: sqlite3.Connection, filename: str, data: bytes,
                folder: str, actor: str = "scanner") -> dict:
    """Ingère un scan : rattache au document d'origine si un QR est lisible.

    Sans QR : comportement normal (nouveau document).
    Avec QR : le scan devient une NOUVELLE VERSION du document visé, et un
    visa « papier » y est consigné — c'est exactement le retour de la liasse
    signée à l'encre. On évite ainsi le doublon que produirait un import naïf.
    """
    info = scan_payload(filename, data)
    if info:
        rid = find_by_reference(conn, info["reference"])
        if rid is not None:
            rec = attach_file(conn, rid, data, filename, actor)
            audit(conn, rid, "scan_rattache", actor,
                  f"QR lu : {info['qr'][:48]} — scan rattaché automatiquement")
            # Rôle « papier » et non « viseur » : le rattachement prouve qu'une
            # liasse est revenue signée, il n'accorde aucun droit de signature
            # ni de transition dans le circuit.
            add_visa(conn, rid, {
                "role": "papier",
                "signer_name": "Signature manuscrite (scan)",
                "signer_title": "Retour de liasse signée",
                "type_visa": "papier",
                "commentaire": f"rattaché par QR depuis {filename}",
                # l'acteur du journal est l'automate qui a rattaché la pièce,
                # jamais la mention apposée pour la lisibilité du PDF
                "_login": actor,
            })
            rec = get_record(conn, rid)
            rec["_rattachement"] = {"reference": info["reference"], "qr": info["qr"]}
            return rec
    rec = ingest_file(conn, filename, data, folder, actor)
    return rec


def sync_delta(conn: sqlite3.Connection, since: str, limit: int = 200) -> dict:
    """Synchronisation différentielle : ne transporte que ce qui a changé.

    C'est la fonction qui rend l'outil utilisable sur VSAT / 3G saturée :
    un poste rural se resynchronise en quelques kilo-octets, pas en dizaines
    de mégaoctets.
    """
    rows = conn.execute(
        """SELECT id, reference, title, doc_type, direction, correspondent,
                  doc_date, classification, status, owner, tags, filename,
                  sha256, size_bytes, updated_at, version, deleted
           FROM records WHERE updated_at > ? ORDER BY updated_at ASC LIMIT ?""",
        (since, limit),
    ).fetchall()
    items = [dict(r) for r in rows]
    cursor = items[-1]["updated_at"] if items else since
    return {
        "server_time": now_iso(),
        "cursor": cursor,
        "count": len(items),
        "has_more": len(items) == limit,
        "items": items,
    }


def stats(conn: sqlite3.Connection) -> dict:
    total = conn.execute("SELECT COUNT(*) c FROM records WHERE deleted=0").fetchone()["c"]
    by_status = {r["status"]: r["c"] for r in conn.execute(
        "SELECT status, COUNT(*) c FROM records WHERE deleted=0 GROUP BY status")}
    by_class = {r["classification"]: r["c"] for r in conn.execute(
        "SELECT classification, COUNT(*) c FROM records WHERE deleted=0 GROUP BY classification")}
    total_bytes = conn.execute("SELECT COALESCE(SUM(size_bytes),0) s FROM records").fetchone()["s"]
    return {
        "documents": total,
        "par_statut": by_status,
        "par_classification": by_class,
        "volume_octets": total_bytes,
        "piste_audit": conn.execute("SELECT COUNT(*) c FROM audit").fetchone()["c"],
    }


# ─────────────────────────────────────────────────────────── serveur HTTP stdlib

def json_bytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")



def parse_multipart(body: bytes, content_type: str) -> dict:
    """Décodeur multipart/form-data minimal (une seule image attendue).

    Réimplémenté pour rester sans dépendance : on n'a besoin que de récupérer
    un fichier PNG et quelques champs texte. Toute anomalie renvoie un
    dictionnaire vide plutôt que de lever une exception.
    """
    marker = "boundary="
    if marker not in content_type:
        return {}
    boundary = content_type.split(marker, 1)[1].strip().strip('"')
    delim = b"--" + boundary.encode()
    out: dict = {}
    for part in body.split(delim):
        if not part.strip() or part.strip() == b"--":
            continue
        head, _, data = part.partition(b"\r\n\r\n")
        if not _:
            continue
        m = re.search(rb'name="([^"]+)"', head)
        if not m:
            continue
        name = m.group(1).decode("utf-8", "replace")
        fname = re.search(rb'filename="([^"]*)"', head)
        data = data.rstrip(b"\r\n")
        out[name] = {"filename": fname.group(1).decode() if fname else None, "data": data}
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "KELI/1.0"
    db_path = DEFAULT_DB
    quiet = False

    def log_message(self, fmt, *args):  # journal minimal, pas de télémétrie
        if not self.quiet:
            sys.stderr.write("[%s] %s\n" % (now_iso(), fmt % args))

    # ── utilitaires ──────────────────────────────────────────
    def _send(self, status: int, body: bytes, ctype: str = "application/json; charset=utf-8",
              extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj, extra: dict | None = None):
        self._send(status, json_bytes(obj), extra=extra)

    def _err(self, status: int, msg: str):
        self._json(status, {"erreur": msg})

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _json_body(self) -> dict:
        raw = self._body()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSON invalide : {exc}")

    # ── routage ──────────────────────────────────────────────
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urlparse(self.path)
        path, qs = parsed.path, parse_qs(parsed.query)
        try:
            if path == "/" or path.startswith("/static/"):
                return self._serve_static(path)
            if path.startswith("/dav"):
                if not self._dav_auth_ok():
                    return self._dav_denied()
                try:
                    parts = webdav.safe_url_path(path[len("/dav"):])
                except ValueError:
                    return self._err(400, "chemin invalide")
                if not parts:
                    return self._err(405, "la racine n'est pas téléchargeable")
                folder, name = "/".join(parts[:-1]), parts[-1]
                with connect(self.db_path) as conn:
                    rid = find_record_in_folder(conn, folder, name)
                    if rid is None:
                        return self._err(404, "fichier introuvable")
                    row = conn.execute(
                        "SELECT b.data, r.filename, r.sha256 FROM blobs b "
                        "JOIN records r ON r.id=b.record_id WHERE b.record_id=?",
                        (rid,)).fetchone()
                    if not row:
                        return self._err(404, "aucun contenu attaché")
                    data = bytes(row["data"])
                return self._send(200, data, ctype=webdav.mime_type(name), extra={
                    "ETag": '"%s"' % (row["sha256"] or "")[:32],
                    "Content-Disposition": f'inline; filename="{name}"'})
            if path == "/api/auth/moi":
                # 401 et non 200 : c'est ce que l'interface teste pour
                # décider d'afficher l'écran de connexion.
                u = self._current_user()
                if not u:
                    return self._json(401, {"erreur": "non authentifié",
                                            "utilisateur": None})
                return self._json(200, {"utilisateur": u})
            if path == "/api/users":
                if self._require("administrer") is None:
                    return
                with connect(self.db_path) as conn:
                    return self._json(200, {"utilisateurs": auth.list_users(conn)})
            if path == "/api/audit/verifier":
                if self._require("administrer") is None:
                    return
                with connect(self.db_path) as conn:
                    return self._json(200, auth.verify_chain(conn))
            if path == "/api/types":
                if self._require("rechercher") is None:
                    return
                with connect(self.db_path) as conn:
                    return self._json(200, {"types": liste_types(conn)})
            if path == "/api/relances":
                # Ce qui reste dû, et ce qui est déjà parti. Lecture ouverte
                # à qui peut rechercher : un manque que seul l'administrateur
                # voit n'est jamais réclamé.
                if self._require("rechercher") is None:
                    return
                with connect(self.db_path) as conn:
                    avec_droit = [c for c, r in auth.CLASS_RANK.items()
                                  if r <= auth.CLASS_RANK[auth.max_classification(
                                      self._current_user())]]
                    dues = [d for d in relances.pieces_dues(conn)
                            if (d.get("classification") or "public") in avec_droit]
                    return self._json(200, {
                        "dues": dues,
                        "historique": relances.relances_faites(conn, 50),
                        "etat": relances.etat(conn),
                    })
            if path == "/api/relances/apercu":
                # La lettre, telle qu'elle partira. L'agent la relit avant de
                # décider : une relance qu'on n'a pas lue ne s'envoie pas.
                if self._require("rechercher") is None:
                    return
                annonce_id = int((qs.get("annonce") or ["0"])[0])
                niveau = (qs.get("niveau") or ["premiere"])[0]
                with connect(self.db_path) as conn:
                    dues = {d["id"]: d for d in relances.pieces_dues(conn)}
                    d = dues.get(annonce_id)
                    if not d:
                        return self._err(404, "aucun manque confirmé pour ce dossier")
                    # le cloisonnement vaut pour la LETTRE aussi : elle cite
                    # l'objet du dossier et la pièce manquante. La liste était
                    # filtrée, l'aperçu ne l'était pas — une habilitation qui
                    # ne protège que l'écran de liste ne protège rien.
                    rec = conn.execute("SELECT classification FROM records "
                                       "WHERE id=?", (d.get("record_id"),)).fetchone() \
                        if d.get("record_id") else None
                    if rec and not auth.can(self._current_user(), "lire",
                                            {"classification": rec["classification"]}):
                        return self._err(403, "dossier hors de votre habilitation")
                    try:
                        lettre = relances.rediger(d, niveau)
                    except ValueError as exc:
                        return self._err(400, str(exc))
                return self._json(200, lettre)
            if path == "/api/annonces":
                # Les dossiers dont une pièce annoncée n'est pas arrivée.
                # Lecture ouverte à tout compte qui peut rechercher : ce n'est
                # pas une donnée sensible, c'est un état de dossier — et un
                # manque que seul l'administrateur voit n'est jamais comblé.
                if self._require("rechercher") is None:
                    return
                statut = (qs.get("statut") or ["manquante"])[0]
                if statut not in ("manquante", "a_verifier", "confirmee",
                                  "ignoree", "toutes"):
                    return self._err(400, "statut inconnu")
                with connect(self.db_path) as conn:
                    avec_droit = [c for c, r in auth.CLASS_RANK.items()
                                  if r <= auth.CLASS_RANK[auth.max_classification(
                                      self._current_user())]]
                    # le cloisonnement s'applique ici comme ailleurs : un
                    # dossier confidentiel ne se signale pas à un lecteur
                    lignes = []
                    for a in liste_annonces(conn, None if statut == "toutes" else statut,
                                            limite=100):
                        rec = None
                        if a["record_id"]:
                            rec = conn.execute(
                                "SELECT classification FROM records WHERE id=?",
                                (a["record_id"],)).fetchone()
                        if rec and rec["classification"] not in avec_droit:
                            continue
                        lignes.append(a)
                    return self._json(200, {
                        "annonces": lignes,
                        "etat": annonces.etat(conn, avec_droit),
                        "statut": statut,
                    })
            if path == "/api/courriels":
                if self._require("rechercher") is None:
                    return
                with connect(self.db_path) as conn:
                    recents = [dict(r) for r in conn.execute(
                        "SELECT recu_le, expediteur, sujet, ignore, motif, "
                        "accuse_etat, accuse_le FROM courriels "
                        "ORDER BY recu_le DESC LIMIT 20")]
                    total = conn.execute("SELECT COUNT(*) c FROM courriels").fetchone()["c"]
                etat = BOITE.etat() if BOITE is not None else {
                    "active": False, "message": "boîte non configurée "
                    "(KELI_IMAP_HOTE, KELI_IMAP_UTILISATEUR, KELI_IMAP_MOTDEPASSE)"}
                return self._json(200, {"boite": etat, "traites": total,
                                        "recents": recents})
            if path == "/api/accuses":
                if self._require("administrer") is None:
                    return
                with connect(self.db_path) as conn:
                    actif = accuse_actif(conn)
                    compte = {r["etat"]: r["n"] for r in conn.execute(
                        "SELECT coalesce(accuse_etat,'non_tente') AS etat, "
                        "COUNT(*) n FROM courriels GROUP BY 1")}
                    relais = smtp_out.etat(smtp_out.config(conn))
                    file_reprise = etat_reprise(conn)
                return self._json(200, {"relais": relais, "actif": actif,
                                        "comptes": compte, "file": file_reprise})
            if path == "/api/sessions":
                if self._require("administrer") is None:
                    return
                with connect(self.db_path) as conn:
                    return self._json(200, {"sessions": auth.active_sessions(conn)})
            if path == "/api/health":
                return self._json(200, {"statut": "ok", "heure": now_iso()})
            if path == "/api/stats":
                if self._require("administrer") is None:
                    return
                with connect(self.db_path) as conn:
                    return self._json(200, stats(conn))
            if path == "/api/echeances":
                # Ce que le bureau d'ordre doit voir en ouvrant l'écran :
                # ce qui est en retard, ce qui va l'être, et pourquoi.
                if self._require("rechercher") is None:
                    return
                with connect(self.db_path) as conn:
                    c = echeances.controle(conn)
                    return self._json(200, {
                        "aujourdhui": c["aujourdhui"],
                        "delais": c["delais"],
                        "attentes": echeances.ATTENTES,
                        "en_retard": [self._ligne_echeance(x) for x in c["depassees"]],
                        "echeance_proche": [self._ligne_echeance(x) for x in c["imminentes"]],
                        "sans_date": len(c["inconnues"]),
                    })
            if path == "/api/a-traiter":
                if self._require("rechercher") is None:
                    return
                # la file de travail ne montre que ce que l'appelant a le
                # droit de lire : un cloisonnement qui ne s'applique pas à la
                # file de travail n'est pas un cloisonnement, c'est un menu
                user = self._current_user()
                avec_droit = {c for c, r in auth.CLASS_RANK.items()
                              if r <= auth.CLASS_RANK[auth.max_classification(user)]}
                limite = min(100, max(1, int((qs.get("limite") or ["20"])[0])))
                with connect(self.db_path) as conn:
                    f = echeances.a_traiter(conn, limite=200)
                    vues = [x for x in f["file"] if x["classification"] in avec_droit]
                    return self._json(200, {
                        "file": vues[:limite], "total": f["total"],
                        "visibles": len(vues), "maintenant": f["maintenant"],
                    })
            if path == "/api/search":
                user = self._require("rechercher")
                if user is None:
                    return
                q = (qs.get("q") or [""])[0]
                limit = int((qs.get("limit") or ["20"])[0])
                # L'habilitation est celle du COMPTE. Le paramètre « hab »
                # autrefois accepté du client permettait de lire les documents
                # confidentiels en changeant l'URL : il est ignoré.
                hab = auth.max_classification(user)
                with connect(self.db_path) as conn:
                    return self._json(200, {"requete": q, "habilitation": hab,
                                            "resultats": search(conn, q, limit, hab)})
            if path == "/api/sync":
                if self._require("rechercher") is None:
                    return
                since = (qs.get("since") or ["1970-01-01T00:00:00Z"])[0]
                limit = int((qs.get("limit") or ["200"])[0])
                with connect(self.db_path) as conn:
                    return self._json(200, sync_delta(conn, since, limit))
            m = re.fullmatch(r"/api/records/(\d+)", path)
            if m:
                with connect(self.db_path) as conn:
                    rec = get_record(conn, int(m.group(1)))
                user = self._require("lire", rec)
                if user is None:
                    return
                with connect(self.db_path) as conn:
                    _v = conn.execute("SELECT COUNT(*) AS n FROM visas WHERE record_id=?",
                                      (rec["id"],)).fetchone()["n"]
                rec = dict(rec)
                rec["chaine"] = etape_chaine(rec, _v)
                with connect(self.db_path) as conn:
                    rec["accuses"] = accuses_du_document(conn, rec["id"])
                return self._json(200, rec)
            if path == "/api/ocr":
                # réservé à l'administration : c'est un état d'exploitation,
                # pas une donnée de service
                if self._require("administrer") is None:
                    return
                with connect(self.db_path) as conn:
                    return self._json(200, ocr.en_attente(conn))
            m = re.fullmatch(r"/api/records/(\d+)/liens", path)
            if m:
                with connect(self.db_path) as conn:
                    rec = get_record(conn, int(m.group(1)))
                    if self._require("lire", rec) is None:
                        return
                    sortie = liens.lister(conn, rec["id"])
                    for ligne in sortie:
                        ligne["essais_restants"] = max(0, liens.CODE_ESSAIS_MAX -
                                                       int(ligne.get("essais") or 0)) \
                            if ligne.get("protection") == "code" else None
                        ligne["journal"] = liens.consultations(conn, ligne["id"], 20)
                    return self._json(200, {"liens": sortie})
            m = re.fullmatch(r"/api/records/(\d+)/audit", path)
            if m:
                with connect(self.db_path) as conn:
                    _rec = get_record(conn, int(m.group(1)))
                if self._require("lire", _rec) is None:
                    return
                with connect(self.db_path) as conn:
                    rows = conn.execute(
                        "SELECT * FROM audit WHERE record_id=? ORDER BY id", (int(m.group(1)),)
                    ).fetchall()
                    return self._json(200, {"piste": [dict(r) for r in rows]})
            if path == "/api/arborescence":
                if self._require("rechercher") is None:
                    return
                with connect(self.db_path) as conn:
                    return self._json(200, {
                        "dossiers": all_folder_paths(conn),
                        "hotfolder": HOTFOLDER.status() if HOTFOLDER else None,
                    })
            if path == "/api/parapheur/a-traiter":
                if self._require("viser") is None:
                    return
                with connect(self.db_path) as conn:
                    rows = conn.execute(
                        """SELECT r.id, r.reference, r.title, r.status, r.updated_at,
                                  r.classification, r.ocr_etat, r.ocr_voie,
                                  (SELECT COUNT(*) FROM visas v WHERE v.record_id=r.id) AS visas
                           FROM records r
                           WHERE r.deleted=0 AND r.status IN ('recu','en_traitement','vise')
                           ORDER BY r.updated_at DESC LIMIT 50""").fetchall()
                    # le parapheur dessine le même circuit : l'agent voit, sur
                    # la pièce qu'il doit viser, où elle en est de la chaîne
                    sortie = []
                    for x in rows:
                        d = dict(x)
                        d["chaine"] = etape_chaine(d, d.get("visas") or 0)
                        sortie.append(d)
                    return self._json(200, {"documents": sortie})
            if path == "/api/agent":
                if self._require("lire") is None:
                    return
                # l'état du greffier et du connecteur distant : l'administration
                # doit pouvoir vérifier d'un coup d'œil que rien ne sort
                return self._json(200, {"greffier": agent.etat(),
                                        "distant": llm.etat()})
            m = re.fullmatch(r"/api/records/(\d+)/propositions", path)
            if m:
                with connect(self.db_path) as conn:
                    rid = int(m.group(1))
                    rec = get_record(conn, rid)     # 404 si absent
                    if rec is None:
                        return self._err(404, "document introuvable")
                    # le texte de la pièce ne sort pas de son habilitation :
                    # c'est la même règle que pour la fiche elle-même
                    if self._require("lire", rec) is None:
                        return
                    texte = texte_de_piece(conn, rid)
                    types = [r["code"] for r in conn.execute(
                        "SELECT code FROM types_document WHERE actif=1")]
                    nom_exp = nom_expediteur_de(conn, rid)
                    resultat = agent.examiner(texte, nom_exp, types) if texte else \
                        {"propositions": [], "empreinte": "", "caracteres": 0,
                         "manquants": list(agent.CHAMPS_GERES),
                         "motif": "aucun texte : la pièce n'a pas encore été lue par l'OCR"}
                    # Le connecteur distant ne complète le local que s'il est
                    # réglé ; il ne le remplace pas, il propose en plus. Et il
                    # ne s'appelle QUE si on le demande : afficher une fiche
                    # n'est pas un acte d'envoi. Sans cette condition, ouvrir
                    # un dossier suffirait à transmettre son texte à un tiers,
                    # à l'insu de l'agent qui le consulte.
                    distant = llm.etat()
                    demande = (qs.get("distant") or [""])[0] == "1"
                    if distant["utilisable"] and texte and demande:
                        loin = llm.proposer(texte, rec.get("classification", "interne"),
                                            types)
                        resultat["distant"] = {"actif": loin.get("actif", False),
                                               "motif": loin.get("motif", ""),
                                               "propositions": loin.get("propositions", [])}
                    else:
                        resultat["distant"] = {"actif": False,
                                               "motif": distant["motif"],
                                               "propositions": []}
                    resultat["doublons"] = doublons_probables(conn, rid, texte)
                    return self._json(200, resultat)
            m = re.fullmatch(r"/api/records/(\d+)/visas", path)
            if m:
                with connect(self.db_path) as conn:
                    rid = int(m.group(1))
                    rec = get_record(conn, rid)     # 404 si absent
                if self._require("lire", rec) is None:
                    return
                with connect(self.db_path) as conn:
                    return self._json(200, {"visas": list_visas(conn, rid)})
            m = re.fullmatch(r"/api/records/(\d+)/parapheur\.pdf", path)
            if m:
                with connect(self.db_path) as conn:
                    rid = int(m.group(1))
                    record = get_record(conn, rid)
                if self._require("lire", record) is None:
                    return
                with connect(self.db_path) as conn:
                    pdf = parapheur.annexe_signatures(record, visas_raw(conn, rid))
                return self._send(200, pdf, ctype="application/pdf", extra={
                    "Content-Disposition": f'inline; filename="annexe-visa-{rid}.pdf"'})
            m = re.fullmatch(r"/api/records/(\d+)/bordereau\.pdf", path)
            if m:
                with connect(self.db_path) as conn:
                    rid = int(m.group(1))
                    record = get_record(conn, rid)
                if self._require("lire", record) is None:
                    return
                with connect(self.db_path) as conn:
                    from auth import cle_cachet
                    url = verify_url(record, cle_cachet(conn))
                pdf = parapheur.bordereau_impression(record, url)
                return self._send(200, pdf, ctype="application/pdf", extra={
                    "Content-Disposition": f'attachment; filename="bordereau-{rid}.pdf"'})
            m = re.fullmatch(r"/api/records/(\d+)/garde\.pdf", path)
            if m:
                with connect(self.db_path) as conn:
                    rid = int(m.group(1))
                    record = get_record(conn, rid)
                if self._require("lire", record) is None:
                    return
                with connect(self.db_path) as conn:
                    from auth import cle_cachet
                    url = verify_url(record, cle_cachet(conn))
                pdf = parapheur.page_de_garde(record, url)
                return self._send(200, pdf, ctype="application/pdf", extra={
                    "Content-Disposition": f'inline; filename="garde-{rid}.pdf"'})
            m = re.fullmatch(r"/lien/([A-Za-z0-9_-]{12,64})", path)
            if m:
                return self._page_lien(m.group(1))
            m = re.fullmatch(r"/lien/([A-Za-z0-9_-]{12,64})/fichier", path)
            if m:
                return self._fichier_lien(m.group(1))
            m = re.fullmatch(r"/document/(\d+)", path)
            if m:
                # lien interne : exige une session, contrairement à /lien/
                rec = None
                with connect(self.db_path) as conn:
                    try:
                        rec = get_record(conn, int(m.group(1)))
                    except KeyError:
                        return self._err(404, "document introuvable")
                if self._require("lire", rec) is None:
                    return
                return self._page_lien_interne(rec)
            m = re.fullmatch(r"/verifier/([^/?#]+)", path)
            if m:
                cachet = (parse_qs(urlparse(self.path).query).get("c") or [""])[0]
                return self._page_verification(unquote(m.group(1)), cachet)
            m = re.fullmatch(r"/api/records/(\d+)/file", path)
            if m:
                with connect(self.db_path) as conn:
                    rec = get_record(conn, int(m.group(1)))
                if self._require("lire", rec) is None:
                    return
                with connect(self.db_path) as conn:
                    row = conn.execute("SELECT b.data, r.filename, r.sha256 FROM blobs b "
                                       "JOIN records r ON r.id=b.record_id WHERE b.record_id=?",
                                       (int(m.group(1)),)).fetchone()
                    if not row:
                        return self._err(404, "aucun fichier attaché")
                    data = bytes(row["data"])
                    return self._send(200, data, ctype="application/octet-stream",
                                      extra={"Content-Disposition":
                                             f'attachment; filename="{row["filename"] or "document"}"',
                                             "X-Content-SHA256": row["sha256"] or ""})
            if path == "/api/records":
                user = self._require("rechercher")
                if user is None:
                    return
                avec_droit = [c for c, r in auth.CLASS_RANK.items()
                              if r <= auth.CLASS_RANK[auth.max_classification(user)]]
                marks = ",".join("?" for _ in avec_droit)
                with connect(self.db_path) as conn:
                    rows = conn.execute(
                        f"""SELECT id, reference, title, doc_type, direction, correspondent,
                                   doc_date, classification, status, owner, updated_at,
                                   size_bytes, folder_path, filename,
                                   ocr_etat, ocr_voie
                            FROM records WHERE deleted=0 AND classification IN ({marks})
                            ORDER BY updated_at DESC LIMIT 100""", avec_droit).fetchall()
                    # l'état de chaîne accompagne chaque ligne : la carte de
                    # l'interface dessine le circuit sans requête de plus
                    sortie = []
                    for r in rows:
                        d = dict(r)
                        d["chaine"] = etape_chaine(d)
                        sortie.append(d)
                    return self._json(200, {"resultats": sortie})
            return self._err(404, "route inconnue")
        except KeyError as exc:
            return self._err(404, str(exc))
        except ValueError as exc:
            return self._err(400, str(exc))
        except Exception as exc:  # pragma: no cover
            return self._err(500, f"erreur interne : {exc}")

    def do_POST(self):
        parsed = urlparse(self.path)
        path, qs = parsed.path, parse_qs(parsed.query)
        # Garde-fou anti-CSRF (voir la note sur `cookie_session`) : un POST
        # d'état dont l'Origin/Referer désigne un autre site est refusé.
        # La connexion et le code d'un lien protégé n'ont pas encore de
        # session à protéger, mais les refuser aussi ne coûte rien et évite
        # qu'un site tiers ouvre une session au nom de l'agent.
        if not self._origine_autorisee():
            return self._json(403, {"erreur": "requête venue d'un autre site"})
        try:
            # Balayer la file maintenant, plutôt que d'attendre le tour du
            # travailleur. Réservé à l'administration : c'est une opération
            # d'exploitation, et elle ouvre des sessions SMTP.
            if path == "/api/accuses/reprendre":
                user = self._require("administrer")
                if user is None:
                    return
                with connect(self.db_path) as conn:
                    # on force l'échéance : « essaie maintenant » est un
                    # geste explicite, il ne doit pas rester sans effet
                    conn.execute("UPDATE courriels SET accuse_prochain=? "
                                 "WHERE accuse_etat='echec'", (now_iso(),))
                    conn.commit()
                    bilan = reprendre_accuses(conn, limite=20, acteur=user["username"])
                    audit(conn, None, "accuse_reprise_manuelle", user["username"],
                          f"{bilan['envoyes']} envoyé(s), {bilan['encore_en_echec']} "
                          f"en échec, {bilan['abandonnes']} abandonné(s)")
                    conn.commit()
                    file_reprise = etat_reprise(conn)
                return self._json(200, {**bilan, "file": file_reprise})
            # réglage du relais depuis l'écran : un service en production
            # n'attend pas un redémarrage pour recevoir son relais
            if path == "/api/accuses/relais":
                user = self._require("administrer")
                if user is None:
                    return
                corps = self._json_body()
                with connect(self.db_path) as conn:
                    # Un hôte vide est un ordre : « désactive le relais ». Le
                    # distinguer d'un champ absent (None) est ce qui permet de
                    # couper un relais sans redémarrer ni laisser un relais
                    # mort continuer à recevoir les tentatives.
                    if "hote" in corps and not (corps.get("hote") or "").strip():
                        smtp_out.enregistrer_reglages(conn, hote="", port=None,
                                                      securite=None)
                        audit(conn, None, "smtp_reglage", user["username"],
                              "relais désactivé")
                        conn.commit()
                        return self._json(200, {"relais": smtp_out.etat(
                            smtp_out.config(conn))})
                    smtp_out.enregistrer_reglages(
                        conn,
                        hote=(corps.get("hote") or "").strip() or None,
                        port=int(corps["port"]) if corps.get("port") else None,
                        securite=(corps.get("securite") or "").strip() or None,
                        utilisateur=corps.get("utilisateur"),
                        mot_de_passe=corps.get("mot_de_passe"),
                        expediteur=(corps.get("expediteur") or "").strip() or None)
                    audit(conn, None, "smtp_reglage", user["username"],
                          f"{corps.get('hote')}:{corps.get('port')}")
                    # Configurer le relais, c'est débloquer la file : les
                    # accusés qui attendaient « relais non configuré » n'ont
                    # plus de raison d'attendre. Sans ça, l'administrateur
                    # réglerait le relais et rien ne partirait avant 24 h.
                    if corps.get("hote"):
                        debloques = conn.execute(
                            "UPDATE courriels SET accuse_prochain=? "
                            "WHERE accuse_etat='echec'", (now_iso(),)).rowcount
                        if debloques:
                            audit(conn, None, "accuse_file_debloquee",
                                  user["username"],
                                  f"{debloques} accusé(s) remis en envoi par le "
                                  f"réglage du relais")
                    conn.commit()
                    etat = smtp_out.etat(smtp_out.config(conn))
                return self._json(200, {"relais": etat})
            # un Message-ID contient < > @ : on accepte tout le reste de la
            # route plutôt qu'une classe de caractères qui le tronquerait
            m = re.fullmatch(r"/api/accuses/(.+)/renvoyer", path)
            if m:
                user = self._require("administrer")
                if user is None:
                    return
                mid = unquote(m.group(1))
                with connect(self.db_path) as conn:
                    ligne = conn.execute(
                        "SELECT * FROM courriels WHERE message_id=?", (mid,)).fetchone()
                    if ligne is None:
                        return self._err(404, "courriel inconnu")
                    # renvoyer, c'est repartir à zéro : les tentatives
                    # précédentes ne doivent pas bloquer un geste explicite
                    conn.execute("UPDATE courriels SET accuse_essais=0, "
                                 "accuse_prochain=NULL WHERE message_id=?", (mid,))
                    conn.commit()
                    message = {"expediteur": ligne["expediteur"],
                               "sujet": ligne["sujet"], "message_id": mid,
                               "entetes": {}}
                    try:
                        refs = [d.get("reference") for d in
                                json.loads(ligne["documents"] or "[]")
                                if d.get("reference")]
                    except (ValueError, TypeError):
                        refs = []
                    resultat = envoyer_accuse(conn, message, mid, refs)
                    audit(conn, None, "accuse_renvoye_manuel", user["username"],
                          f"{ligne['expediteur']} — {resultat['etat']}")
                    conn.commit()
                return self._json(200, resultat)
            # interrupteur d'administration : l'envoi des accusés est actif
            # par défaut, il peut être coupé sans arrêter le service
            if path == "/api/accuses/reglage":
                user = self._require("administrer")
                if user is None:
                    return
                corps = self._json_body()
                actif = bool(corps.get("actif", True))
                with connect(self.db_path) as conn:
                    regler_accuse(conn, actif)
                    audit(conn, None, "accuse_reglage", user["username"],
                          "envoi des accusés " + ("activé" if actif else "désactivé"))
                    conn.commit()
                return self._json(200, {"actif": actif})
            # passe le travailleur à la demande : réservé à l'administration
            if path == "/api/ocr/passer":
                if self._require("administrer") is None:
                    return
                with connect(self.db_path) as conn:
                    bilan = ocr.passer(conn, limite=int((qs.get("limite") or ["10"])[0]))
                return self._json(200, bilan)
            # Soumission du code d'un lien protégé. C'est un formulaire HTML,
            # pas du JSON : d'où le corps analysé en paires clé=valeur.
            m = re.fullmatch(r"/lien/([A-Za-z0-9_-]{12,64})", path)
            if m:
                return self._post_code_lien(m.group(1))
            if path == "/api/auth/login":
                return self._handle_login(self._json_body())
            if path == "/api/auth/logout":
                return self._handle_logout()
            if path == "/api/auth/moi":
                user = self._require("rechercher")
                if user is None:
                    return
                return self._json(200, {"utilisateur": user})
            if path == "/api/users":
                user = self._require("administrer")
                if user is None:
                    return
                p = self._json_body()
                with connect(self.db_path) as conn:
                    u = auth.create_user(conn, p.get("username", ""),
                                         p.get("password", ""),
                                         p.get("full_name", ""),
                                         p.get("role", "lecteur"),
                                         p.get("classification", "public"),
                                         p.get("fonction", ""))
                    audit(conn, None, "creation_utilisateur", user["username"],
                          f"{u['username']} ({u['role']}/{u['classification']})")
                    conn.commit()
                return self._json(201, u)
            if path == "/api/echeances/delais":
                # Régler un délai change ce qui est « en retard » : c'est un
                # acte d'administration, pas une préférence d'affichage.
                user = self._require("administrer")
                if user is None:
                    return
                p = self._json_body()
                delais = p.get("delais")
                if not isinstance(delais, dict) or not delais:
                    return self._err(400, "envoyez {delais: {type: jours}}")
                with connect(self.db_path) as conn:
                    r = echeances.enregistrer_delais(conn, delais, user["username"],
                                                     audit=audit)
                    return self._json(200, r)
            if path == "/api/types":
                user = self._require("administrer")
                if user is None:
                    return
                p = self._json_body()
                code = (p.get("code") or "").strip().lower()
                libelle = (p.get("libelle") or "").strip()
                if not code or not libelle:
                    raise ValueError("code et libelle obligatoires")
                if not re.fullmatch(r"[a-z0-9_]{2,24}", code):
                    raise ValueError("code : 2 à 24 caractères, lettres, chiffres ou _")
                with connect(self.db_path) as conn:
                    if conn.execute("SELECT 1 FROM types_document WHERE code=?",
                                    (code,)).fetchone():
                        raise ValueError(f"le type « {code} » existe déjà")
                    ordre = conn.execute(
                        "SELECT COALESCE(MAX(ordre),0)+1 o FROM types_document"
                    ).fetchone()["o"]
                    conn.execute(
                        "INSERT INTO types_document(code, libelle, prefixe, numero, "
                        "annee, actif, ordre) VALUES (?,?,?,1,0,1,?)",
                        (code, libelle, (p.get("prefixe") or code.upper()[:4]).strip(), ordre))
                    audit(conn, None, "type_cree", user["username"],
                          f"{code} — {libelle}")
                    conn.commit()
                    cree = dict(conn.execute("SELECT * FROM types_document WHERE code=?",
                                             (code,)).fetchone())
                return self._json(201, cree)
            m = re.fullmatch(r"/api/types/([a-z0-9_]{2,24})", path)
            if m:
                user = self._require("administrer")
                if user is None:
                    return
                p = self._json_body()
                with connect(self.db_path) as conn:
                    existe = conn.execute("SELECT 1 FROM types_document WHERE code=?",
                                          (m.group(1),)).fetchone()
                    if not existe:
                        return self._err(404, "type introuvable")
                    champs, valeurs = [], []
                    for colonne in ("libelle", "prefixe"):
                        if colonne in p:
                            champs.append(f"{colonne}=?")
                            valeurs.append((p[colonne] or "").strip())
                    if "ordre" in p:
                        champs.append("ordre=?")
                        valeurs.append(int(p["ordre"]))
                    if "actif" in p:
                        # désactiver ne supprime rien : les documents existants
                        # gardent leur type, il n'est simplement plus proposé.
                        champs.append("actif=?")
                        valeurs.append(1 if p["actif"] else 0)
                    if not champs:
                        raise ValueError("rien à modifier")
                    conn.execute(f"UPDATE types_document SET {', '.join(champs)} "
                                 f"WHERE code=?", (*valeurs, m.group(1)))
                    audit(conn, None, "type_modifie", user["username"],
                          f"{m.group(1)} : " + ", ".join(champs).replace("=?", ""))
                    conn.commit()
                    type_maj = dict(conn.execute(
                        "SELECT * FROM types_document WHERE code=?",
                        (m.group(1),)).fetchone())
                return self._json(200, type_maj)
            m = re.fullmatch(r"/api/relances/(\d+)/envoyer", path)
            if m:
                # Envoyer une relance engage la parole du service : c'est un
                # acte de bureau d'ordre, pas une lecture. Le nom de l'agent
                # part avec la trace, et c'est lui qui répond de la lettre.
                user = self._require("deposer")
                if user is None:
                    return
                p = self._json_body()
                niveau = (p.get("niveau") or "premiere").strip()
                with connect(self.db_path) as conn:
                    # relancer un dossier qu'on n'a pas le droit de lire
                    # reviendrait à écrire à son sujet : même cloisonnement.
                    d0 = next((x for x in relances.pieces_dues(conn)
                               if x["id"] == int(m.group(1))), None)
                    rec = conn.execute("SELECT classification FROM records "
                                       "WHERE id=?", (d0.get("record_id"),)).fetchone() \
                        if d0 and d0.get("record_id") else None
                    if rec and not auth.can(user, "lire",
                                            {"classification": rec["classification"]}):
                        return self._err(403, "dossier hors de votre habilitation")
                    try:
                        return self._json(200, envoyer_relance(
                            conn, int(m.group(1)), niveau, user["username"]))
                    except KeyError as exc:
                        return self._err(404, str(exc).strip("'\""))
                    except ValueError as exc:
                        return self._err(400, str(exc))
            m = re.fullmatch(r"/api/annonces/(\d+)/trancher", path)
            if m:
                # Trancher est un acte de bureau d'ordre : constater qu'une
                # pièce manque engage la réponse qu'on fera à l'expéditeur.
                user = self._require("deposer")
                if user is None:
                    return
                p = self._json_body()
                decision = (p.get("decision") or "").strip()
                with connect(self.db_path) as conn:
                    row = conn.execute("SELECT * FROM pieces_annoncees WHERE id=?",
                                       (int(m.group(1)),)).fetchone()
                    if not row:
                        return self._err(404, "annonce introuvable")
                    return self._json(200, traiter_annonce(
                        conn, int(m.group(1)), decision, user["username"],
                        (p.get("note") or "").strip()))
            if path == "/api/courriels":
                user = self._require("deposer")
                if user is None:
                    return
                brut = self._body()
                if not brut:
                    raise ValueError("message vide")
                message = mailbox.decoder_message(brut)
                with connect(self.db_path) as conn:
                    bilan = deposer_courriel(conn, message)
                    if not bilan["deja_vu"]:
                        audit(conn, None, "courriel_importe", user["username"],
                              f"{message.get('expediteur')} — "
                              f"{len(bilan['documents'])} document(s)")
                    conn.commit()
                return self._json(201, {
                    "expediteur": message.get("expediteur"),
                    "sujet": mailbox.objet_document(message),
                    "documents": bilan["documents"],
                    "ignore": bilan["ignore"],
                    "motif": bilan["motif"],
                    "deja_vu": bilan["deja_vu"],
                    # l'accusé est un résultat à part entière : l'agent doit
                    # voir tout de suite s'il est parti, et pourquoi sinon
                    "accuse": bilan.get("accuse"),
                    # et ce qui était annoncé sans être joint : c'est au
                    # moment de l'import que l'agent peut encore réclamer la
                    # pièce à l'expéditeur. Le lui cacher pour le montrer
                    # dans un autre écran, c'est le lui montrer trop tard.
                    "manque": bilan.get("manque"),
                })
            if path == "/api/records":
                user = self._require("deposer")
                if user is None:
                    return
                payload = self._json_body()
                # l'acteur vient de la session, jamais du corps de la requête
                payload["_actor"] = user["username"]
                payload.setdefault("owner", user["username"])
                if auth.CLASS_RANK.get(payload.get("classification", "interne"), 1) > \
                        auth.CLASS_RANK.get(auth.max_classification(user), 0):
                    return self._json(403, {"erreur":
                        "vous ne pouvez pas créer un document au-delà de votre habilitation"})
                with connect(self.db_path) as conn:
                    return self._json(201, create_record(conn, payload))
            m = re.fullmatch(r"/api/records/(\d+)/propositions", path)
            if m:
                # Accepter une proposition est un acte de l'agent, pas de la
                # machine : un compte habilité le fait, et son nom est porté
                # au journal. Le greffier n'écrit jamais tout seul.
                user = self._require("deposer")
                if user is None:
                    return
                rid = int(m.group(1))
                payload = self._json_body()
                acceptes = payload.get("acceptes")
                if not isinstance(acceptes, list) or not acceptes:
                    return self._err(400, "aucun champ accepté : "
                                          "envoyez {acceptes:[...]}")
                with connect(self.db_path) as conn:
                    rec = get_record(conn, rid)      # 404 si absent
                    if self._require("lire", rec) is None:
                        return
                    conn.execute("BEGIN IMMEDIATE")
                    texte = texte_de_piece(conn, rid)
                    types = [r["code"] for r in conn.execute(
                        "SELECT code FROM types_document WHERE actif=1")]
                    # on ne fait pas confiance à ce que le client renvoie : les
                    # propositions sont recalculées ici, à partir du texte de la
                    # pièce, et seuls les champs présents dans CE calcul sont
                    # applicables. Un client ne peut pas inventer une valeur.
                    calcul = agent.examiner(texte, nom_expediteur_de(conn, rid), types)
                    connues = {p["champ"]: p for p in calcul["propositions"]}
                    if "distant" in payload and payload.get("source") == "distant":
                        for p in llm.proposer(
                                texte, rec["classification"], types).get("propositions", []):
                            connues.setdefault(p["champ"], p)
                    changes, ignores = [], []
                    for champ in acceptes:
                        prop = connues.get(champ)
                        if champ not in agent.CHAMPS_APPLICABLES:
                            ignores.append({"champ": champ, "motif": "champ non modifiable"})
                            continue
                        if prop is None:
                            ignores.append({"champ": champ, "motif":
                                            "aucune proposition vérifiable pour ce champ"})
                            continue
                        valeur = prop["valeur"]
                        if champ == "doc_type" and valeur not in types:
                            ignores.append({"champ": champ, "motif":
                                            f"type « {valeur} » absent de la taxonomie"})
                            continue
                        ancienne = rec.get(champ)
                        if ancienne == valeur:
                            ignores.append({"champ": champ, "motif": "déjà en place"})
                            continue
                        conn.execute(f"UPDATE records SET {champ}=?, updated_at=?, "
                                     f"version=version+1 WHERE id=?",
                                     (valeur, now_iso(), rid))
                        changes.append({"champ": champ, "avant": ancienne,
                                        "apres": valeur, "source": prop["source"],
                                        "regle": prop["regle"]})
                    if changes:
                        # la trace du geste, avec la preuve : qui a accepté,
                        # ce que la machine proposait, et sur quelle ligne
                        audit(conn, rid, "assist", user["username"],
                              "; ".join(f"{c['champ']}: {c['avant'] or '—'} → "
                                        f"{c['apres']} ({c['regle']})"
                                        for c in changes))
                        conn.execute("UPDATE records SET updated_at=? WHERE id=?",
                                     (now_iso(), rid))
                    conn.commit()
                    return self._json(200, {"appliques": changes, "ignores": ignores,
                                            "document": get_record(conn, rid)})
            m = re.fullmatch(r"/api/records/(\d+)/file", path)
            if m:
                user = self._require("deposer")
                if user is None:
                    return
                raw = self._body()
                filename = unquote((self.headers.get("X-Filename") or "document").strip())
                actor = user["username"]      # plus de X-Actor déclaratif
                with connect(self.db_path) as conn:
                    return self._json(201, attach_file(conn, int(m.group(1)), raw, filename, actor))
            m = re.fullmatch(r"/api/records/(\d+)/visas", path)
            if m:
                user = self._require("viser")
                if user is None:
                    return
                ctype = self.headers.get("Content-Type") or ""
                signature = None
                if ctype.startswith("multipart/form-data"):
                    parts = parse_multipart(self._body(), ctype)
                    payload = {k: v["data"].decode("utf-8", "replace")
                               for k, v in parts.items() if v["filename"] is None}
                    if "signature" in parts and parts["signature"]["filename"]:
                        signature = parts["signature"]["data"]
                        if not signature.startswith(b"\x89PNG"):
                            raise ValueError("le paraphe doit être un fichier PNG")
                else:
                    payload = self._json_body()
                payload.pop("signature_png_base64", None)
                # Un signataire ne peut pas viser à la place d'un autre : le
                # nom porté au PDF est celui du compte connecté.
                payload["signer_name"] = user.get("full_name") or user["username"]
                payload["_login"] = user["username"]
                if user.get("fonction") and not payload.get("signer_title"):
                    payload["signer_title"] = user["fonction"]
                payload["type_visa"] = payload.get("type_visa", "electronique")
                if payload.get("role") == "signataire" and \
                        auth.ROLE_RANK.get(user.get("role"), 0) < auth.ROLE_RANK["viseur"]:
                    return self._json(403, {"erreur": "seul un viseur peut signer"})
                with connect(self.db_path) as conn:
                    return self._json(201, add_visa(conn, int(m.group(1)), payload,
                                                    signature))
            m = re.fullmatch(r"/api/records/(\d+)/liens", path)
            if m:
                user = self._require("viser")
                if user is None:
                    return
                p = self._json_body()
                with connect(self.db_path) as conn:
                    rec = get_record(conn, int(m.group(1)))
                    # Un document public reçoit un lien ouvert : rien à saisir,
                    # c'est ce qui convient à une circulaire ou à un arrêté.
                    # Tout le reste (facture, courrier nominatif, marché) reçoit
                    # un lien **protégé par un code** : l'adresse circule — elle
                    # finit dans les sauvegardes, les journaux du proxy et les
                    # exports du logiciel comptable — mais elle ne suffit pas à
                    # lire la pièce.
                    public = liens.peut_etre_public(rec)
                    if public:
                        cree = liens.creer(conn, rec["id"], user["username"],
                                           p.get("libelle", ""), p.get("duree"))
                    else:
                        cree = liens.creer_protege(conn, rec["id"], user["username"],
                                                   p.get("libelle", ""), p.get("duree"))
                    audit(conn, rec["id"], "lien_cree", user["username"],
                          f"{'ouvert' if public else 'protégé par code'} · "
                          f"{cree['url'][:64]}")
                    conn.commit()
                reponse = {
                    "id": cree["id"], "url": cree["url"], "jeton": cree["jeton"],
                    "expire_le": cree["expire_le"], "public": public,
                    "protection": "ouvert" if public else "code",
                    "a_coller": liens.texte_a_coller(rec["reference"], cree["url"]),
                }
                if not public:
                    reponse["code"] = cree["code"]
                    reponse["a_coller"] += " · code " + cree["code"]
                return self._json(201, reponse)
            m = re.fullmatch(r"/api/liens/(\d+)/revoquer", path)
            if m:
                user = self._require("viser")
                if user is None:
                    return
                p = self._json_body()
                with connect(self.db_path) as conn:
                    ligne = conn.execute("SELECT record_id FROM liens WHERE id=?",
                                         (int(m.group(1)),)).fetchone()
                    if not ligne:
                        return self._err(404, "lien introuvable")
                    fait = liens.revoquer(conn, int(m.group(1)), user["username"],
                                          p.get("motif", ""))
                    if fait:
                        audit(conn, ligne["record_id"], "lien_revoque", user["username"],
                              f"lien {m.group(1)} — {p.get('motif', '')[:80]}")
                        conn.commit()
                return self._json(200, {"revoque": fait})
            m = re.fullmatch(r"/api/records/(\d+)/transitions", path)
            if m:
                # L'autorisation passe AVANT l'analyse du corps : un anonyme
                # n'apprend rien de la forme attendue (400 vs 401 fuit).
                user = self._require("transitioner")
                if user is None:
                    return
                payload = self._json_body()
                target = payload.get("vers") or payload.get("to")
                if not target:
                    raise ValueError("champ 'vers' obligatoire")
                with connect(self.db_path) as conn:
                    return self._json(200, transition(conn, int(m.group(1)), target,
                                                      user["username"],
                                                      payload.get("commentaire", "")))
            return self._err(404, "route inconnue")
        except KeyError as exc:
            return self._err(404, str(exc))
        except ValueError as exc:
            return self._err(400, str(exc))
        except Exception as exc:  # pragma: no cover
            return self._err(500, f"erreur interne : {exc}")

    # ── identité et autorisation ─────────────────────────────
    def _entete(self, nom: str, defaut: str = "") -> str:
        """En-tête HTTP, insensible à la casse (RFC 7230 §3.2)."""
        for cle, val in self.headers.items():
            if cle.lower() == nom.lower():
                return val
        return defaut

    def _est_tls(self) -> bool:
        """La requête est-elle arrivée au navigateur en HTTPS ?

        Deux cas : le serveur sert lui-même en TLS, ou un proxy termine le TLS
        et l'annonce (`X-Forwarded-Proto`). C'est ce que voit le navigateur qui
        compte : c'est lui qui décidera d'accepter un cookie `Secure`.

        Se fier à l'en-tête a un coût minuscule : un client HTTP en clair qui
        mentirait recevrait un cookie `Secure`, que son navigateur refuserait
        ensuite de renvoyer — il se casserait sa propre session, rien de plus.
        """
        proto = (self._entete("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if proto == "https":
            return True
        # Repli : le navigateur sait, lui, s'il parle en HTTPS — et il est le
        # seul à savoir comment *il* voit la connexion. L'interface l'annonce
        # donc elle-même (`X-KELI-TLS`). Mentir n'avance à rien : on ne
        # récolterait qu'un cookie `Secure` que son propre navigateur
        # refuserait de renvoyer.
        return (self._entete("X-KELI-TLS") or "").strip() == "1"

    def _origine_autorisee(self) -> bool:
        """Refuse un changement d'état venu d'un autre site.

        Nécessaire dès lors que le cookie peut être `SameSite=None` (cadre
        intégré) : naviguer depuis un site tiers suffirait sinon à faire agir
        l'agent. On exige que `Origin` (ou, à défaut, `Referer`) désigne le
        même hôte que `Host`. Une requête sans l'un ni l'autre vient d'un
        client qui n'est pas un navigateur — le jeton y suffit comme preuve.

        Les clients non-navigateur (curl, tests) n'envoient ni l'un ni
        l'autre ; les refuser casserait l'API. On ne filtre donc que ce qui
        s'annonce : si un en-tête d'origine est présent et contredit `Host`,
        c'est un refus.
        """
        # Le nom par lequel le navigateur a joint le service : celui qu'il
        # écrira dans `Origin`. Derrière un proxy qui réécrit `Host`, c'est
        # `X-Forwarded-Host` qui porte la vérité — s'en tenir au seul `Host`
        # ferait refuser TOUS les POST d'un déploiement pourtant légitime.
        hotes = {(self._entete("Host") or "").strip().lower()}
        for nom in ("X-Forwarded-Host",):
            for h in (self._entete(nom) or "").split(","):
                h = h.strip().lower()
                if h:
                    hotes.add(h)
        hotes.discard("")
        if not hotes:
            return True
        for nom in ("Origin", "Referer"):
            valeur = (self._entete(nom) or "").strip()
            if not valeur:
                continue
            brut = urlparse(valeur)
            if not brut.netloc:
                return False
            return brut.netloc.lower() in hotes
        return True

    def _token(self) -> str | None:
        """Jeton de session : cookie, ou en-tête Bearer pour l'API."""
        cookie = self.headers.get("Cookie") or ""
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "keli_session" and v:
                return unquote(v)
        header = self.headers.get("Authorization") or ""
        if header.startswith("Bearer "):
            return header[7:].strip()
        return None

    def _current_user(self):
        with connect(self.db_path) as conn:
            return auth.resolve_session(conn, self._token())

    def _require(self, action: str, resource: dict | None = None):
        """Contrôle d'accès centralisé.

        Renvoie l'utilisateur, ou None après avoir déjà écrit la réponse
        (401 sans identité, 403 identité insuffisante). Un seul endroit à
        auditer : c'est délibéré.
        """
        user = self._current_user()
        if user is None:
            self._json(401, {"erreur": "authentification requise"})
            return None
        if not auth.can(user, action, resource):
            self._json(403, {"erreur": f"droits insuffisants pour « {action} »"})
            return None
        return user

    @staticmethod
    def _ligne_echeance(x: dict) -> dict:
        """Ce qu'un écran d'échéances a besoin de savoir, et rien de plus.

        Pas de `body` : la liste sert à décider quoi ouvrir, pas à lire la
        pièce. Transporter le texte entier multiplierait le poids de la page
        par la taille du dossier.
        """
        c = x.get("controle") or {}
        return {"id": x.get("id"), "reference": x.get("reference"),
                "title": x.get("title"), "doc_type": x.get("doc_type"),
                "status": x.get("status"),
                "classification": x.get("classification"),
                "correspondent": x.get("correspondent"),
                "owner": x.get("owner"),
                "attente": x.get("attente", ""),
                "jours": c.get("jours"), "delai": c.get("delai"),
                "reste": c.get("reste"), "etat": c.get("etat"),
                "entree_etat_le": x.get("entree_etat_le")}

    def _actor(self) -> str:
        """Nom porté au journal : TOUJOURS l'utilisateur authentifié."""
        user = self._current_user()
        return user["username"] if user else "anonyme"

    def _handle_login(self, payload: dict):
        username = payload.get("username", "")
        password = payload.get("password", "")
        try:
            with connect(self.db_path) as conn:
                auth.purge_expired_sessions(conn)
                token, user = auth.login(conn, username, password)
                audit(conn, None, "connexion", user["username"],
                      f"IP {self.client_address[0]}")
                conn.commit()
        except PermissionError as exc:
            with connect(self.db_path) as conn:
                audit(conn, None, "connexion_echouee", (username or "?")[:40],
                      f"IP {self.client_address[0]}")
                conn.commit()
            return self._json(401, {"erreur": str(exc)})
        cookie = cookie_session(token, auth.SESSION_TTL, tls=self._est_tls())
        # Le jeton ne circule que par le cookie HttpOnly : le corps de la
        # réponse n'en porte aucune trace, donc un script injecté ne peut pas
        # le lire. Les clients non-navigateur relisent le Set-Cookie.
        return self._json(200, {"utilisateur": user}, extra={"Set-Cookie": cookie})

    def _handle_logout(self):
        with connect(self.db_path) as conn:
            user = auth.resolve_session(conn, self._token())
            if user:
                audit(conn, None, "deconnexion", user["username"], "")
            auth.logout(conn, self._token())
            conn.commit()
        return self._json(200, {"ok": True},
                          extra={"Set-Cookie": cookie_session("", 0, tls=self._est_tls())})

    # ── WebDAV ───────────────────────────────────────────────
    def _dav_href(self, parts: list[str], is_dir: bool) -> str:
        base = "/dav/" + "/".join(parts)
        if is_dir and not base.endswith("/"):
            base += "/"
        return unquote(base)

    def _dav_resolve(self, parts: list[str], conn) -> tuple[str, str]:
        """Sépare (dossier, nom). Le dernier segment est l'élément visé."""
        if not parts:
            return "", ""
        return "/".join(parts[:-1]), parts[-1]

    @property
    def _dav_actor(self) -> str:
        """Compte à l'origine de l'écriture WebDAV (jamais un générique)."""
        return getattr(self, "_dav_user", None) or "webdav"

    def _dav_droit(self, action: str) -> bool:
        """Droit du compte WebDAV, selon le même barème que le reste."""
        return auth.can({"role": getattr(self, "_dav_role", "lecteur")}, action)

    def _dav_auth_ok(self) -> bool:
        """Authentification HTTP Basic, facultative.

        En l'absence de mot de passe configuré, l'accès est ouvert : c'est un
        choix de déploiement explicite, pas un oubli. En production, renseigner
        KELI_DAV_USER / KELI_DAV_PASSWORD.
        """
        header = self.headers.get("Authorization") or ""
        # Le lecteur réseau (WebDAV) emploie l'authentification Basic, que les
        # systèmes d'exploitation savent mémoriser ; le navigateur emploie
        # le jeton de session. Les deux aboutissent au même compte.
        if header.startswith("Bearer "):
            with connect(self.db_path) as conn:
                u = auth.resolve_session(conn, header[7:].strip())
                if not u:
                    return False
                self._dav_user = u["username"]
                self._dav_role = u["role"]
                return True
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8")
        except Exception:
            return False
        got_user, _, got_pass = decoded.partition(":")
        with connect(self.db_path) as conn:
            row = conn.execute("SELECT password_hash, actif, role FROM users "
                               "WHERE username=?", (got_user.lower(),)).fetchone()
            if not row or not row["actif"]:
                return False
            if not auth.verify_password(got_pass, row["password_hash"]):
                return False
            self._dav_user = got_user.lower()
            self._dav_role = row["role"]
            return True

    def _dav_denied(self):
        self._send(401, b"Authentification requise", ctype="text/plain; charset=utf-8",
                   extra={"WWW-Authenticate": 'Basic realm="KELI"'})

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("DAV", "1, 2")
        self.send_header("MS-Author-Via", "DAV")   # indice pour Windows
        self.send_header("Allow", "OPTIONS, GET, HEAD, PUT, DELETE, PROPFIND, MKCOL, MOVE")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_PROPFIND(self):
        if not self._dav_auth_ok():
            return self._dav_denied()
        try:
            parts = webdav.safe_url_path(urlparse(self.path).path[len("/dav"):] if
                                         urlparse(self.path).path.startswith("/dav") else "")
        except ValueError:
            return self._err(400, "chemin invalide")
        depth, _props = webdav.parse_propfind(self._body())
        with connect(self.db_path) as conn:
            folder, name = self._dav_resolve(parts, conn)
            if name:
                rid = find_record_in_folder(conn, folder, name)
                if rid is None and not folder_exists(conn, "/".join(parts)):
                    return self._err(404, "introuvable")
                if rid is not None:
                    rec = get_record(conn, rid)
                    entry = {"href": self._dav_href(parts, False), "is_dir": False,
                             "display_name": rec.get("filename") or name,
                             "size": rec.get("size_bytes", 0),
                             "mtime": time.time(),
                             "content_type": webdav.mime_type(name),
                             "etag": (rec.get("sha256") or "")[:32]}
                    return self._send(207, webdav.multistatus_xml([entry]),
                                      ctype="application/xml; charset=utf-8")
            if not folder_exists(conn, folder) and folder:
                return self._err(404, "dossier introuvable")
            entries = []
            # l'entrée du dossier lui-même : sur un sous-dossier, le href est
            # déjà correct ; sur la racine, il faut au moins « /dav/ ».
            entries.append({"href": self._dav_href(parts, True), "is_dir": True,
                            "display_name": (folder.rsplit("/", 1)[-1] if folder else "KELI"),
                            "mtime": time.time()})
            if depth != "0":
                for child in dav_entries(conn, folder):
                    child_parts = parts + [child["name"]]
                    e = {"href": self._dav_href(child_parts, child["is_dir"]),
                         "is_dir": child["is_dir"], "display_name": child["name"],
                         "mtime": time.time()}
                    if not child["is_dir"]:
                        e["size"] = child.get("size", 0)
                        e["content_type"] = webdav.mime_type(child["name"])
                        e["etag"] = (child.get("sha256") or "")[:32]
                    entries.append(e)
            return self._send(207, webdav.multistatus_xml(entries),
                              ctype="application/xml; charset=utf-8")

    def do_MKCOL(self):
        if not self._dav_auth_ok():
            return self._dav_denied()
        try:
            parts = webdav.safe_url_path(urlparse(self.path).path[len("/dav"):])
        except ValueError:
            return self._err(400, "chemin invalide")
        if not parts:
            return self._err(405, "racine non modifiable")
        path = "/".join(parts)
        with connect(self.db_path) as conn:
            if folder_exists(conn, path):
                return self._err(405, "dossier déjà existant")
            try:
                create_folder(conn, path)
            except ValueError as exc:
                return self._err(409, str(exc))
        self._send(201, b"", ctype="text/plain")

    def do_PUT(self):
        if not self._dav_auth_ok():
            return self._dav_denied()
        try:
            parts = webdav.safe_url_path(urlparse(self.path).path[len("/dav"):])
        except ValueError:
            return self._err(400, "chemin invalide")
        if not parts:
            return self._err(405, "impossible d'écrire la racine")
        folder, name = "/".join(parts[:-1]), parts[-1]
        data = self._body()
        with connect(self.db_path) as conn:
            if folder and not folder_exists(conn, folder):
                return self._err(409, f"le dossier « {folder} » n'existe pas")
            existing = find_record_in_folder(conn, folder, name)
            try:
                if existing is not None:
                    rec = attach_file(conn, existing, data, name, self._dav_actor)
                    status = 204
                else:
                    if webdav.should_ignore(name):
                        return self._err(403, "fichier ignoré (verrou ou temporaire)")
                    rec = ingest_file(conn, name, data, folder, self._dav_actor)
                    status = 201
            except ValueError as exc:
                return self._err(400, str(exc))
            audit(conn, rec["id"], "depot_webdav", self._dav_actor, f"{name} -> /{folder}")
            conn.commit()
        self._send(status, b"", ctype="text/plain",
                   extra={"ETag": '"%s"' % (rec.get("sha256") or "")[:32]})

    def do_DELETE(self):
        if not self._dav_auth_ok():
            return self._dav_denied()
        if not self._dav_droit("transitioner"):
            return self._err(403, "supprimer exige au moins le rôle rédacteur")
        try:
            parts = webdav.safe_url_path(urlparse(self.path).path[len("/dav"):])
        except ValueError:
            return self._err(400, "chemin invalide")
        if not parts:
            return self._err(405, "racine non supprimable")
        path = "/".join(parts)
        with connect(self.db_path) as conn:
            if folder_exists(conn, path):
                try:
                    delete_folder(conn, path)
                except ValueError as exc:
                    return self._err(409, str(exc))
                return self._send(204, b"", ctype="text/plain")
            folder, name = self._dav_resolve(parts, conn)
            rid = find_record_in_folder(conn, folder, name)
            if rid is None:
                return self._err(404, "introuvable")
            conn.execute("UPDATE records SET deleted=1, updated_at=? WHERE id=?",
                         (now_iso(), rid))
            audit(conn, rid, "suppression_webdav", self._dav_actor, name)
            conn.commit()
        self._send(204, b"", ctype="text/plain")

    def do_MOVE(self):
        if not self._dav_auth_ok():
            return self._dav_denied()
        if not self._dav_droit("transitioner"):
            return self._err(403, "déplacer exige au moins le rôle rédacteur")
        dest_header = self.headers.get("Destination") or ""
        if not dest_header:
            return self._err(400, "en-tête Destination manquant")
        try:
            dest_parts = webdav.safe_url_path(urlparse(dest_header).path[len("/dav"):])
            parts = webdav.safe_url_path(urlparse(self.path).path[len("/dav"):])
        except ValueError:
            return self._err(400, "chemin invalide")
        if not parts or not dest_parts:
            return self._err(405, "déplacement de la racine refusé")
        src_folder, src_name = self._dav_resolve(parts, None)
        dst_folder, dst_name = self._dav_resolve(dest_parts, None)
        with connect(self.db_path) as conn:
            rid = find_record_in_folder(conn, src_folder, src_name)
            if rid is None:
                return self._err(404, "introuvable")
            if dst_folder and not folder_exists(conn, dst_folder):
                return self._err(409, "dossier de destination inexistant")
            conn.execute("UPDATE records SET folder_path=?, filename=?, updated_at=?, "
                         "version=version+1 WHERE id=?",
                         (dst_folder, dst_name, now_iso(), rid))
            audit(conn, rid, "deplacement_webdav", self._dav_actor,
                  f"/{src_folder}/{src_name} -> /{dst_folder}/{dst_name}")
            conn.commit()
        self._send(201, b"", ctype="text/plain")

    # ── lien protégé par un code ─────────────────────────────
    def _code_en_cookie(self, jeton: str) -> str:
        """Le code remis une fois, retenu dans un cookie propre à ce lien.

        Sans lui, ouvrir trois pièces d'une même écriture demanderait trois
        fois le même code — et un comptable qui doit ressaisir un code trois
        fois préfère copier le fichier sur son bureau. Le cookie porte
        l'empreinte du jeton dans son nom : deux liens ne se mélangent pas.
        """
        brut = self.headers.get("Cookie") or ""
        nom = "keli_code_" + hashlib.sha256(jeton.encode()).hexdigest()[:12]
        for morceau in brut.split(";"):
            if "=" in morceau:
                k, v = morceau.strip().split("=", 1)
                if k == nom:
                    return unquote(v)
        return ""

    def _post_code_lien(self, jeton: str):
        """Vérifie le code, pose le cookie et renvoie vers la pièce.

        On ne répond jamais par un fragment de page ici : une redirection
        évite qu'un rafraîchissement ne renvoie le code, et l'adresse ne le
        contient pas — il ne finira donc pas dans l'historique du navigateur.
        """
        with connect(self.db_path) as conn:
            lien = liens.resoudre(conn, jeton)
            if not lien:
                return self._page_lien_erreur("Lien inconnu",
                                              "Cette adresse ne correspond à aucun lien.")
            ok, motif = liens.valide(lien)
            if not ok:
                return self._page_lien_erreur("Lien désactivé", motif.capitalize() + ".")
            rec = get_record(conn, lien["record_id"])
            if not liens.est_protege(lien):
                return self._send(303, b"", extra={"Location": f"/lien/{jeton}"})
            ip = (self.headers.get("X-Forwarded-For") or
                  (self.client_address[0] if self.client_address else ""))
            ip = ip.split(",")[0].strip()
            corps = self._body().decode("utf-8", "replace")
            code = ""
            for paire in corps.split("&"):
                if "=" in paire:
                    k, v = paire.split("=", 1)
                    if k == "code":
                        code = unquote(v.replace("+", " "))
            # On vérifie une fois, on compte une seule fois. `peut_acceder`
            # était appelé deux fois : d'où un essai décompté en trop.
            ok, motif = liens.peut_acceder(lien, code)
            if not ok:
                if code and "incorrect" in motif:
                    restants = liens.noter_essai(conn, lien["id"])
                    audit(conn, lien["record_id"], "lien_code_refuse",
                          "code:" + _court(ip),
                          f"lien {lien['id']} — {restants} essai(s) restant(s)")
                    conn.commit()
                    if restants == 0:
                        return self._page_code(jeton, rec, "trop de tentatives sur ce lien")
                    return self._page_code(jeton, rec, f"code incorrect ({restants} essai)")
                return self._page_code(jeton, rec, motif)
            nom = "keli_code_" + hashlib.sha256(jeton.encode()).hexdigest()[:12]
            valeur = quote(liens._normaliser_code(code), safe="")
            # 30 jours, pas 1 an : le navigateur d'un poste partagé ne doit pas
            # retenir éternellement l'accès à une pièce comptable.
            cookie = (f"{nom}={valeur}; Path=/lien/{jeton}; Max-Age=2592000; "
                      "HttpOnly; SameSite=Lax")
            audit(conn, lien["record_id"], "lien_code_accepte", "code:" + _court(ip),
                  f"lien {lien['id']}")
            conn.commit()
        return self._send(303, b"", extra={"Location": f"/lien/{jeton}",
                                            "Set-Cookie": cookie})

    def _page_code(self, jeton: str, rec: dict, erreur: str = "", restants: str = ""):
        """Demande le code d'un lien protégé. C'est cette page que voit le
        contrôleur, le comptable, l'auditeur — pas l'agent qui a créé le lien.
        """
        message = ""
        rouge = "incorrect" in erreur or "verrouillé" in erreur
        if not erreur or erreur == "code nécessaire":
            message = ("Cette pièce est protégée. Saisissez le code à trois groupes "
                       "qui accompagne l'adresse.")
        elif erreur.startswith("code incorrect"):
            import re as _re
            reste = _re.search(r"\((\d+) essai", erreur)
            message = "Code incorrect."
            if reste:
                n = int(reste.group(1))
                message += (f" Il reste {n} essai{'s' if n > 1 else ''}." if n > 0
                            else " Ce lien va se verrouiller.")
        else:
            message = erreur[0].upper() + erreur[1:]
            if not message.endswith("."):
                message += "."
        return self._send(200, f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pièce protégée — KELI</title>
<style>body{{background:#0e1512;color:#e8f0ec;font:15px/1.6 system-ui,sans-serif;
margin:0;padding:22px;max-width:520px}}.k{{background:#14201b;border:1px solid #22322a;
border-radius:12px;padding:20px;margin-bottom:13px}}h1{{font-size:18px;margin:0 0 6px}}
.tag{{color:#8fa89b;font-size:11.5px;letter-spacing:.06em}}p{{color:#c3d7cc;font-size:14px}}
input{{width:100%;box-sizing:border-box;background:#0e1512;border:1px solid #22322a;
color:#e8f0ec;border-radius:8px;padding:12px;font:16px ui-monospace,monospace;
letter-spacing:.12em;text-align:center;text-transform:uppercase;margin:12px 0}}
input:focus{{outline:2px solid #2fbf71;border-color:#2fbf71}}
button{{width:100%;background:#2fbf71;color:#04140f;border:0;border-radius:8px;
padding:12px;font-size:14px;font-weight:700;font-family:inherit;cursor:pointer}}
.ref{{font-family:ui-monospace,monospace;font-size:12px;color:#8fa89b}}</style></head><body>
<div class="k"><div class="tag">RÉPUBLIQUE GABONAISE — GESTION DOCUMENTAIRE</div>
<h1>{e(rec.get('title') or rec.get('reference'))}</h1>
<div class="ref">{e(rec.get('reference'))}</div></div>
<div class="k"><div class="tag">PIÈCE PROTÉGÉE</div>
<p style="color:{'#e2584d' if rouge else '#c3d7cc'}">{e(message)}</p>
<form method="POST" action="/lien/{e(jeton)}">
  <input name="code" inputmode="text" autocomplete="off" autofocus
         placeholder="XXXX-XXXX-XXXX" aria-label="Code d'accès">
  <button type="submit">Ouvrir la pièce</button>
</form>
<p style="font-size:12px;color:#8fa89b;margin-top:14px">Le code figure sur le
message qui accompagnait le lien. Une fois saisie, cette pièce reste ouverte
pour votre navigateur pendant 30 jours.</p></div>
</body></html>""".encode("utf-8"), ctype="text/html; charset=utf-8")

    def _page_lien(self, jeton: str):
        """Page publique d'un lien permanent — cible d'une écriture comptable.

        Elle ne dit que ce qu'un document publié doit dire : la référence, la
        nature, l'état de la chaîne de validation, et l'empreinte du fichier.
        Aucun nom de correspondant, aucune pièce confidentielle : un lien qui
        circule ne doit pas divulguer plus que le document lui-même.
        """
        with connect(self.db_path) as conn:
            lien = liens.resoudre(conn, jeton)
            if not lien:
                return self._page_lien_erreur(
                    "Lien inconnu",
                    "Cette adresse ne correspond à aucun lien actif. "
                    "Vérifiez qu'elle a été recopiée intégralement.")
            ok, motif = liens.valide(lien)
            if not ok:
                return self._page_lien_erreur("Lien désactivé", motif.capitalize() + ".")
            try:
                rec = get_record(conn, lien["record_id"])
            except KeyError:
                return self._page_lien_erreur(
                    "Document supprimé",
                    "Le document visé par ce lien a été supprimé du registre.")

            # Un lien ouvert ne s'ouvre que sur un document public ; un lien
            # protégé exige le code remis à l'émetteur. Un document interne
            # accessible par un lien ouvert est un lien fabriqué avant la règle
            # ou par un autre chemin : on refuse.
            ip = (self.headers.get("X-Forwarded-For") or
                  self.client_address[0] if self.client_address else "")
            ip = ip.split(",")[0].strip()
            if liens.est_protege(lien):
                # le cookie évite de redicter le code à chaque ligne de l'écriture
                deja = self._code_en_cookie(jeton)
                ok2, motif2 = liens.peut_acceder(lien, deja)
                if not ok2:
                    if deja and "incorrect" in motif2:
                        # code périmé en cookie : on le jette et on redemande
                        pass
                    return self._page_code(jeton, rec, motif2 if deja else "")
                liens.noter_consultation(conn, lien["id"], _court(ip), "code")
                audit(conn, rec["id"], "lien_consulte", "code:" + _court(ip),
                      f"consultation du lien protégé {lien['id']}")
            else:
                if not liens.peut_etre_public(rec):
                    return self._page_lien_erreur(
                        "Consultation réservée",
                        "Ce document n'est pas public : ouvrez-le depuis l'application "
                        "avec votre compte.")
                liens.noter_consultation(conn, lien["id"], _court(ip), "public")
                audit(conn, rec["id"], "lien_consulte", "public",
                      f"consultation du lien {lien['id']}")

            visas = list_visas(conn, rec["id"])
            blob = conn.execute("SELECT data FROM blobs WHERE record_id=?",
                                (rec["id"],)).fetchone()

        conforme = None
        if blob:
            conforme = hashlib.sha256(bytes(blob["data"])).hexdigest() == rec.get("sha256")
        etat = "—" if conforme is None else ("CONFORME" if conforme else "ALTÉRÉ")
        couleur = "#8fa89b" if conforme is None else ("#2fbf71" if conforme else "#e2584d")
        vises = "".join(
            f"<tr><td>{e(v['role'])}</td>"
            f"<td>{e(v.get('signer_name') or '—')}</td>"
            f"<td>{e(v['at'][:10])}</td></tr>"
            for v in visas) or "<tr><td colspan=3>Aucun visa.</td></tr>"
        return self._send(200, f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(rec.get('reference'))} — KELI</title>
<style>body{{background:#0e1512;color:#e8f0ec;font:15px/1.6 system-ui,sans-serif;
margin:0;padding:22px;max-width:700px}}.k{{background:#14201b;border:1px solid #22322a;
border-radius:12px;padding:18px;margin-bottom:13px}}h1{{font-size:19px;margin:0 0 3px}}
.tag{{color:#8fa89b;font-size:11.5px;letter-spacing:.06em}}.v{{font-size:21px;font-weight:700;
color:{couleur}}}table{{width:100%;border-collapse:collapse;font-size:13px}}
td{{padding:6px;border-bottom:1px solid #22322a}}
a.b{{display:inline-block;margin-top:6px;padding:9px 14px;border-radius:8px;
background:#2fbf71;color:#04140f;text-decoration:none;font-weight:600;font-size:13px}}
code{{font-family:ui-monospace,monospace;font-size:11px;word-break:break-all;color:#8fa89b}}
</style></head><body>
<div class="k"><div class="tag">RÉPUBLIQUE GABONAISE — GESTION DOCUMENTAIRE</div>
<h1>{e(rec.get('reference'))}</h1><div class="tag">{e(rec.get('title'))}</div></div>
<div class="k"><div class="tag">PIÈCE</div>
{e(rec.get('filename')) or 'sans fichier joint'} · version {rec.get('version',1)}
· {rec.get('size_bytes',0)} o</div>
<div class="k"><div class="tag">INTÉGRITÉ</div><div class="v">{etat}</div>
<code>{e(rec.get('sha256'))}</code></div>
<div class="k"><div class="tag">CHAÎNE DE VALIDATION</div>
<table>{vises}</table></div>
<div class="k"><div class="tag">TÉLÉCHARGEMENT</div>
<a class="b" href="/lien/{e(jeton)}/fichier">Télécharger la pièce</a></div>
</body></html>""".encode("utf-8"), ctype="text/html; charset=utf-8")

    def _fichier_lien(self, jeton: str):
        """Téléchargement via un lien permanent, mêmes règles que la page."""
        with connect(self.db_path) as conn:
            lien = liens.resoudre(conn, jeton)
            if not lien:
                return self._err(404, "lien inconnu")
            ok, motif = liens.valide(lien)
            if not ok:
                return self._err(410, motif)
            try:
                rec = get_record(conn, lien["record_id"])
            except KeyError:
                return self._err(410, "document supprimé")
            ip = (self.headers.get("X-Forwarded-For") or
                  (self.client_address[0] if self.client_address else ""))
            ip = ip.split(",")[0].strip()
            if liens.est_protege(lien):
                # le fichier applicable ne l'est pas plus que la page : même code
                ok2, motif2 = liens.peut_acceder(lien, self._code_en_cookie(jeton))
                if not ok2:
                    return self._err(403, "code d'accès nécessaire")
                acteur = "code"
            else:
                if not liens.peut_etre_public(rec):
                    return self._err(403, "document non public")
                acteur = "public"
            row = conn.execute("SELECT data FROM blobs WHERE record_id=?",
                               (rec["id"],)).fetchone()
            if not row:
                return self._err(404, "aucun fichier attaché")
            data = bytes(row["data"])
            liens.noter_consultation(conn, lien["id"], _court(ip), acteur)
            audit(conn, rec["id"], "lien_telecharge", acteur,
                  f"téléchargement via le lien {lien['id']}")
        nom = (rec.get("filename") or "document").replace('"', "")
        return self._send(200, data, ctype="application/octet-stream", extra={
            "Content-Disposition": f'attachment; filename="{nom}"',
            "X-Content-SHA256": rec.get("sha256") or ""})

    def _page_lien_erreur(self, titre: str, message: str):
        return self._send(404, f"""<!DOCTYPE html><html lang="fr"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{titre}</title><style>body{{background:#0e1512;color:#e8f0ec;
font:15px/1.6 system-ui,sans-serif;margin:0;padding:40px 22px;max-width:600px}}
h1{{font-size:19px;color:#e2584d}}p{{color:#8fa89b}}</style></head><body>
<h1>{titre}</h1><p>{message}</p></body></html>""".encode("utf-8"),
                          ctype="text/html; charset=utf-8")

    def _page_lien_interne(self, rec: dict):
        """Même page, mais pour un document non public : session exigée en amont."""
        return self._page_lien_erreur(
            rec.get("reference", "Document"),
            "Document consultable depuis l'application.")

    def _page_verification(self, cle_doc: str, cachet: str = ""):
        """Page publique cible du QR : prouve l'authenticité d'un document.

        `cle_doc` est la référence (ou, à défaut, l'identifiant numérique) ;
        `cachet` est le HMAC court de cette référence. Sans cachet valide, la
        page refuse : sinon /verifier/1, /verifier/2… énuméreraient le fonds.
        """
        from auth import cle_cachet, cachet_reference
        with connect(self.db_path) as conn:
            cle = cle_cachet(conn)
            trouve = find_by_reference(conn, cle_doc)
            if trouve is None:
                return self._page_lien_erreur("Référence inconnue",
                                              "Aucun document ne porte cette référence.")
            record = get_record(conn, int(trouve))
            ref = reference_courte(record)
            attendu = cachet_reference(ref, cle)
            if cachet != attendu:
                return self._page_lien_erreur(
                    "Vérification impossible",
                    "Le cachet de cette adresse ne correspond pas à la référence. "
                    "Scannez le QR du bordereau, ou recopiez l'adresse entière.")
            visas = list_visas(conn, record["id"])
            record_id = record["id"]
            blob = conn.execute("SELECT data FROM blobs WHERE record_id=?",
                                (record_id,)).fetchone()

        # l'empreinte du fichier est recalculée : c'est la vérification
        conforme = None
        if blob:
            actuel = hashlib.sha256(bytes(blob["data"])).hexdigest()
            conforme = (actuel == record.get("sha256"))
        etat = ("—" if conforme is None else
                ("CONFORME" if conforme else "ALTÉRÉ"))
        couleur = ("#8fa89b" if conforme is None else
                   ("#2fbf71" if conforme else "#e2584d"))

        lignes = "".join(
            f"<tr><td>{e(v['role'])}</td><td>{e(v['signer_name'])}</td>"
            f"<td>{e(v['at'][:16].replace('T', ' '))}</td>"
            f"<td>{e(v['type_visa'])}</td></tr>" for v in visas) or \
            "<tr><td colspan=4>Aucun visa.</td></tr>"

        html = f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Vérification {e(record.get('reference'))}</title>
<style>body{{background:#0e1512;color:#e8f0ec;font:15px/1.6 system-ui,sans-serif;
margin:0;padding:22px;max-width:760px}}.k{{background:#14201b;border:1px solid #22322a;
border-radius:12px;padding:18px;margin-bottom:14px}}h1{{font-size:19px;margin:0 0 4px}}
.tag{{color:#8fa89b;font-size:12px}}.v{{font-size:22px;font-weight:700;color:{couleur}}}
table{{width:100%;border-collapse:collapse;font-size:13px}}td,th{{text-align:left;
padding:7px 6px;border-bottom:1px solid #22322a}}code{{font-family:ui-monospace,monospace;
font-size:11.5px;word-break:break-all;color:#8fa89b}}</style></head><body>
<div class="k"><div class="tag">RÉPUBLIQUE GABONAISE — GESTION DOCUMENTAIRE</div>
<h1>{e(record.get('reference'))}</h1>
<div style="color:#8fa89b">{e(record.get('title'))}</div></div>
<div class="k"><div class="tag">INTÉGRITÉ DU FICHIER</div>
<div class="v">{etat}</div>
<div class="tag">Empreinte consignée</div>
<code>{e(record.get('sha256')) or 'sans fichier joint'}</code></div>
<div class="k"><div class="tag">CHAÎNE DE VALIDATION</div>
<table><tr><th>Rôle</th><th>Nom</th><th>Date</th><th>Type</th></tr>{lignes}</table></div>
<div class="k"><div class="tag">STATUT</div>{e(record.get('status','').replace('_',' '))}
· version {record.get('version',1)}</div>
</body></html>"""
        return self._send(200, html.encode("utf-8"), ctype="text/html; charset=utf-8")

    # ── fichiers statiques (l'interface) ─────────────────────
    def _serve_static(self, path: str):
        rel = "index.html" if path == "/" else path[len("/static/"):]
        rel = os.path.normpath(rel).lstrip("/")
        target = os.path.join(STATIC_DIR, rel)
        if not target.startswith(STATIC_DIR) or not os.path.isfile(target):
            return self._err(404, "fichier introuvable")
        ctypes = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                  ".js": "application/javascript; charset=utf-8", ".svg": "image/svg+xml",
                  ".png": "image/png", ".webmanifest": "application/manifest+json"}
        ctype = ctypes.get(os.path.splitext(target)[1], "application/octet-stream")
        with open(target, "rb") as fh:
            donnees = fh.read()
        # Compression à la volée : le Javascript et le CSS se compressent à
        # 70 %, ce qui compte sur une liaison 3G. On ne compresse que si le
        # client l'accepte, et pas les images (déjà compressées).
        accepte = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        if accepte and len(donnees) > 1024 and \
                os.path.splitext(target)[1] in (".html", ".css", ".js", ".svg", ".json"):
            compresse = gzip.compress(donnees, 6)
            if len(compresse) < len(donnees):
                return self._send(200, compresse, ctype=ctype,
                                  extra={"Content-Encoding": "gzip",
                                         "Vary": "Accept-Encoding"})
        return self._send(200, donnees, ctype=ctype)


def seed(db_path: str, demo: bool) -> None:
    """Jeu de démonstration réaliste (administration gabonaise)."""
    if not demo:
        return
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    with _db_lock, connect(db_path) as conn:
        if conn.execute("SELECT COUNT(*) c FROM records").fetchone()["c"]:
            return
        exemples = [
            ("Courrier arrivé n° 0432/2026/SGG", "Demande d'agrément — Société Ogooué Logistique",
             "courrier", "arrivee", "Ministère des Transports", "2026-11-04", "interne",
             "Le dossier de demande d'agrément, transmis en cinq exemplaires, comporte la "
             "totalité des pièces requises. Le pétitionnaire sollicite un agrément pour le "
             "transport de marchandises sur le corridor Libreville-Franceville."),
            ("Note de service n° 118/MENI", "Circulaire relative à la rentrée scolaire 2026",
             "circulaire", "depart", "Ministère de l'Éducation", "2026-11-12", "public",
             "Les chefs d'établissement veilleront à la transmission des effectifs avant la "
             "fin du mois. La rentrée scolaire est fixée au 5 octobre 2026 sur l'ensemble du "
             "territoire."),
            ("Décision n° 007/ANINF/2026", "Communication institutionnelle sur la 5G",
             "decision", "interne", "ANINF", "2026-10-26", "public",
             "Le déploiement de la cinquième génération de téléphonie mobile a été lancé lors "
             "de la Gabon Digital Week. La mutualisation des infrastructures est encouragée."),
            ("Note confidentielle n° 31/PR", "Évaluation de la sécurité du réseau",
             "note", "interne", "Présidence de la République", "2026-11-20", "confidentiel",
             "Audit des accès au réseau de l'administration gabonaise (RAG). Les conclusions "
             "sont classifiées et ne doivent pas quitter le territoire national."),
            ("Courrier départ n° 2197/MEF", "Transmission du projet de budget 2027",
             "courrier", "depart", "Ministère de l'Économie", "2026-11-25", "interne",
             "Le projet de loi de finances pour l'exercice 2027 est transmis pour examen. "
             "Le budget du numérique progresse fortement."),
        ]
        # Les pièces de démonstration ont des âges choisis pour montrer les
        # TROIS états du contrôle, sinon deux écrans sur trois restent vides :
        #   0 j  → à jour
        #  13 j  → échéance proche (courrier, délai 15 : il reste 2 jours —
        #          c'est le cas où l'on peut encore agir, et celui qu'un
        #          tableau qui ne parle que de retards ne montre jamais)
        #  41 j  → dépassé
        ages = [0, 13, 22, 3, 41, 58]
        for rang, (ref, title, dtype, direction, corr, ddate, classif, body) in \
                enumerate(exemples):
            ts = now_iso()
            entre = (datetime.utcnow() - timedelta(days=ages[rang % len(ages)])
                     ).strftime("%Y-%m-%dT%H:%M:%SZ")
            cur = conn.execute(
                """INSERT INTO records(reference,title,doc_type,direction,correspondent,
                        doc_date,classification,status,owner,tags,body,updated_at,version,
                        entree_etat_le)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,?)""",
                (ref, title, dtype, direction, corr, ddate, classif,
                 "recu", "agent.demo", "gabon,administration", body, ts, entre),
            )
            audit(conn, cur.lastrowid, "creation", "jeu-demo", title)
        conn.commit()
    print(f"[keli] jeu de démonstration : {len(exemples)} documents chargés")


# Comptes de démonstration : un par échelon de la hiérarchie, pour que
# l'on puisse constater en direct que les droits changent le résultat.
DEMO_USERS = [
    ("marie", "Marie-Thérèse Ondo", "viseur", "confidentiel", "Chef de service, Bureau d'Ordre"),
    ("aline", "Aline Nzue", "redacteur", "interne", "Rédactrice"),
    ("pierre", "Pierre Nguema", "lecteur", "public", "Agent courrier"),
]


def seed_users(db_path: str, demo: bool) -> None:
    """Comptes : administrateur d'amorçage + un agent par échelon.

    Le mot de passe de démonstration n'est posé que si KELI_DEMO_USERS=1 ;
    en production, l'administrateur crée les comptes un par un.
    """
    with connect(db_path) as conn:
        if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            return
        mdp_admin = os.environ.get("KELI_ADMIN_PASSWORD")
        admin_pwd = mdp_admin or "ChangezMoi2026!"
        auth.create_user(conn, "admin", admin_pwd, "Administrateur KELI",
                         "administrateur", "confidentiel", "Administrateur système")
        print("[keli] compte d'amorçage : admin / "
              + ("*** (variable KELI_ADMIN_PASSWORD)" if mdp_admin else admin_pwd))
        if not mdp_admin:
            print("[keli] ⚠ AVERTISSEMENT : mot de passe par défaut, "
                  "à changer avant tout déploiement")
        # le scanner est un compte à part entière : ses dépôts sont traçables
        # et ne peuvent pas être confondus avec ceux d'un agent.
        auth.create_user(conn, "scanner", os.urandom(24).hex(),
                         "Scanner — Courrier Arrivée", "redacteur", "interne",
                         "Automate de numérisation")
        if demo and os.environ.get("KELI_DEMO_USERS", "1") == "1":
            for username, full_name, role, classif, fonction in DEMO_USERS:
                try:
                    auth.create_user(conn, username, "Keli2026!", full_name, role,
                                     classif, fonction)
                except ValueError as e:
                    print(f"[keli] compte {username} ignoré : {e}")
            print("[keli] comptes de démonstration : marie / aline / pierre, "
                  "mot de passe Keli2026!")
        conn.commit()


TRAVAILLEUR_OCR = None
TRAVAILLEUR_ACCUSES = None


def _boucle_ocr(db_path: str, intervalle: float = 60.0) -> None:
    """Le travailleur de fond : balaie la file, dort, recommence.

    Il est discret par construction : une passe qui ne trouve rien ne dit
    rien. Un serveur qui bavarde toutes les minutes finit par être ignoré,
    et c'est précisément au moment où il aurait quelque chose à dire qu'on
    ne le lirait plus.
    """
    while True:
        try:
            with connect(db_path) as conn:
                bilan = ocr.passer(conn, limite=20)
            if bilan["traites"]:
                voies = ", ".join(f"{k}={v}" for k, v in bilan["voies"].items())
                print(f"[ocr] {bilan['traites']} pièce(s) examinée(s), "
                      f"{bilan['lus']} enrichie(s) ({voies})")
        except Exception as exc:      # un incident ne doit pas tuer le fil
            print(f"[ocr] incident ignoré : {type(exc).__name__}: {exc}")
        time.sleep(intervalle)


def _boucle_reprise(db_path: str, intervalle: float = 60.0) -> None:
    """Le travailleur de la file d'accusés : envoie ce qui est dû, dors.

    Il tourne même quand aucun relais n'est réglé : c'est ainsi qu'une
    file constituée pendant une panne repart d'elle-même une fois le
    relais revenu, sans qu'on aille la relancer à la main.
    """
    while True:
        try:
            with connect(db_path) as conn:
                bilan = reprendre_accuses(conn, limite=10)
            if bilan["envoyes"] or bilan["abandonnes"]:
                print(f"[accuses] {bilan['envoyes']} envoyé(s), "
                      f"{bilan['encore_en_echec']} encore en échec, "
                      f"{bilan['abandonnes']} abandonné(s)")
        except Exception as exc:      # un incident ne doit pas tuer le fil
            print(f"[accuses] incident ignoré : {type(exc).__name__}: {exc}")
        time.sleep(intervalle)


def traiter_ocr(db_path: str, limite: int = 50, boucle: bool = False,
                intervalle: float = 60.0) -> dict:
    """Passe le travailleur OCR sur la base : une fois, ou en boucle.

    En boucle, il balaie la file toutes les `intervalle` secondes. C'est la
    forme prévue pour la nuit : le service reste vif pour les agents pendant
    que les scans se laissent lire.
    """
    total = {"passes": 0, "traites": 0, "lus": 0}
    while True:
        with connect(db_path) as conn:
            bilan = ocr.passer(conn, limite=limite)
        total["passes"] += 1
        total["traites"] += bilan["traites"]
        total["lus"] += bilan["lus"]
        if bilan["traites"]:
            voies = ", ".join(f"{k}={v}" for k, v in bilan["voies"].items()) or "rien"
            print(f"[ocr] passe {total['passes']} : {bilan['traites']} document(s), "
                  f"{bilan['lus']} avec du texte ({voies})")
        if not boucle:
            if bilan["sans_moteur"]:
                print(f"[ocr] {bilan['sans_moteur']} image(s) en attente : "
                      "installez Tesseract pour les lire (apt install tesseract-ocr "
                      "tesseract-ocr-fra)")
            return {**bilan, **total}
        if bilan["traites"] == 0:
            time.sleep(intervalle)


def main() -> None:
    ap = argparse.ArgumentParser(description="KELI — noyau documentaire souverain")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8080)))
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--db", default=os.environ.get("KELI_DB", DEFAULT_DB))
    ap.add_argument("--no-demo", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    # travailleur OCR : `--ocr` traite la file une fois puis sort ;
    # `--ocr --ocr-boucle` reste pour la nuit.
    ap.add_argument("--ocr", action="store_true",
                    help="traiter les documents en attente de texte, puis sortir")
    ap.add_argument("--ocr-boucle", action="store_true",
                    help="rester et balayer la file toutes les --ocr-intervalle secondes")
    ap.add_argument("--ocr-intervalle", type=float, default=60.0)
    ap.add_argument("--ocr-limite", type=int, default=50)
    args = ap.parse_args()

    if args.ocr or args.ocr_boucle:
        init_db(args.db)          # applique les migrations si besoin
        bilan = traiter_ocr(args.db, limite=args.ocr_limite,
                            boucle=args.ocr_boucle,
                            intervalle=args.ocr_intervalle)
        if not args.ocr_boucle:
            print(f"[ocr] terminé : {bilan['traites']} document(s) examiné(s), "
                  f"{bilan['lus']} enrichi(s)")
        return

    t0 = time.time()
    init_db(args.db)
    Handler.db_path = args.db
    Handler.quiet = args.quiet
    seed_users(args.db, not args.no_demo)
    seed(args.db, not args.no_demo)

    # dossier surveillé : les scanners déposent, KELI ingère
    global HOTFOLDER
    hot_dir = os.environ.get("KELI_HOTFOLDER") or os.path.join(
        os.path.dirname(os.path.abspath(args.db)), "..", "hotfolder")
    hot_dir = os.path.abspath(hot_dir)
    if os.environ.get("KELI_HOTFOLDER_ENABLED", "1") != "0":
        def _ingest(name, data, source):
            # pas de verrou ici : ingest_file/attach_file gèrent leur propre
            # section critique (et _db_lock est réentrant par sécurité).
            with connect(args.db) as c:
                rec = ingest_scan(c, name, data, "Courrier Arrivée", "scanner")
                return {"id": rec["id"], "reference": rec["reference"],
                        "rattache": rec.get("_rattachement")}
        HOTFOLDER = webdav.HotFolder(hot_dir, _ingest,
                                     interval=float(os.environ.get("KELI_HOTFOLDER_INTERVAL", 2.0)))
        HOTFOLDER.start()
        print(f"[keli] dossier surveillé : {hot_dir}")

    # travailleur OCR : en tâche de fond, il rattrape les scans sans bloquer
    # le dépôt. Il ne démarre que si un moteur est installé — sans lui il
    # n'aurait rien à faire, et le signaler à chaque minute serait du bruit.
    global TRAVAILLEUR_OCR
    if ocr.moteur() and os.environ.get("KELI_OCR_AUTO", "1") != "0":
        TRAVAILLEUR_OCR = threading.Thread(
            target=_boucle_ocr, args=(args.db,), daemon=True,
            name="ocr").start()
        print(f"[keli] travailleur OCR en tâche de fond ({ocr.langues()})")

    # file de reprise des accusés : elle tourne même sans relais, pour que
    # le réglage du relais suffise à débloquer ce qui attendait
    global TRAVAILLEUR_ACCUSES
    if os.environ.get("KELI_ACCUSES_AUTO", "1") != "0":
        TRAVAILLEUR_ACCUSES = threading.Thread(
            target=_boucle_reprise, args=(args.db,), daemon=True,
            name="accuses").start()
        print("[keli] file de reprise des accusés en tâche de fond")

    # boîte aux lettres : le courrier entre dans le circuit sans qu'on l'y pousse
    global BOITE
    hote = os.environ.get("KELI_IMAP_HOTE")
    if hote and os.environ.get("KELI_IMAP_UTILISATEUR"):
        def _traiter(message):
            with connect(args.db) as c:
                bilan = deposer_courriel(c, message)
                return {
                    "documents": [d["reference"] for d in bilan["documents"]],
                    "ignore": bilan["ignore"],
                    "motif": bilan["motif"],
                    "deja_vu": bilan["deja_vu"],
                }
        BOITE = mailbox.BoiteEntrante(
            hote,
            os.environ["KELI_IMAP_UTILISATEUR"],
            os.environ.get("KELI_IMAP_MOTDEPASSE", ""),
            _traiter,
            dossier=os.environ.get("KELI_IMAP_DOSSIER", "INBOX"),
            intervalle=float(os.environ.get("KELI_IMAP_INTERVALLE", 60)),
            ssl=os.environ.get("KELI_IMAP_SSL", "1") != "0",
            port=int(os.environ["KELI_IMAP_PORT"]) if os.environ.get("KELI_IMAP_PORT") else None,
        )
        BOITE.start()
        print(f"[keli] boîte aux lettres : {hote} / {BOITE.dossier} "
              f"(toutes les {BOITE.intervalle:.0f} s)")
    else:
        print("[keli] boîte aux lettres : non configurée "
              "(KELI_IMAP_HOTE + KELI_IMAP_UTILISATEUR) — import .eml disponible")

    boot_ms = (time.time() - t0) * 1000

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    print(f"[keli] prêt en {boot_ms:.0f} ms — http://{args.host}:{args.port}  (pid {os.getpid()})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[keli] arrêt.")


if __name__ == "__main__":
    main()
