#!/usr/bin/env python3
"""Liens permanents — coller une adresse dans une écriture comptable.

Le besoin, tel qu'il a été formulé : « coller l'URL Alfresco nodeRef dans les
écritures Sage/SAP, sans code ». Ce module produit cette adresse, avec trois
propriétés qui manquent à un simple nodeRef.

1. **Elle ne casse pas quand le document change.** Un lien construit sur
   l'identifiant interne survit à un renommage, à un reclassement, à un
   changement de version. Seule une suppression le casse — et il le dit.

2. **Elle ne peut pas être devinée.** `/verifier/12` se parcourt en changeant
   un chiffre : c'est ce qui a fait fuiter des documents dans beaucoup de
   déploiements. Ici le jeton est aléatoire, stocké **haché**, donc une copie
   de la base ne permet pas de reconstruire les liens distribués.

3. **Elle est révocable et expirante.** Un lien collé dans une pièce
   comptable l'est pour des années : il ne doit pas expirer par défaut. Mais
   un lien qui a circulé de travers doit pouvoir être coupé — ce qu'un jeton
   signé, non stocké, ne permet pas.

Ce que ce module ne prétend pas faire : authentifier un lecteur. Un lien
`public` est lisible par qui le détient — c'est le principe même d'un lien
qu'on colle dans un courrier. Un document `interne` ou `confidentiel` n'a donc
jamais de lien public : il a un lien de consultation qui exige une session.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import time

DUREE_DEFAUT = None              # pas d'expiration : une écriture comptable vit des années
DUREE_MAX = 3650                 # 10 ans, au cas où l'on veuille borner
DEFAULT_CLASSIFICATION = "interne"   # en l'absence de champ, on suppose le plus fermé


def empreinte(jeton: str) -> str:
    """Empreinte d'un jeton de lien. On ne stocke jamais le jeton lui-même."""
    return hashlib.sha256(("lien:" + jeton).encode()).hexdigest()


def _domaine() -> str:
    """Adresse publique du service, telle qu'elle figurera dans le lien.

    Une IP interne ou `localhost` produit un lien qui ne quitte pas le
    bâtiment : c'est le premier échec constaté quand on déplace la GED sans
    changer cette valeur.
    """
    return (os.environ.get("KELI_DOMAINE") or "ged.example.ga").rstrip("/")


def base_url() -> str:
    return f"https://{_domaine()}" if not _domaine().startswith("http") else _domaine()


def url_lien(jeton: str) -> str:
    return f"{base_url()}/lien/{jeton}"


def url_verification(reference: str, cachet: str) -> str:
    """Adresse de vérification scellée : lisible par un tiers, non énumérable."""
    return f"{base_url()}/verifier/{reference}/{cachet}"


def url_consultation(record_id: int) -> str:
    """Lien interne d'un document non public : exige une session."""
    return f"{base_url()}/document/{record_id}"


def valide(lien: dict, maintenant: float | None = None) -> tuple[bool, str]:
    """Un lien est-il utilisable ? Renvoie (valide, motif si non)."""
    if lien.get("revoque_le"):
        return False, f"lien révoqué le {str(lien['revoque_le'])[:10]}"
    expire = lien.get("expire_le")
    if expire is not None and float(expire) < (maintenant or time.time()):
        return False, "lien expiré"
    return True, ""


def creer(conn, record_id: int, acteur: str, libelle: str = "",
          duree: int | None = DUREE_DEFAUT) -> dict:
    """Crée un lien et renvoie {jeton, url, id}. Le jeton n'est montré qu'une fois."""
    jeton = secrets.token_urlsafe(18)          # 24 caractères, ~143 bits
    expire = int(time.time()) + duree if duree else None
    conn.execute(
        """INSERT INTO liens(empreinte, record_id, cree_le, cree_par, libelle,
                             expire_le, consultations)
           VALUES (?,?,?,?,?,?,0)""",
        (empreinte(jeton), record_id, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
         acteur, (libelle or "")[:120], expire))
    conn.commit()
    ligne = conn.execute("SELECT id FROM liens WHERE empreinte=?",
                         (empreinte(jeton),)).fetchone()
    return {"id": ligne["id"], "jeton": jeton, "url": url_lien(jeton),
            "expire_le": expire}


