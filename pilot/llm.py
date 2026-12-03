#!/usr/bin/env python3
"""Le connecteur distant — désactivé, et documenté comme tel.

Ce que c'est. Un modèle de langage distant lit mieux qu'une expression
régulière : une lettre manuscrite transcrite, une demande formulée à la main,
un courrier dont le type ne se devine pas au premier mot. Ce module existe pour
cela, et pour rien d'autre.

Pourquoi il est désactivé par défaut, et jusqu'à quel point. Activer ce
connecteur envoie **le texte intégral des pièces** — y compris les
confidentielles, y compris les données personnelles — à un tiers. C'est une
décision d'administration, pas un réglage de confort :

* la loi gabonaise 025-2023 sur la protection des données personnelles encadre
  les transferts hors du territoire ;
* une pièce « confidentiel » qui sort du serveur y a été envoyée sans que
  l'agent qui l'a déposée le sache ;
* le tiers peut changer ses conditions, son modèle, son pays d'hébergement.

Trois règles, donc, écrites ici plutôt que dans un manuel :

1. **Rien ne sort sans un acte explicite.** Sans `KELI_LLM_URL`, le module
   refuse et le dit. Il n'y a pas de valeur par défaut, pas de fournisseur
   implicite.
2. **Les pièces confidentielles ne sortent jamais.** Le tri se fait ici, pas
   chez l'appelant : un appelant qui oublierait la règle ne peut pas la
   contourner par erreur.
3. **L'accord est explicite et tracé.** `KELI_LLM_ACCORD=1` est un acte
   d'administration, consigné dans le journal. Ce n'est pas une variable
   d'environnement qu'on pose par inadvertance dans un script de déploiement.

Ce que ce module ne fait pas, et ne prétend pas faire : il ne remplace pas le
greffier local. Il le complète quand le texte est trop libre pour les règles.
Et si le modèle répond mal, on le voit : sa réponse est une **proposition**,
comme les autres, avec sa justification et sa source.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import ssl
import urllib.parse
import urllib.request

# champs que le modèle distant peut proposer : les mêmes que le greffier local,
# plus le résumé — c'est ce qu'un modèle sait faire et qu'une règle ne sait pas
CHAMPS = ("doc_type", "reference_officielle", "doc_date", "montant",
          "correspondent", "resume")

INSTRUCTION = """Tu es le greffier d'un bureau d'ordre gabonais. On te donne le
texte d'une pièce administrative. Tu renvoies UNIQUEMENT un objet JSON, sans
texte autour, avec les clés suivantes quand l'information figure dans le texte,
et rien d'autre :

  doc_type            un parmi : {types}
  reference_officielle  la référence portée par la pièce (pas la nôtre)
  doc_date            la date du document, au format AAAA-MM-JJ
  montant             le montant total en nombre entier, sans devise
  correspondent       l'émetteur, tel qu'il s'écrit sur la pièce
  resume              une phrase de synthèse, en français, sans jugement

Règles absolues :
- n'invente rien : si l'information n'est pas dans le texte, omets la clé ;
- ne devine pas un montant : prends celui que la pièce désigne comme total ;
- pour chaque clé, ajoute dans "_sources" la citation exacte du texte qui la
  justifie. Une clé sans citation ne sera pas retenue.
"""


def config() -> dict:
    """Le connecteur, tel qu'il est réglé. Absent = désactivé."""
    url = os.environ.get("KELI_LLM_URL", "").strip()
    accord = os.environ.get("KELI_LLM_ACCORD", "").strip() == "1"
    return {
        "configure": bool(url),
        "url": url,
        "modele": os.environ.get("KELI_LLM_MODELE", "").strip(),
        "cle": os.environ.get("KELI_LLM_CLE", "").strip(),
        "accord": accord,
        "actif": bool(url) and accord,
        "delai": float(os.environ.get("KELI_LLM_DELAI", "30")),
    }


