#!/usr/bin/env python3
"""
Authentification et traçabilité réelle des acteurs.

Le problème corrigé ici : dans la version précédente, l'identité était
déclarée par le client (`X-Actor`) et l'habilitation aussi (paramètre `hab`).
N'importe qui pouvait viser au nom du directeur général, et lire les documents
confidentiels en changeant un paramètre d'URL. Une piste d'audit qui consigne
des noms non vérifiés n'a aucune valeur probante : elle est décorative.

Ce module fournit :

  * des comptes avec mot de passe **scrypt** (N=2^14, sel aléatoire) ;
  * des sessions serveur avec jeton opaque et expiration ;
  * **quatre rôles aux droits croissants** : lecteur < redacteur < viseur <
    administrateur — et une habilitation de classification distincte du rôle :
    un rédacteur peut n'avoir accès qu'aux documents « interne » ;
  * **le journal en chaîne de hachage** : chaque entrée contient l'empreinte
    de la précédente, ce qui rend toute suppression ou réécriture détectable.

Choix assumés :

  * scrypt de la bibliothèque standard (pas de bcrypt à installer). N=2^14
    est un compromis raisonnable : ~50 ms par vérification, ce qui suffit
    contre une attaque hors ligne et reste imperceptible à la connexion.
  * Jetons de session aléatoires conservés **hachés** en base : une fuite de
    la base ne permet pas de rejouer les sessions actives.
  * Pas de JWT. Un jeton opaque + table de sessions permet la révocation
    immédiate, ce qu'un JWT sans liste noire ne permet pas.
"""

from __future__ import annotations

import hashlib
import base64
import hmac
import json
import os
import secrets
import sqlite3
import time
from datetime import datetime, timezone

# ── rôles et droits, du plus faible au plus fort
ROLES = ["lecteur", "redacteur", "viseur", "administrateur"]
ROLE_RANK = {r: i for i, r in enumerate(ROLES)}

# ── habilitations de classification
CLASSIFICATIONS = ["public", "interne", "confidentiel"]
CLASS_RANK = {c: i for i, c in enumerate(CLASSIFICATIONS)}

SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1
SESSION_TTL = int(os.environ.get("KELI_SESSION_TTL", 8 * 3600))


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ─────────────────────────────────────────────── mots de passe

def hash_password(password: str, salt: bytes | None = None) -> str:
    """scrypt : sel aléatoire de 16 octets, sortie 32 octets, format compact."""
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                        n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Comparaison à temps constant. Ne lève jamais sur un format inconnu."""
    try:
        algo, n, r, p, salt_hex, dk_hex = stored.split("$")
        if algo != "scrypt":
            return False
        dk = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex),
                            n=int(n), r=int(r), p=int(p), dklen=len(bytes.fromhex(dk_hex)))
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


# ─────────────────────────────────────────────── utilisateurs

def create_user(conn: sqlite3.Connection, username: str, password: str,
                full_name: str, role: str = "lecteur",
                classification: str = "public", fonction: str = "") -> dict:
    username = (username or "").strip().lower()
    if not username or len(username) < 2:
        raise ValueError("identifiant invalide")
    if len(password or "") < 8:
        raise ValueError("mot de passe trop court (8 caractères minimum)")
    if role not in ROLE_RANK:
        raise ValueError("rôle inconnu")
    if classification not in CLASS_RANK:
        raise ValueError("classification inconnue")
    if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
        raise ValueError("identifiant déjà pris")
    conn.execute(
        """INSERT INTO users(username, password_hash, full_name, fonction,
                             role, classification, actif, created_at)
           VALUES (?,?,?,?,?,?,1,?)""",
        (username, hash_password(password), full_name, fonction, role,
         classification, now_iso()))
    conn.commit()
    return get_user(conn, username)


def get_user(conn: sqlite3.Connection, username: str) -> dict | None:
    row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d.pop("password_hash", None)
    return d


def list_users(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT username, full_name, fonction, role, classification, actif, created_at
           FROM users ORDER BY username""").fetchall()
    return [dict(r) for r in rows]


# ─────────────────────────────────────────────── sessions

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def login(conn: sqlite3.Connection, username: str, password: str) -> tuple[str, dict]:
    """Renvoie (jeton en clair, utilisateur). Le jeton n'est stocké que haché."""
    username = (username or "").strip().lower()
    row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    # On vérifie TOUJOURS le mot de passe, même si l'utilisateur n'existe pas :
    # sinon le temps de réponse révèle quels comptes existent.
    stored = row["password_hash"] if row else \
        "scrypt$16384$8$1$" + "00" * 16 + "$" + "00" * 32
    ok = verify_password(password or "", stored)
    if not row or not ok or not row["actif"]:
        raise PermissionError("identifiants invalides")
    token = secrets.token_urlsafe(32)
    conn.execute(
        """INSERT INTO sessions(token_hash, username, created_at, expires_at, ip)
           VALUES (?,?,?,?,?)""",
        (_token_hash(token), username, now_iso(),
         int(time.time()) + SESSION_TTL, ip_or_empty(None)))
    conn.commit()
    return token, get_user(conn, username)


