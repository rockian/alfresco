#!/usr/bin/env python3
"""Le greffier : l'agent qui remplit les champs à la place de l'agent.

Le problème, dit simplement. Un bureau d'ordre reçoit un courrier, lit l'en-tête,
et retape dans la GED ce qu'il vient de lire : le numéro officiel, la date, le
correspondant, le montant. Trois minutes par pièce, deux cents pièces par mois,
soit une journée entière par mois passée à recopier ce qui est déjà écrit sur le
document — et des fautes de frappe qui rendent la recherche inopérante.

Ce module lit ce que l'OCR a extrait, en tire des propositions, et **ne décide
jamais**. Chaque proposition porte la ligne qui la justifie : l'agent voit
« Date : 4 novembre 2026 — tirée de : *Libreville, le 4 novembre 2026* », et
accepte ou corrige d'un clic. Une proposition qu'on ne peut pas vérifier ne vaut
pas mieux qu'une saisie au hasard.

Trois principes :

1. **Aucune invention.** Si le texte ne contient pas de montant, le module ne
   propose pas de montant. Il propose moins, pas faux. Un champ vide se remplit
   plus vite qu'une erreur ne se corrige.

2. **Chaque proposition est justifiée et notée.** Un motif d'affaire en tête de
   page n'a pas la même valeur qu'un numéro d'article perdu au milieu d'un
   paragraphe. Le score est celui de la confiance dans la RÈGLE, jamais une
   probabilité inventée.

3. **Le calcul reste vérifiable.** Ce ne sont pas des probabilités : ce sont des
   expressions rationnelles, des tables d'alias, des heuristiques qu'un agent
   peut lire et contester. Quand le greffier se trompe, on sait mortifier la
   règle ; on ne peut pas « réentraîner » quelque chose qui n'apprend rien.

Ce que ce module ne fait pas : comprendre. Il ne résume pas une lettre, ne
qualifie pas une demande, ne devine pas une intention. C'est le rôle du
connecteur distant optionnel (`llm.py`), et c'est pour cela qu'il est séparé.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date

# ─────────────────────────────────────────── outillage

MOIS = {
    "janvier": 1, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6,
    "juillet": 7, "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11,
    "decembre": 12,
}
JOURS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")


def _plat(t: str) -> str:
    """Sans accents ni casse, pour comparer des mots sans se blesser."""
    nfkd = unicodedata.normalize("NFKD", t or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def _plat_chiffres(t: str) -> str:
    """Comme `_plat`, mais en corrigeant la confusion O/0 de l'OCR.

    Tesseract lit « 2026 » en « 2O26 » dès que la police est un peu fine, et
    c'est une des erreurs les plus fréquentes sur un scan administratif. On
    corrige uniquement à l'intérieur d'un groupe de chiffres : corriger tous
    les O du document transformerait « OGOUOUE » en « 0G0U0UE ».
    """
    plat = _plat(t)
    return re.sub(r"(?<=[\d/.-])[oO](?=[\d/.-])|(?<=\d)[oO](?=\d)",
                  "0", plat)


def _ligne_de(texte: str, position: int, marge: int = 60) -> str:
    """La ligne du document qui contient la position — c'est la preuve montrée.

    On ne renvoie pas « vers le début » : on renvoie la ligne exacte, rognée
    autour de la trouvaille. Un extrait de 400 caractères autour du numéro
    n'aide pas à vérifier ; la ligne, oui.
    """
    debut = max(0, texte.rfind("\n", 0, position) + 1)
    fin = texte.find("\n", position)
    if fin < 0:
        fin = len(texte)
    ligne = " ".join(texte[debut:fin].split())
    if len(ligne) <= marge * 2:
        return ligne
    centre = position - debut
    a = max(0, centre - marge)
    return "…" + ligne[a:a + 2 * marge].strip() + "…"


class Proposition:
    """Un champ proposé, avec sa preuve. Rien n'est appliqué sans accord."""

    __slots__ = ("champ", "valeur", "confiance", "source", "regle")

    def __init__(self, champ: str, valeur, confiance: float, source: str, regle: str):
        self.champ = champ
        self.valeur = valeur
        self.confiance = confiance      # 0..1, confiance dans la règle
        self.source = source            # la ligne qui justifie
        self.regle = regle              # le nom de la règle, pour contester

    def comme_dict(self) -> dict:
        return {"champ": self.champ, "valeur": self.valeur,
                "confiance": round(self.confiance, 2),
                "source": self.source, "regle": self.regle}

    def __repr__(self):
        return f"<{self.champ}={self.valeur!r} {self.confiance:.2f}>"