def resoudre(conn, jeton: str) -> dict | None:
    """Retrouve un lien par son jeton, sans jamais le stocker en clair."""
    if not jeton or len(jeton) < 12:
        return None
    row = conn.execute("SELECT * FROM liens WHERE empreinte=?",
                       (empreinte(jeton),)).fetchone()
    return dict(row) if row else None


def revoquer(conn, lien_id: int, acteur: str, motif: str = "") -> bool:
    cur = conn.execute("UPDATE liens SET revoque_le=?, revoque_par=?, motif=? "
                       "WHERE id=? AND revoque_le IS NULL",
                       (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        acteur, (motif or "")[:200], lien_id))
    conn.commit()
    return cur.rowcount > 0


def lister(conn, record_id: int) -> list[dict]:
    """Liens d'un document — sans le jeton, qui n'existe plus en clair."""
    return [dict(r) for r in conn.execute(
        """SELECT id, cree_le, cree_par, libelle, expire_le, revoque_le,
                  consultations, derniere_le, protection, essais
           FROM liens WHERE record_id=? ORDER BY id DESC""", (record_id,))]


def peut_etre_public(record: dict) -> bool:
    """Seul un document `public` peut recevoir un lien ouvert, sans code.

    Un lien qu'on colle dans un courriel est, de fait, une publication. Le
    service ne peut pas prétendre contrôler qui lit un `interne` si l'adresse
    circule — il refuse donc de fabriquer un lien ouvert.

    Depuis l'ouverture aux pièces comptables, les autres documents ont une
    **seconde voie** : un lien protégé par un code (voir `code_lien`). Le
    document reste alors inaccessible à qui détient l'adresse seule — ce qui
    est le cas réel d'un lien collé dans Sage, dont l'URL finit dans des
    sauvegardes, des journaux de proxy et des exports.
    """
    return (record.get("classification") or DEFAULT_CLASSIFICATION) == "public"


# ───────────────────────────────────── liens protégés par un code

CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"    # sans 0/O, 1/I, L : dicté au téléphone
CODE_LONGUEUR = 12                                   # ~59 bits
CODE_DUREE_DEFAUT = 365                              # un an : le temps d'un contrôle
CODE_DUREE_MAX = 3650
CODE_ESSAIS_MAX = 10                                 # par lien, jamais remis à zéro


def _normaliser_code(code: str) -> str:
    """Le code se dicte et se recopie : on ignore casse, espaces et tirets."""
    return "".join(c for c in (code or "").upper() if c in CODE_ALPHABET)


def generer_code() -> str:
    brut = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LONGUEUR))
    return "-".join(brut[i:i + 4] for i in range(0, CODE_LONGUEUR, 4))


def empreinte_code(code: str) -> str:
    """Empreinte du code d'accès. Un code court se casse hors ligne : scrypt."""
    from auth import hash_password          # import tardif : évite un cycle
    return hash_password("code:" + _normaliser_code(code))


def verifier_code(code: str, stored: str) -> bool:
    from auth import verify_password
    return bool(stored) and verify_password("code:" + _normaliser_code(code), stored)


