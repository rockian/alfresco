#!/usr/bin/env python3
"""Les échéances : ce qui est en retard, et sur quoi commencer.

Le problème, dit simplement. Un bureau d'ordre ne perd pas ses courriers : il
les laisse attendre. Une demande d'agrément arrive, elle est enregistrée, elle
entre dans un circuit — et trois semaines plus tard personne ne sait plus
qu'elle attend une réponse depuis trois semaines. Ce n'est pas une défaillance
du logiciel, c'est une absence de mesure : la fiche dit « en traitement », elle
ne dit pas « depuis 47 jours ».

Deux choses, donc, et elles n'ont pas la même nature :

1. **Le contrôle** est un fait. Une pièce est en retard, pas en retard : le
   délai est dépassé, la date en témoigne, et l'agent ne peut pas contester.
2. **La priorité** est un jugement. Deux pièces également en retard ne pèsent
   pas pareil selon qui écrit, ce qu'on demande et ce qui est en jeu. Une
   priorité qui prétendrait être un fait serait une Priorité qui dirait ce
   qu'il faut faire à la place du chef de service.

Le module rend les deux séparément, et c'est délibéré : le retard se prouve, la
priorité se discute. Un tableau qui mélange les deux fait perdre du temps à
corriger des scores au lieu de traiter des dossiers.

Ce que le module ne fait pas : il ne fixe pas les délais. Ceux-ci dépendent du
pays, du ministère, du type de pièce — et parfois d'un texte réglementaire que
personne n'a relu depuis dix ans. Ils sont donc **réglés par l'administration**,
avec des valeurs de départ plausibles, modifiables, et tracées quand elles
changent : un délai qu'on raccourcit de trente à quinze jours n'est pas un
détail, c'est une décision, et six mois plus tard on doit pouvoir dire qui l'a
prise et quand.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

# ─────────────────────────────────────────── délais par défaut

# Ce sont des valeurs de DÉPART, pas une règle de droit. Elles traduisent une
# pratique administrative courante : une demande d'information se traite vite,
# un marché demande une instruction. L'administration les remplace par les
# siennes dans l'écran de réglage — et c'est elle qui répond de son choix.
DELAIS_DEFAUT = [
    # code type        jours  pourquoi ce chiffre
    ("courrier",        15, "demande ou information à traiter"),
    ("courrier_dep",     7, "un départ qui traîne se voit de l'extérieur"),
    ("note",             7, "une note de service est une instruction à relayer"),
    ("circulaire",      15, "à diffuser aux services concernés"),
    ("decision",        21, "acte à instruire, souvent avec avis juridique"),
    ("facture",         30, "délai de paiement usuel, au-delà il y a intérêt de retard"),
    ("marche",          45, "instruction lourde, commission, publicité"),
    ("contrat",         30, "relecture et signature"),
    ("personnel",       15, "actes individuels, délais souvent réglementaires"),
    ("autre",           30, "à défaut de mieux : un mois"),
]

# L'étape où la pièce attend quelqu'un. Ce ne sont pas les mêmes personnes :
# le parapheur attend un viseur, le circuit attend un rédacteur.
ATTENTES = {
    "recu":          "l'enregistrement ou la répartition",
    "en_traitement": "l'instruction du dossier",
    "vise":          "la signature",
    "signe":         "l'archivage et la diffusion",
}

# Une pièce sortie du circuit ne peut pas être « en retard » : elle est
# terminée ou rejetée. Confondre les deux ferait crier au retard sur des
# dossiers clos, et un tableau qui crie à tort n'est plus lu.
TERMINAUX = ("archive", "rejete")


# ─────────────────────────────────────────── calcul

def _jour(valeur: str | None) -> date | None:
    """Lit une date ISO (avec ou sans heure) sans jamais lever."""
    if not valeur:
        return None
    try:
        return datetime.fromisoformat(str(valeur).replace("Z", "+00:00")).date()
    except (ValueError, TypeError):
        return None


def retard(entree_le: str | None, delai_jours: int, aujourdhui: date | None = None,
           termine: bool = False) -> dict:
    """Combien de jours une pièce a passé dans son état, et si c'est trop.

    `entree_le` est l'entrée DANS L'ÉTAT COURANT, pas la création de la fiche :
    une pièce qui a attendu trois semaines à l'enregistrement puis est passée
    en instruction n'a pas un mois de retard, elle a quinze jours à son étape.
    C'est l'erreur qui rend les tableaux de bord inutiles — tout est rouge, donc
    rien ne l'est.
    """
    maintenant = aujourdhui or date.today()
    debut = _jour(entree_le)
    if debut is None:
        # sans date, on ne dit pas « à l'heure » : on dit qu'on ne sait pas.
        # Un silence ne doit jamais passer pour une bonne nouvelle.
        return {"connu": False, "jours": None, "delai": delai_jours,
                "etat": "inconnu",
                "motif": "date d'entrée dans l'état non enregistrée"}
    jours = (maintenant - debut).days
    if termine:
        return {"connu": True, "jours": jours, "delai": delai_jours,
                "etat": "termine", "reste": None,
                "motif": "pièce sortie du circuit"}
    reste = delai_jours - jours
    if jours > delai_jours:
        etat = "depasse"
    elif reste <= max(1, delai_jours // 5):
        # les cinq derniers jours : c'est le moment où l'on peut encore agir
        etat = "imminent"
    else:
        etat = "a_jour"
    return {"connu": True, "jours": jours, "delai": delai_jours,
            "reste": reste, "etat": etat, "motif": ""}


def controle(conn, aujourdhui: date | None = None) -> dict:
    """Le retard, tel qu'il se constate — sans jugement.

    On renvoie trois listes distinctes plutôt qu'un compteur global :
    « combien en retard » ne dit rien, alors que « ces deux pièces-là, depuis
    ces dates-là » se traite.
    """
    delais = delais_par_type(conn)
    maintenant = aujourdhui or date.today()
    depassees, imminentes, inconnues = [], [], []
    for r in conn.execute(
            """SELECT id, reference, title, doc_type, status, classification,
                      correspondent, owner, entree_etat_le, updated_at
                 FROM records WHERE deleted=0
                ORDER BY entree_etat_le IS NULL, entree_etat_le ASC"""):
        d = dict(r)
        type_piece = d["doc_type"] or "courrier"
        limite = delais.get(type_piece, delais.get("autre", 30))
        info = retard(d["entree_etat_le"], limite, maintenant,
                      termine=d["status"] in TERMINAUX)
        if not info["connu"]:
            inconnues.append({**d, "controle": info})
            continue
        if info["etat"] == "termine":
            continue
        ligne = {**d, "controle": info, "attente": ATTENTES.get(d["status"], "")}
        if info["etat"] == "depasse":
            depassees.append(ligne)
        elif info["etat"] == "imminent":
            imminentes.append(ligne)
    # le plus en retard d'abord : c'est celui qu'on règle en premier
    depassees.sort(key=lambda x: -(x["controle"]["jours"] - x["controle"]["delai"]))
    imminentes.sort(key=lambda x: x["controle"]["reste"])
    return {
        "depassees": depassees,
        "imminentes": imminentes,
        "inconnues": inconnues,
        "aujourdhui": maintenant.isoformat(),
        "delais": delais,
    }


# ─────────────────────────────────────────── priorité

# Ce qui pèse dans l'ordre du traitement. On nomme les facteurs, parce qu'une
# priorité qu'on ne peut pas discuter est une boîte noire — et une boîte noire,
# on finit par la contourner.
POIDS_CLASSIFICATION = {"confidentiel": 40, "interne": 22, "public": 8}

# Un courrier d'État-major ou d'une autorité ne se traite pas comme une
# demande de renseignement : ce n'est pas une question de valeur, c'est une
# question de délai de réponse imposé par la hiérarchie.
FONCTION_EXPEDITEUR = [
    ("cabinet", 25), ("presidence", 25), ("primature", 25),
    ("ministere", 15), ("ambassade", 12), ("union europeenne", 12),
    ("controle", 20), ("cour des comptes", 20), ("inspection", 18),
]

# Un mot qui annonce un engagement de l'État, une somme, une mise en demeure :
# le dossier n'est pas plus important, il est plus urgent à ne pas laisser filer.
MOTS_URGENTS = [
    ("mise en demeure", 20), ("contentieux", 20), ("litige", 15),
    ("recours", 15), ("mise en cause", 12), ("echeance", 12),
    ("imperatif", 10), ("urgent", 10), ("saisine", 10),
    ("reponse attendue", 8), ("sous huitaine", 12),
]


def facteurs_priorite(d: dict, delais: dict | None = None,
                      aujourdhui: date | None = None) -> list[dict]:
    """Chaque facteur avec son poids et sa raison, pour que le score s'explique.

    On ne renvoie pas un nombre : on renvoie la liste de ce qui le compose. Un
    chef de service qui n'est pas d'accord corrige un facteur, il ne jette pas
    le tableau — c'est la différence entre un outil et un oracle.
    """
    maintenant = aujourdhui or date.today()
    delais = delais or {}
    faits = []

    cls = d.get("classification") or "interne"
    poids = POIDS_CLASSIFICATION.get(cls, 15)
    faits.append({"facteur": "classification", "valeur": cls, "poids": poids,
                  "motif": f"pièce « {cls} », cloisonnée"
                           if cls != "public" else "pièce publique"})

    type_piece = d.get("doc_type") or "courrier"
    limite = delais.get(type_piece, delais.get("autre", 30))
    info = retard(d.get("entree_etat_le"), limite, maintenant)
    if info["connu"] and info["etat"] == "depasse":
        # le retard se pèse par ce qu'il a de trop, plafonné : une pièce
        # oubliée trois ans ne doit pas écraser tout le reste du tableau
        exces = info["jours"] - limite
        poids = min(40, exces // 2)
        motif = f"{exces} jour(s) au-delà du délai de {limite}"
        if poids == 0:
            # un jour de trop sur une pièce publique vaut zéro point. Sans le
            # dire, l'écran affiche « en retard » et « routine » côte à côte,
            # et l'agent croit à un bug au lieu d'y voir un arbitrage.
            motif += " — trop peu pour changer l'ordre de la file"
        faits.append({"facteur": "retard", "valeur": exces, "poids": poids,
                      "motif": motif})
    elif info["connu"]:
        faits.append({"facteur": "retard", "valeur": 0, "poids": 0,
                      "motif": f"dans les délais ({info['jours']}/{limite} j)"})

    # jours restants : ce qui va basculer aujourd'hui demande un geste
    if info["connu"] and info["reste"] is not None and 0 <= info["reste"] <= 3:
        faits.append({"facteur": "echeance_proche", "valeur": info["reste"],
                      "poids": 10, "motif": f"échéance dans {info['reste']} jour(s)"})

    # qui écrit : le titre de l'expéditeur, quand la pièce le porte
    texte = " ".join(str(d.get(k) or "") for k in
                     ("correspondent", "title", "body")).lower()
    for motif, poids in FONCTION_EXPEDITEUR:
        if motif in texte:
            faits.append({"facteur": "expediteur", "valeur": motif, "poids": poids,
                          "motif": f"pièce d'une autorité ({motif})"})
            break

    # ce que la pièce annonce engager
    for motif, poids in MOTS_URGENTS:
        if motif in texte:
            faits.append({"facteur": "enjeu", "valeur": motif, "poids": poids,
                          "motif": f"le texte évoque « {motif} »"})
            break

    # une pièce que l'OCR n'a pas lue, ou dont les champs sont vides, ne peut
    # pas être qualifiée : on le signale plutôt que de lui donner une note
    if not (d.get("body") or "").strip():
        faits.append({"facteur": "incomplet", "valeur": True, "poids": 0,
                      "motif": "texte non lu : à qualifier à la main"})
    return faits


def priorite(d: dict, delais: dict | None = None,
             aujourdhui: date | None = None) -> dict:
    """Le score, sa bande, et surtout les facteurs qui le composent."""
    faits = facteurs_priorite(d, delais, aujourdhui)
    score = sum(f["poids"] for f in faits)
    bande = "haute" if score >= 60 else ("moyenne" if score >= 30 else "routine")
    return {"score": score, "bande": bande, "facteurs": faits}


def a_traiter(conn, limite: int = 20, aujourdhui: date | None = None) -> dict:
    """La file de travail : les pièces ouvertes, la plus pressante en tête.

    On ne renvoie pas QUE les pièces en retard. Une file qui ne contient que
    des problèmes appris à trier par retard ne sert à rien quand tout va bien —
    et l'agent revient au classeur. On renvoie tout ce qui attend quelqu'un,
    trié : le retard remonte en haut, le reste suit.
    """
    delais = delais_par_type(conn)
    maintenant = aujourdhui or date.today()
    lignes = []
    for r in conn.execute(
            """SELECT id, reference, title, doc_type, status, classification,
                      correspondent, owner, entree_etat_le,
                      reference_officielle, doc_date, montant
                 FROM records WHERE deleted=0"""):
        d = dict(r)
        if d["status"] in TERMINAUX:
            continue
        type_piece = d["doc_type"] or "courrier"
        p = priorite(d, delais, maintenant)
        limite_j = delais.get(type_piece, delais.get("autre", 30))
        c = retard(d["entree_etat_le"], limite_j, maintenant)
        lignes.append({
            "id": d["id"], "reference": d["reference"], "title": d["title"],
            "status": d["status"], "classification": d["classification"],
            "correspondent": d["correspondent"],
            "attente": ATTENTES.get(d["status"], ""),
            "priorite": p,
            "controle": c,
        })
    # Tri : la bande, puis le score décroissant, puis l'ancienneté.
    #
    # On ne retrieve PAS par retard à l'intérieur d'une bande : le retard est
    # déjà un facteur du score. Le compter une seconde fois comme clé
    # secondaire l'applique deux fois, et écrase les autres jugements — une
    # pièce confidentielle en retard de 15 jours passait derrière une pièce
    # interne en retard de 26. Le score EST le jugement ; la bande n'en est
    # que la forme lisible. Trier par le score revient donc à respecter le
    # jugement, une seule fois.
    rang = {"haute": 0, "moyenne": 1, "routine": 2}
    lignes.sort(key=lambda x: (rang[x["priorite"]["bande"]],
                               -x["priorite"]["score"],
                               -(x["controle"].get("jours") or 0)))
    return {"file": lignes[:limite], "total": len(lignes),
            "maintenant": maintenant.isoformat(),
            "delais": delais}


# ─────────────────────────────────────────── les délais, réglés

def delais_par_type(conn) -> dict:
    """Les délais en vigueur, par type de pièce.

    Un type désactivé par l'administration garde son délai : une pièce déjà
    déposée sous ce type doit continuer d'être mesurée. Autrement, désactiver
    un type effacerait des retards — un raccourci pour ne plus voir le problème.
    """
    table = table_delais(conn)
    if table:
        return table
    return {code: j for code, j, _m in DELAIS_DEFAUT}


def table_delais(conn) -> dict:
    """Les délais tels qu'ils sont réglés en base — vide si rien n'est réglé."""
    try:
        rows = conn.execute("SELECT type_code, jours FROM delais").fetchall()
    except Exception:
        return {}
    return {r["type_code"]: r["jours"] for r in rows}


def enregistrer_delais(conn, reglages: dict, acteur: str, audit=None) -> dict:
    """Fixe les délais, et garde la trace de ce qui a changé.

    Un délai qui passe de trente à quinze jours fait apparaître d'un coup une
    dizaine de pièces « en retard ». Ce n'est pas un effet de bord, c'est la
    conséquence voulue d'une décision — à condition de savoir qu'elle a été
    prise, par qui, et sur quelles pièces. On renvoie donc le diff, et on
    l'écrit au journal.
    """
    avant = delais_par_type(conn)
    changes, refuses = [], []
    for code, valeur in (reglages or {}).items():
        try:
            jours = int(valeur)
        except (TypeError, ValueError):
            refuses.append({"type": code, "motif": "délai non entier"})
            continue
        # un délai de zéro jour rendrait toute pièce en retard à l'instant où
        # elle est déposée : ce n'est pas une sévérité, c'est une erreur
        if not 1 <= jours <= 365:
            refuses.append({"type": code, "motif": "hors de 1 à 365 jours"})
            continue
        if avant.get(code) == jours:
            continue
        conn.execute(
            """INSERT INTO delais(type_code, jours, modifie_le, modifie_par)
               VALUES (?,?,datetime('now'),?)
               ON CONFLICT(type_code) DO UPDATE SET
                 jours=excluded.jours, modifie_le=excluded.modifie_le,
                 modifie_par=excluded.modifie_par""",
            (code, jours, acteur))
        changes.append({"type": code, "avant": avant.get(code), "apres": jours})
    if changes:
        # l'effet d'un raccourcissement se mesure : on le dit dans le journal,
        # sinon la première explication demandée sera « pourquoi tout est
        # rouge depuis lundi ? »
        nouvel = delais_par_type(conn)
        ctrl = controle(conn)
        detail = ", ".join(f"{c['type']} {c['avant'] or '—'}→{c['apres']} j"
                           for c in changes)
        detail += f" — {len(ctrl['depassees'])} pièce(s) en retard après réglage"
        # `audit` vient de app.py : la chaîne de hachage n'est pas réécrite ici.
        # Deux implémentations d'une même chaîne, c'est une chaîne qui se rompt
        # au premier oubli.
        if audit is not None:
            audit(conn, None, "delais_reglage", acteur, detail)
        conn.commit()
        return {"changes": changes, "refuses": refuses,
                "en_retard_apres": len(ctrl["depassees"]),
                "delais": nouvel}
    return {"changes": [], "refuses": refuses,
            "en_retard_apres": len(controle(conn)["depassees"]),
            "delais": delais_par_type(conn)}


def etat(conn, aujourdhui: date | None = None) -> dict:
    """Ce que le tableau de bord affiche : le compte, et le pire cas."""
    c = controle(conn, aujourdhui)
    return {
        "en_retard": len(c["depassees"]),
        "echeance_proche": len(c["imminentes"]),
        "sans_date": len(c["inconnues"]),
        "delais": c["delais"],
        "attentes": ATTENTES,
    }