# ─────────────────────────────────────────── extraction

# Un numéro officiel ressemble à « n° 0432/2026/SGG », « N° 089/ANINF/2026 »,
# « 2026-118 », « Décision n° 007/ANINF/2026 ». On exige un séparateur et au
# moins un groupe qui ressemble à une année ou à un service : sans cela, on
# ramasse tous les numéros de rue et de téléphone.
_NUMERO = re.compile(
    r"(?:n[°o]\s*|numero\s+|reference\s+)([A-Z0-9][A-Z0-9./-]{2,40})", re.I)
_NUMERO_NU = re.compile(
    r"\b(\d{4}[-/][A-Z]{2,6}[-/]\d{1,6}|\d{1,4}\s*/\s*(?:19|20)\d{2}\s*/\s*[A-Z]{2,8})\b",
    re.I)

# « Libreville, le 4 novembre 2026 », « le 04/11/2026 », « 2026-11-04 »
_DATE_LONGUE = re.compile(
    r"\b(\d{1,2})\s+(janvier|fevrier|février|mars|avril|mai|juin|juillet|aout|août|"
    r"septembre|octobre|novembre|decembre|décembre)\s+((?:19|20)\d{2})\b", re.I)
_DATE_NUM = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-]((?:19|20)\d{2})\b")
_DATE_ISO = re.compile(r"\b((?:19|20)\d{2})-(\d{2})-(\d{2})\b")

# Un montant : « 12 500 000 FCFA », « 1.250.000 F CFA », « 45 000 € »
_MONTANT = re.compile(
    r"\b((?:\d{1,3}(?:[ .]\d{3})+|\d{3,})(?:,\d{2})?)\s*(FCFA|F\s?CFA|XAF|F|EUR|€|USD|\$)\b",
    re.I)

# Les formes qu'un correspondant prend dans un courrier administratif
_EMETTEUR = re.compile(
    r"^(?:de|expediteur|emetteur|sender)\s*:?\s*(.+)$", re.I | re.M)
_VOUS = re.compile(r"^(?:le|la)\s+(?:directeur|directrice|president|presidente|"
                   r"ministre|secretaire general)\b", re.I | re.M)

# Mots qui trahissent le type de pièce, dans l'ordre de spécificité : un
# document qui dit « facture » ne devient pas « courrier » parce qu'il dit
# aussi « objet ».
SIGNATURE_TYPE = [
    ("facture", ("facture", "avis de paiement", "appel de fonds", "note d'honoraires")),
    ("marche", ("marche public", "appel d'offres", "attribution du marche",
                "cahier des charges")),
    ("contrat", ("contrat", "convention", "protocole d'accord")),
    ("decision", ("decision n", "arrete", "arrete n")),
    ("circulaire", ("circulaire",)),
    ("note", ("note de service", "note interne", "note a l'attention")),
    ("personnel", ("bulletin de paie", "attestation de travail", "contrat de travail",
                   "conge")),
    ("courrier", ("demande", "requete", "solicitation", "reclamation")),
]


def type_de_piece(texte: str) -> Proposition | None:
    """Le type de pièce, d'après les mots du document.

    On balaie dans l'ordre de spécificité : « facture » avant « demande »,
    parce qu'une facture contient presque toujours « demande de règlement ».
    """
    plat = _plat(texte[:6000])
    for code, mots in SIGNATURE_TYPE:
        for mot in mots:
            i = plat.find(mot)
            if i >= 0:
                # en tête de page, le mot qualifie la pièce ; au milieu d'un
                # paragraphe, il peut n'être qu'une allusion
                confiance = 0.9 if i < 400 else 0.6
                # « courrier » ne s'appuie que sur des mots faibles : c'est
                # le type par défaut, pas une lecture. Le dire.
                if code == "courrier":
                    confiance = min(confiance, 0.5)
                return Proposition("doc_type", code, confiance,
                                   _ligne_de(texte, i), f"motif « {mot} »")
    return None