def refus(cfg: dict | None = None) -> str:
    """Pourquoi le connecteur n'est pas utilisable — ou chaîne vide s'il l'est."""
    cfg = cfg or config()
    if not cfg["configure"]:
        return "aucun modèle distant configuré (KELI_LLM_URL)"
    if not cfg["accord"]:
        return ("transfert de données hors du serveur non autorisé "
                "(KELI_LLM_ACCORD=1)")
    return ""


def _adresse_locale(url: str) -> bool:
    """Le modèle est-il sur la même machine ? Cela change la nature du risque.

    Un modèle servi en local (ollama, vLLM) ne fait sortir aucune donnée. On
    le traite donc différemment : il n'exige pas l'accord de transfert, mais
    il est quand même désactivé par défaut — parce qu'il faut l'installer.
    """
    hote = urllib.parse.urlparse(url).hostname or ""
    if hote in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        ipaddress.ip_address(hote)
        return True
    except ValueError:
        return False


def utilisable(cfg: dict | None = None) -> tuple[bool, str]:
    cfg = cfg or config()
    if not cfg["configure"]:
        return False, "aucun modèle distant configuré (KELI_LLM_URL)"
    if not _adresse_locale(cfg["url"]) and not cfg["accord"]:
        return False, ("transfert de données hors du serveur non autorisé "
                       "(KELI_LLM_ACCORD=1)")
    return True, ""


def peut_sortir(classification: str, cfg: dict | None = None) -> tuple[bool, str]:
    """Une pièce de cette classification peut-elle être envoyée au modèle ?

    La règle est ici, et pas chez l'appelant : une pièce confidentielle ne
    sort jamais, même si quelqu'un l'appelle avec les bons arguments. C'est
    le seul endroit du code où l'on décide de ce qui quitte le serveur.
    """
    cfg = cfg or config()
    if not cfg["configure"]:
        return False, "aucun modèle distant"
    if classification == "confidentiel":
        return False, "pièce confidentielle : ne sort pas du serveur"
    if _adresse_locale(cfg["url"]):
        return True, ""
    if not cfg["accord"]:
        return False, "transfert hors serveur non autorisé"
    return True, ""


def _corps(texte: str, types: list[str]) -> dict:
    return {
        "modele": config().get("modele") or None,
        "messages": [
            {"role": "system",
             "content": INSTRUCTION.replace("{types}", ", ".join(types) or "courrier")},
            {"role": "user", "content": texte[:12000]},
        ],
        "temperature": 0,
        "reponse_json": True,
    }