def creer_protege(conn, record_id: int, acteur: str, libelle: str = "",
                  duree: int | None = CODE_DUREE_DEFAUT) -> dict:
    """Crée un lien protégé et renvoie {id, url, code, expire_le}.

    Le code n'est montré qu'une fois, comme le jeton : seule son empreinte
    scrypt reste en base.
    """
    jeton = secrets.token_urlsafe(18)
    code = generer_code()
    duree = CODE_DUREE_DEFAUT if duree is None else max(1, min(int(duree), CODE_DUREE_MAX))
    expire = int(time.time()) + duree if duree else None
    conn.execute(
        """INSERT INTO liens(empreinte, record_id, cree_le, cree_par, libelle,
                             expire_le, consultations, protection, code_empreinte,
                             essais)
           VALUES (?,?,?,?,?,?,0,'code',?,0)""",
        (empreinte(jeton), record_id,
         time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
         acteur, (libelle or "")[:120], expire, empreinte_code(code)))
    conn.commit()
    ligne = conn.execute("SELECT id FROM liens WHERE empreinte=?",
                         (empreinte(jeton),)).fetchone()
    return {"id": ligne["id"], "jeton": jeton, "code": code,
            "url": url_lien(jeton), "expire_le": expire}


def est_protege(lien: dict) -> bool:
    return (lien.get("protection") or "ouvert") == "code"


def peut_acceder(lien: dict, code: str | None,
                 maintenant: float | None = None) -> tuple[bool, str]:
    """Un lien protégé est-il ouvert avec ce code ? (valide, motif)."""
    ok, motif = valide(lien, maintenant)
    if not ok:
        return False, motif
    if not est_protege(lien):
        return True, ""
    restants = CODE_ESSAIS_MAX - int(lien.get("essais") or 0)
    if restants <= 0:
        return False, ("trop de tentatives sur ce lien : il est verrouillé. "
                       "Demandez un nouveau lien au service qui vous l'a remis.")
    if not code:
        return False, "code nécessaire"
    if not verifier_code(code, lien.get("code_empreinte")):
        return False, f"code incorrect ({max(restants - 1, 0)} essai(s) restant(s))"
    return True, ""


def noter_essai(conn, lien_id: int) -> int:
    """Compte une tentative ratée. Renvoie le nombre d'essais restants."""
    conn.execute("UPDATE liens SET essais=essais+1 WHERE id=?", (lien_id,))
    conn.commit()
    row = conn.execute("SELECT essais FROM liens WHERE id=?", (lien_id,)).fetchone()
    return max(CODE_ESSAIS_MAX - int(row["essais"]), 0)


def noter_consultation(conn, lien_id: int, ip: str = "", acteur: str = "") -> None:
    """Consigne une consultation : compteur, date, et la trace détaillée.

    Le compteur ne dit pas *qui* a ouvert un lien collé dans une écriture
    comptable. Le service qui l'a émis doit pouvoir répondre à « d'où a-t-on
    consulté cette pièce ? » — c'est le journal `lien_consultations`.
    """
    maintenant = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    conn.execute("UPDATE liens SET consultations=consultations+1, derniere_le=? "
                 "WHERE id=?", (maintenant, lien_id))
    conn.execute("""INSERT INTO lien_consultations(lien_id, at, ip, acteur)
                    VALUES (?,?,?,?)""",
                 (lien_id, maintenant, (ip or "")[:64], (acteur or "")[:80]))
    conn.commit()


def consultations(conn, lien_id: int, limite: int = 50) -> list[dict]:
    """Les dernières consultations d'un lien, pour l'écran du document."""
    return [dict(r) for r in conn.execute(
        """SELECT at, ip, acteur FROM lien_consultations
           WHERE lien_id=? ORDER BY id DESC LIMIT ?""", (lien_id, limite))]


def texte_a_coller(reference: str, url: str) -> str:
    """Ce qui va dans le champ « pièce jointe » du logiciel comptable.

    Court, sur une ligne : les champs de Sage et SAP sont étroits, et une
    adresse coupée sur deux lignes n'est plus cliquable une fois collée.
    """
    return f"{reference} — {url}"


def qr_payload_pour_lien(reference: str, url: str) -> str:
    """Charge utile du QR apposé sur une page de garde : l'adresse elle-même.

    Un QR qui contient une adresse reste lisible par n'importe quel
    téléphone, sans application dédiée — c'est ce qui le rend utilisable par
    un contrôleur devant une liasse papier.
    """
    return url