def numero_officiel(texte: str) -> Proposition | None:
    """La référence portée par la pièce (elle, pas la nôtre)."""
    for motif, confiance, regle in (
            (_NUMERO, 0.85, "n° / référence"), (_NUMERO_NU, 0.7, "numéro nu")):
        m = motif.search(_plat_chiffres(texte))
        if m:
            valeur = (m.group(1) if m.lastindex else m.group(0)).strip(" .,;:")
            # la référence s'imprime en capitales : c'est ainsi qu'elle
            # figure sur le document, et c'est ainsi qu'on la cherchera
            valeur = valeur.upper()
            if not valeur or len(valeur) < 3:
                continue
            return Proposition("reference_officielle", valeur, confiance,
                               _ligne_de(texte, m.start()), regle)
    return None


def _date_valide(annee, mois, jour) -> str | None:
    try:
        return date(int(annee), int(mois), int(jour)).isoformat()
    except ValueError:
        return None


def date_de_piece(texte: str) -> Proposition | None:
    """La date du document, en ISO.

    On ne prend pas la date du jour ni une date de naissance : on cherche une
    date, et on vérifie qu'elle tombe dans une plage plausible. Une facture
    datée de 1876 est une erreur d'OCR, pas une archive.
    """
    aujourdhui = date.today()
    # on cherche sur la version corrigée : un « 2O26 » de scan vaut 2026
    lisible = _plat_chiffres(texte)
    for motif, regle, confiance in (
            (_DATE_LONGUE, "date en toutes lettres", 0.9),
            (_DATE_NUM, "date numérique", 0.75),
            (_DATE_ISO, "date ISO", 0.8)):
        for m in motif.finditer(lisible):
            if regle == "date en toutes lettres":
                jour, mois_nom, annee = m.group(1), _plat(m.group(2)), m.group(3)
                iso = _date_valide(annee, MOIS.get(mois_nom, 0), jour)
            elif regle == "date numérique":
                a, b, annee = m.group(1), m.group(2), m.group(3)
                # 04/11/2026 (j/m/a) est le format administratif français
                iso = _date_valide(annee, b, a) or _date_valide(annee, a, b)
            else:
                iso = _date_valide(m.group(1), m.group(2), m.group(3))
            if not iso:
                continue
            d = date.fromisoformat(iso)
            if d.year < 1950 or d > aujourdhui.replace(year=aujourdhui.year + 1):
                continue
            return Proposition("doc_date", iso, confiance,
                               _ligne_de(texte, m.start()), regle)
    return None


def montant(texte: str) -> Proposition | None:
    """Le montant, normalisé en nombre de francs.

    On ne renvoie pas « 12 500 000 FCFA » mais 12500000 : c'est ce qu'on peut
    comparer, additionner et vérifier. La devise est retenue à part.
    """
    trouves = []
    for m in _MONTANT.finditer(texte):
        brut, devise = m.group(1), _plat(m.group(2))
        # « 2026 » dans « le 4 novembre 2026 » n'est pas un montant : on exige
        # soit un séparateur de milliers, soit au moins quatre chiffres
        chiffres = re.sub(r"[ .]", "", brut).replace(",", ".")
        if "." not in chiffres and len(chiffres) < 4:
            continue
        try:
            valeur = float(chiffres)
        except ValueError:
            continue
        if valeur < 100:                 # un prix de timbre n'est pas un montant de pièce
            continue
        ligne = _ligne_de(texte, m.start()).lower()
        # « total », « net à payer », « montant de la caution » : le chiffre
        # qui compte, c'est celui que le document désigne comme tel. Prendre
        # le plus grand nombre est un raccourci qui se trompe sur une facture
        # détaillée (la TVA y figure à part, le total la comprend).
        marque = 2 if re.search(r"total|net a payer|a payer|montant de", ligne) else 1
        if re.search(r"tva|remise|acompte|deja regle|caution", ligne) and \
                not re.search(r"total|montant de", ligne):
            marque = 0
        trouves.append((marque, valeur, devise, m))
    if not trouves:
        return None
    # le meilleur marqueur d'abord, le plus grand montant en cas d'égalité
    trouves.sort(key=lambda x: (-x[0], -x[1]))
    marque, valeur, devise, m = trouves[0]
    # plusieurs montants concurrents = la lecture est moins sûre, et on le dit
    confiance = 0.85 if len(trouves) == 1 else (0.8 if marque == 2 else 0.55)
    return Proposition("montant", int(valeur) if valeur == int(valeur) else valeur,
                       confiance, _ligne_de(texte, m.start()),
                       f"montant en {devise.upper()}" +
                       (" (désigné comme total)" if marque == 2 else
                        " (plusieurs montants dans la pièce)" if len(trouves) > 1 else ""))