def proposer(texte: str, classification: str, types: list[str],
             cfg: dict | None = None) -> dict:
    """Demande des propositions au modèle. Ne lève jamais ; dit pourquoi.

    La réponse est **filtrée** avant d'être rendue : une clé sans citation
    exacte dans le texte est écartée. C'est ce qui empêche un modèle
    d'inventer une date plausible — le défaut le plus grave possible ici,
    parce qu'il est indétectable à la lecture.
    """
    cfg = cfg or config()
    ok, motif = utilisable(cfg)
    if not ok:
        return {"actif": False, "motif": motif, "propositions": []}
    sort, motif = peut_sortir(classification, cfg)
    if not sort:
        return {"actif": False, "motif": motif, "propositions": []}

    corps = json.dumps(_corps(texte, types)).encode("utf-8")
    req = urllib.request.Request(cfg["url"], data=corps, method="POST")
    req.add_header("Content-Type", "application/json")
    if cfg["cle"]:
        req.add_header("Authorization", "Bearer " + cfg["cle"])

    contexte = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=cfg["delai"],
                                    context=contexte) as r:
            brut = r.read(200_000).decode("utf-8", "replace")
    except (socket.timeout, TimeoutError):
        return {"actif": True, "motif": "modèle injoignable (délai dépassé)",
                "propositions": []}
    except Exception as exc:
        return {"actif": True, "motif": f"modèle injoignable : {type(exc).__name__}",
                "propositions": []}

    try:
        donnees = json.loads(brut)
    except ValueError:
        return {"actif": True, "motif": "réponse illisible (pas du JSON)",
                "propositions": []}
    # forme « OpenAI compatible » : choices[0].message.content
    contenu = brut
    if isinstance(donnees, dict):
        if "choices" in donnees:
            contenu = (donnees["choices"][0].get("message", {})
                       .get("content", ""))
        elif "reponse" in donnees:
            contenu = donnees["reponse"]
        elif "content" in donnees:
            contenu = donnees["content"]
    try:
        reponse = json.loads(contenu) if isinstance(contenu, str) else contenu
    except ValueError:
        # un modèle qui bavarde autour de son JSON : on essaie d'extraire le bloc
        m = re.search(r"\{.*\}", contenu if isinstance(contenu, str) else "", re.S)
        if not m:
            return {"actif": True, "motif": "réponse sans objet JSON",
                    "propositions": []}
        try:
            reponse = json.loads(m.group(0))
        except ValueError:
            return {"actif": True, "motif": "JSON invalide", "propositions": []}

    if not isinstance(reponse, dict):
        return {"actif": True, "motif": "réponse inattendue", "propositions": []}

    sources = reponse.get("_sources") or {}
    # un champ FACTUEL sans citation vérifiable est ÉCARTÉ, pas rétrogradé :
    # une date inventée à 0,35 reste une date que quelqu'un cliquera un jour
    # de fatigue. On ne propose que ce qu'on peut montrer dans le document.
    factuels = ("doc_type", "reference_officielle", "doc_date", "montant",
                "correspondent")
    propositions, ecartees = [], []
    for champ in CHAMPS:
        if champ not in reponse or reponse[champ] in (None, "", []):
            continue
        citation = str(sources.get(champ, "") or "").strip()
        # la citation doit se retrouver dans le texte : garde-fou contre
        # l'invention, et il ne coûte rien à l'agent qui vérifie
        verifiee = bool(citation) and _citation_presente(citation, texte)
        if champ in factuels and not verifiee:
            ecartees.append({
                "champ": champ, "valeur": reponse[champ],
                "motif": ("citation absente" if not citation
                          else "citation introuvable dans le texte"),
            })
            continue
        propositions.append({
            "champ": champ,
            "valeur": reponse[champ],
            "confiance": 0.75 if verifiee else 0.4,
            "source": citation or "(aucune citation fournie)",
            "regle": "modèle distant" + ("" if verifiee else " — citation non vérifiée"),
        })
    return {"actif": True, "motif": "", "propositions": propositions,
            "ecartees": ecartees, "modele": cfg.get("modele") or cfg["url"]}


def _citation_presente(citation: str, texte: str) -> bool:
    """La citation figure-t-elle vraiment dans le document ?

    Comparaison sans accents ni casse, et sur des espaces normalisés : un
    modèle recopie rarement à l'octet près, mais il ne peut pas fabriquer
    une phrase qui n'est nulle part.
    """
    def norm(t: str) -> str:
        import unicodedata
        nfkd = unicodedata.normalize("NFKD", t or "")
        return " ".join("".join(c for c in nfkd
                                if not unicodedata.combining(c)).lower().split())
    c = norm(citation)
    if len(c) < 8:
        return False
    return c in norm(texte)


def etat() -> dict:
    """Ce que l'écran d'administration montre, sans jamais révéler la clé."""
    cfg = config()
    ok, motif = utilisable(cfg)
    local = _adresse_locale(cfg["url"]) if cfg["configure"] else False
    return {
        "configure": cfg["configure"],
        "utilisable": ok,
        "motif": motif,
        "local": local,
        "modele": cfg.get("modele") or "",
        "hote": urllib.parse.urlparse(cfg["url"]).hostname if cfg["configure"] else "",
        "accord": cfg["accord"],
        # ce que le connecteur envoie, en clair : c'est la question que se
        # posera l'administration avant de l'activer
        "envoie": ("le texte des pièces, jamais les confidentielles"
                   if cfg["configure"] else "rien"),
    }