def ip_or_empty(ip: str | None) -> str:
    return (ip or "")[:64]


def resolve_session(conn: sqlite3.Connection, token: str | None) -> dict | None:
    """Retrouve l'utilisateur d'un jeton, ou None. Purge au passage l'expiré."""
    if not token:
        return None
    row = conn.execute("SELECT * FROM sessions WHERE token_hash=?",
                       (_token_hash(token),)).fetchone()
    if not row:
        return None
    if row["expires_at"] < int(time.time()):
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
        conn.commit()
        return None
    user = get_user(conn, row["username"])
    if not user or not user["actif"]:
        return None
    return user


def logout(conn: sqlite3.Connection, token: str | None) -> None:
    if token:
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
        conn.commit()


def purge_expired_sessions(conn: sqlite3.Connection) -> int:
    cur = conn.execute("DELETE FROM sessions WHERE expires_at < ?", (int(time.time()),))
    conn.commit()
    return cur.rowcount


def active_sessions(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT username, created_at, expires_at FROM sessions
           WHERE expires_at >= ? ORDER BY created_at DESC""",
        (int(time.time()),)).fetchall()
    return [dict(r) for r in rows]


# ─────────────────────────────────────────────── autorisations

def can(user: dict | None, action: str, resource: dict | None = None) -> bool:
    """Décide d'un droit. Centralisé : une seule fonction à auditer."""
    if not user:
        return False
    role = user.get("role", "lecteur")

    if action == "rechercher":
        return True
    if action == "lire":
        if resource is None:
            return True
        return (CLASS_RANK.get(resource.get("classification", "public"), 2)
                <= CLASS_RANK.get(user.get("classification", "public"), 0))
    if action == "deposer":
        return ROLE_RANK.get(role, 0) >= ROLE_RANK["redacteur"]
    if action == "viser":
        return ROLE_RANK.get(role, 0) >= ROLE_RANK["viseur"]
    if action == "transitioner":
        return ROLE_RANK.get(role, 0) >= ROLE_RANK["redacteur"]
    if action == "administrer":
        return role == "administrateur"
    return False


def max_classification(user: dict | None) -> str:
    """Habilitation effective : sert à filtrer les résultats de recherche."""
    if not user:
        return "public"
    return user.get("classification", "public")


# ─────────────────────────────────────────────── chaîne d'audit

GENESIS = "0" * 64


def audit_hash(prev: str, record_id, action: str, actor: str, at: str,
               detail: str) -> str:
    """Empreinte d'une entrée, liée à la précédente.

    Le champ `prev` est ce qui rend le journal infalsifiable en pratique :
    modifier ou supprimer une entrée rompt toutes les suivantes. Un auditeur
    n'a besoin que de recalculer la chaîne pour détecter l'altération.
    """
    payload = json.dumps([prev, record_id, action, actor, at, detail or ""],
                         ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def last_hash(conn: sqlite3.Connection) -> str:
    """Tête de chaîne, ou genèse scellée si le journal est encore vierge.

    Une base antérieure à l'enchaînement possède des entrées sans empreinte :
    elles sont alors scellées une fois pour toutes (voir `sceller_heritage`)
    et leur sceau sert de point de départ.
    """
    row = conn.execute("SELECT hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
    if row and row["hash"]:
        return row["hash"]
    scellee = conn.execute("SELECT hash FROM audit WHERE action='heritage_scelle' "
                           "ORDER BY id DESC LIMIT 1").fetchone()
    return scellee["hash"] if scellee else GENESIS


def sceller_heritage(conn: sqlite3.Connection) -> dict | None:
    """Scelle le journal antérieur à l'enchaînement, sans réécrire son passé.

    Les entrées existantes gardent leur contenu et leur horodatage ; on calcule
    une empreinte globale de leur état, et on la consigne comme point de départ
    de la chaîne. Toute modification ultérieure de ces lignes — y compris une
    suppression — fait diverger le sceau recalculé du sceau consigné : le passé
    reste donc protégé, sans avoir été falsifié par la migration elle-même.
    """
    total = conn.execute("SELECT COUNT(*) c FROM audit").fetchone()["c"]
    if not total:
        return None
    colonnes = {r["name"] for r in conn.execute("PRAGMA table_info(audit)")}
    if "hash" not in colonnes:
        conn.execute("ALTER TABLE audit ADD COLUMN prev_hash TEXT")
        conn.execute("ALTER TABLE audit ADD COLUMN hash TEXT")
        conn.commit()
    if conn.execute("SELECT 1 FROM audit WHERE hash IS NOT NULL LIMIT 1").fetchone():
        return None   # une chaîne existe déjà : rien à sceller
    h = hashlib.sha256()
    for row in conn.execute("SELECT id, record_id, action, actor, at, detail "
                            "FROM audit ORDER BY id"):
        h.update(f"{row['id']}|{row['record_id']}|{row['action']}|"
                 f"{row['actor']}|{row['at']}|{row['detail'] or ''}\n".encode())
    empreinte = h.hexdigest()
    # on écrit la ligne d'enchaînement directement : `audit()` appartient à
    # app.py, l'appeler d'ici créerait une dépendance circulaire.
    at = now_iso()
    prev = GENESIS
    detail = f"{total} entrées antérieures scellées — empreinte {empreinte}"
    h2 = audit_hash(prev, None, "heritage_scelle", "systeme", at, detail)
    conn.execute("INSERT INTO audit(record_id, action, actor, at, detail, prev_hash, hash) "
                 "VALUES (?,?,?,?,?,?,?)",
                 (None, "heritage_scelle", "systeme", at, detail, prev, h2))
    conn.commit()
    return {"entrees": total, "empreinte": empreinte}


def cle_cachet(conn: sqlite3.Connection) -> bytes:
    """Clé de cachet des liens publics, tirée une fois par base.

    Conservée dans la table `secrets` : la sauvegarde d'un seul fichier suffit
    donc à préserver les liens déjà distribués. Elle n'a pas à être connue des
    agents — seule la vérification s'en sert.
    """
    row = conn.execute("SELECT valeur FROM secrets WHERE nom='cachet'").fetchone()
    if row:
        return bytes.fromhex(row["valeur"])
    valeur = secrets.token_bytes(32)
    conn.execute("INSERT OR IGNORE INTO secrets(nom, valeur) VALUES ('cachet', ?)",
                 (valeur.hex(),))
    conn.commit()
    row = conn.execute("SELECT valeur FROM secrets WHERE nom='cachet'").fetchone()
    return bytes.fromhex(row["valeur"])


def cachet_reference(reference: str, cle: bytes) -> str:
    """Cachet court d'une référence : 8 caractères base32, lisible à l'oral.

    Il sert à deux choses : empêcher d'énumérer les références séquentielles
    de documents publics, et permettre à un vérificateur de contrôler une
    page sans base de données — le cachet se recalcule à partir de la clé.
    """
    brut = hmac.new(cle, ("ref:" + (reference or "")).encode(), hashlib.sha256).digest()
    return base64.b32encode(brut)[:8].decode().lower()


def verify_chain(conn: sqlite3.Connection) -> dict:
    """Vérifie toute la chaîne. Renvoie le premier point de rupture.

    Un journal antérieur à l'enchaînement est d'abord authentifié par son
    sceau (voir `sceller_heritage`), puis la chaîne proprement dite est
    vérifiée à partir de là.
    """
    scelle = conn.execute("SELECT id, detail FROM audit WHERE action='heritage_scelle' "
                          "ORDER BY id DESC LIMIT 1").fetchone()
    debut = GENESIS
    if scelle:
        attendu = (scelle["detail"] or "").rpartition("empreinte ")[2].strip()
        h = hashlib.sha256()
        for row in conn.execute("SELECT id, record_id, action, actor, at, detail "
                                "FROM audit WHERE id < ? ORDER BY id", (scelle["id"],)):
            h.update(f"{row['id']}|{row['record_id']}|{row['action']}|"
                     f"{row['actor']}|{row['at']}|{row['detail'] or ''}\n".encode())
        if h.hexdigest() != attendu:
            return {"valide": False, "rupture_a": None,
                    "entrees": conn.execute("SELECT COUNT(*) c FROM audit").fetchone()["c"],
                    "detail": "le journal antérieur ne correspond plus à son sceau "
                              "(une entrée d'avant l'enchaînement a été modifiée "
                              "ou supprimée)"}
        debut = conn.execute("SELECT hash FROM audit WHERE id=?",
                             (scelle["id"],)).fetchone()["hash"]
    prev = debut
    for row in conn.execute(
            "SELECT id, record_id, action, actor, at, detail, prev_hash, hash "
            "FROM audit WHERE id > ? ORDER BY id",
            (scelle["id"] if scelle else 0,)):
        expected = audit_hash(row["prev_hash"] or prev, row["record_id"],
                              row["action"], row["actor"], row["at"],
                              row["detail"] or "")
        if row["prev_hash"] != prev or row["hash"] != expected:
            return {"valide": False, "rupture_a": row["id"],
                    "entrees": conn.execute("SELECT COUNT(*) c FROM audit").fetchone()["c"],
                    "detail": f"entrée {row['id']} ne correspond pas à son empreinte"}
        prev = row["hash"]
    total = conn.execute("SELECT COUNT(*) c FROM audit").fetchone()["c"]
    return {"valide": True, "entrees": total, "tete": prev}