def correspondant(texte: str, nom_expediteur: str = "") -> Proposition | None:
    """Qui écrit : l'en-tête du courriel s'il existe, sinon l'en-tête du document."""
    if nom_expediteur:
        return Proposition("correspondent", nom_expediteur.strip(), 0.95,
                           f"expéditeur du courriel : {nom_expediteur}",
                           "en-tête du message")
    # une adresse électronique n'est pas un nom de correspondant : on la
    # garde telle quelle, mais on le dit, parce qu'elle ne s'imprime pas
    m = _EMETTEUR.search(texte[:1500])
    if m and len(m.group(1).strip()) > 2:
        valeur = m.group(1).strip()[:120]
        nomme = "@" not in valeur
        return Proposition("correspondent", valeur, 0.75 if nomme else 0.5,
                           _ligne_de(texte, m.start()),
                           "ligne « De : »" + ("" if nomme else " (adresse, pas un nom)"))
    # le premier bloc non vide d'un courrier administratif est l'en-tête de
    # l'émetteur : « RÉPUBLIQUE GABONAISE », « MINISTÈRE DE… ». C'est une
    # indication, pas une lecture sûre — d'où la confiance basse.
    for ligne in texte[:1200].splitlines():
        t = " ".join(ligne.split())
        if len(t) < 6 or any(c.isdigit() for c in t):
            continue
        if _plat(t).startswith(("republique", "ministere", "direction", "commune",
                                "province", "departement", "agence", "office")):
            return Proposition("correspondent", t[:120], 0.55, t,
                               "en-tête de l'émetteur")
    m = _VOUS.search(_plat(texte[:1200]))
    if m:
        ligne = texte.splitlines()[0] if texte.splitlines() else ""
        return Proposition("correspondent", ligne.strip()[:120], 0.4,
                           ligne.strip(), "formule d'appel")
    return None


# ─────────────────────────────────────────── doublons et dossiers

def empreinte_contenu(texte: str) -> str:
    """Une empreinte du contenu qui résiste à l'OCR : espaces, casse, accents.

    Deux scans du même courrier ne donnent pas le même octet, mais donnent le
    même texte à quelques caractères près. On compare donc des mots, pas des
    fichiers : c'est ce qui attrape le doublon qu'un SHA-256 laisse passer.
    """
    import hashlib
    mots = re.findall(r"[a-z0-9]{3,}", _plat(texte))[:400]
    return hashlib.sha256(" ".join(mots).encode()).hexdigest()[:32]


# ─────────────────────────────────────────── l'agent

CHAMPS_GERES = ("doc_type", "reference_officielle", "doc_date", "montant",
                "correspondent")
# les champs que l'on peut réellement écrire sur la fiche : `reference` reste
# la nôtre (numérotation du bureau d'ordre), `reference_officielle` est celle
# que la pièce porte. Les confondre ferait perdre la traçabilité des deux.
CHAMPS_APPLICABLES = ("doc_type", "reference_officielle", "doc_date", "montant",
                      "correspondent")


def examiner(texte: str, nom_expediteur: str = "", types_connus=None) -> dict:
    """Toutes les propositions pour une pièce, et rien de plus.

    `types_connus` sont les codes de la taxonomie réelle : proposer « facture »
    à une administration qui a désactivé ce type serait une proposition
    inapplicable. On ne propose que ce qui peut être accepté.
    """
    texte = texte or ""
    propositions = []
    for p in (type_de_piece(texte), numero_officiel(texte),
              date_de_piece(texte), montant(texte),
              correspondant(texte, nom_expediteur)):
        if p is None:
            continue
        if p.champ == "doc_type" and types_connus and p.valeur not in types_connus:
            continue
        propositions.append(p)
    return {
        "propositions": [p.comme_dict() for p in propositions],
        "empreinte": empreinte_contenu(texte),
        "caracteres": len(texte),
        # ce que le greffier n'a pas su lire : l'agent doit le savoir, sinon
        # il croira que la pièce ne contient rien
        "manquants": [c for c in CHAMPS_GERES
                      if not any(p.champ == c for p in propositions)],
    }


def etat() -> dict:
    """Le greffier, tel qu'il se présente à l'écran.

    « local » est la seule valeur par défaut : aucune donnée ne quitte le
    serveur sans un acte explicite d'administration.
    """
    return {"moteur": "local", "distant": False,
            "regles": ["type", "numéro officiel", "date", "montant", "correspondant"],
            "principe": "propose, ne décide pas"}
