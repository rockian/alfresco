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


def noter_consultation(conn, lien_id: int) -> None:
    conn.execute("UPDATE liens SET consultations=consultations+1, "
                 "derniere_le=? WHERE id=?",
                 (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), lien_id))
    conn.commit()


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
                  consultations, derniere_le
           FROM liens WHERE record_id=? ORDER BY id DESC""", (record_id,))]


def peut_etre_public(record: dict) -> bool:
    """Seul un document `public` peut recevoir un lien ouvert.

    Un lien qu'on colle dans un courriel est, de fait, une publication. Le
    service ne peut pas prétendre contrôler qui lit un `interne` si l'adresse
    circule — il refuse donc de fabriquer le lien.
    """
    return (record.get("classification") or "interne") == "public"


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
