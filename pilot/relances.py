"""Les relances : ce qui reste dû, à qui, et depuis quand.

Un bureau d'ordre ne perd pas ses dossiers, il les laisse attendre. Deux
attentes se ressemblent et ne se traitent pas pareil :

  * une PIÈCE annoncée et jamais arrivée — c'est le correspondant qui doit
    quelque chose, et c'est à lui qu'on écrit ;
  * un DOSSIER qui n'a pas bougé depuis le délai — c'est le service qui doit
    quelque chose, et on ne s'écrit pas à soi-même.

Un seul module, deux natures, deux canaux. Les confondre produirait le pire
des deux : un courriel poli au ministère pour lui reprocher notre retard.

CE MODULE N'ENVOIE RIEN. Il prépare, il justifie, il chiffre. L'envoi est un
acte distinct, décidé par un agent et tracé à son nom. Ce n'est pas une
pudeur : une relance part au nom du service et engage sa parole ; un logiciel
qui écrit tout seul à un ministère finit par écrire à tort, et plus personne
ne lit ses lettres. On peut donc auditer ce module ligne à ligne sans
qu'aucun envoi n'y soit possible.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

# Le vocabulaire du bureau d'ordre, pas celui du logiciel.
NIVEAUX = {
    "premiere": ("première relance", "courtoise"),
    "seconde": ("seconde relance", "ferme"),
    "mise_en_demeure": ("dernier rappel", "formel"),
}

# Le seuil n'est pas une constante du logiciel : c'est une politique de
# service. Ces valeurs font fonctionner le pilote, pas trancher à sa place.
DELAIS_DEFAUT = {"premiere": 7, "seconde": 21, "mise_en_demeure": 45}

POLITESSE = {
    "courtoise": "Je vous prie d'agréer, Madame, Monsieur, l'expression de mes "
                 "salutations distinguées.",
    "ferme": "Je vous prie d'agréer, Madame, Monsieur, l'expression de mes "
             "salutations distinguées.",
    "formel": "Veuillez agréer, Madame, Monsieur, l'expression de mes "
              "salutations distinguées.",
}


def _pluriel(n: int, mot: str) -> str:
    return f"{n} {mot if n == 1 else mot + 's'}"


def _jours_depuis(horodatage, aujourdhui=None):
    """Jours écoulés, ou None si la date est illisible.

    On ne devine pas : une date impossible renvoie None et l'appelant doit
    décider quoi faire d'un dossier sans âge mesurable. Rendre 0 ferait
    passer un dossier inconnu pour un dossier tout frais.
    """
    if not horodatage:
        return None
    try:
        d = datetime.fromisoformat(str(horodatage).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None
    auj = aujourdhui or datetime.now(timezone.utc).date()
    return (auj - d.date()).days


def niveau_relance(jours, delais=None):
    """Quelle relance est due à ce nombre de jours d'attente.

    None ne veut pas dire « rien n'est en retard » : cela veut dire « ce n'est
    pas encore le moment d'écrire ». C'est la distinction du module entier —
    le fait (le dossier attend) et le geste (on relance).
    """
    if jours is None or jours < 0:
        return None
    d = dict(DELAIS_DEFAUT)
    d.update(delais or {})
    for cle in ("mise_en_demeure", "seconde", "premiere"):
        if jours >= d[cle]:
            return cle
    return None


# ─────────────────────────────────────────── ce qui est dû

def pieces_dues(conn, aujourdhui=None):
    """Les pièces annoncées et toujours absentes, prêtes à être réclamées.

    Ce ne sont pas tous les dossiers incomplets : seuls ceux dont l'agent a
    CONFIRMÉ le manque. Un dossier « à vérifier » n'a pas été tranché, et
    réclamer une pièce qu'on n'a pas vérifiée est exactement l'erreur que le
    contrôle à trois niveaux sert à éviter.

    Le correspondant vient du courriel d'origine : c'est lui qui a annoncé
    les pièces, c'est donc lui qu'on relance.
    """
    auj = aujourdhui or datetime.now(timezone.utc).date()
    lignes = []
    for r in conn.execute(
        """SELECT a.id, a.record_id, a.message_id, a.manquantes, a.constate_le,
                  a.traite_le, a.nb_relances, a.derniere_relance,
                  c.expediteur, c.sujet,
                  r.correspondent, r.reference, r.title, r.classification
             FROM pieces_annoncees a
             LEFT JOIN courriels c ON c.message_id = a.message_id
             LEFT JOIN records r ON r.id = a.record_id
            WHERE a.decision = 'confirmee'
            ORDER BY a.constate_le ASC"""
    ):
        d = dict(r)
        # la relance court depuis la DÉCISION : c'est le jour où le bureau
        # d'ordre a constaté le manque, pas le jour de la réception.
        depuis = d.get("traite_le") or d.get("constate_le")
        d["jours"] = _jours_depuis(depuis, auj)
        d["destinataire"] = (d.get("expediteur") or "").strip()
        try:
            d["manquantes"] = json.loads(d.get("manquantes") or "[]")
        except ValueError:
            d["manquantes"] = []
        d["niveau"] = niveau_relance(d["jours"])
        d["due"] = d["niveau"] is not None and not d["manquantes"] == []
        d["deja"] = d.get("nb_relances") or 0
        lignes.append(d)
    return lignes


def dossiers_en_retard(conn, delais_type=None, aujourdhui=None):
    """Les dossiers qui attendent dans leur état, au-delà du délai du type.

    Ce n'est pas une réclamation au correspondant : la pièce est là, c'est
    le service qui n'a pas traité. On ne relance donc pas — on signale.
    """
    auj = aujourdhui or datetime.now(timezone.utc).date()
    sortie = []
    for r in conn.execute(
        """SELECT id, reference, title, doc_type, status, correspondent,
                  entree_etat_le, classification
             FROM records
            WHERE deleted = 0 AND status NOT IN ('archive', 'signe', 'rejete')
            ORDER BY entree_etat_le ASC"""
    ):
        d = dict(r)
        d["jours"] = _jours_depuis(d.get("entree_etat_le"), auj)
        limite = (delais_type or {}).get(d.get("doc_type")) or \
            (delais_type or {}).get("_defaut") or 15
        d["limite"] = limite
        if d["jours"] is None:
            d["etat"] = "inconnu"
        elif d["jours"] >= limite:
            d["etat"] = "depasse"
            d["de_passage"] = d["jours"] - limite
        else:
            d["etat"] = "a_jour"
            d["restant"] = limite - d["jours"]
        if d["etat"] == "depasse":
            sortie.append(d)
    return sortie


# ─────────────────────────────────────────── la lettre

def rediger(dossier, niveau, corps_origine=""):
    """Compose la relance. Texte brut : ni HTML, ni image, ni pixel de suivi.

    Ce qu'elle dit, dans l'ordre où un agent le dirait : de quoi on parle,
    ce qui manque nommé pièce par pièce, ce qu'on demande, et la politesse
    dont le ton dépend du niveau.

    Ce qu'elle ne fait pas : résumer le dossier, citer le corps du message
    d'origine (il peut contenir du confidentiel), ni menacer. Un « dernier
    rappel » administratif reste une lettre polie quand le service n'a pas
    de base légale pour autre chose — et le pilote n'en a pas.
    """
    if niveau not in NIVEAUX:
        raise ValueError(f"niveau de relance inconnu : {niveau}")
    libelle, ton = NIVEAUX[niveau]
    manquantes = dossier.get("manquantes") or []
    if not manquantes:
        raise ValueError("aucune pièce à réclamer : rien à écrire")
    dest = (dossier.get("destinataire") or "").strip()
    if not dest:
        raise ValueError("destinataire inconnu : on n'invente pas une adresse")

    sujet_origine = (dossier.get("sujet") or dossier.get("title") or "").strip()
    prefixe = {"premiere": "Relance", "seconde": "Deuxième relance",
               "mise_en_demeure": "Dernier rappel"}[niveau]
    sujet = f"{prefixe} — {sujet_origine}" if sujet_origine else \
        f"{prefixe} — pièces manquantes"

    reference = dossier.get("reference") or ""
    jours = dossier.get("jours")

    lignes = ["Madame, Monsieur,", ""]
    lines_obj = [f"Objet : {sujet_origine}"]
    if reference:
        lines_obj.append(f"Référence du dossier : {reference}")
    lignes += lines_obj + [""]
    quand = (f"il y a {_pluriel(jours, 'jour')}" if jours and jours > 0 else "récemment")
    lignes.append(
        f"Le courriel que vous nous avez adressé {quand} annonçait des pièces "
        f"jointes. À sa réception, le bureau d'ordre a constaté l'absence de :")
    lignes.append("")
    for p in manquantes:
        lignes.append(f"   — {p}")
    # l'accord du pronom : une pièce se transmet, deux se transmettent. Une
    # relance administrative qui accorde mal fait douter du reste.
    if len(manquantes) == 1:
        demande = ["Nous vous serions reconnaissant de bien vouloir nous la "
                   "transmettre,",
                   "afin que l'instruction du dossier puisse se poursuivre."]
    else:
        demande = ["Nous vous serions reconnaissants de bien vouloir nous les "
                   "transmettre,",
                   "afin que l'instruction du dossier puisse se poursuivre."]
    lignes += [""] + demande + [""]
    if niveau == "mise_en_demeure":
        lignes += [
            "Sans ces pièces, le dossier ne peut pas être instruit. Nous vous",
            "remercions de nous indiquer, à défaut, si vous renoncez à votre "
            "demande.", "",
        ]
    lignes += [
        "Vous pouvez répondre directement à ce courriel en y joignant les "
        "pièces.", "",
        POLITESSE[ton], "",
        "Bureau d'ordre",
    ]
    corps = "\r\n".join(lignes) + "\r\n"
    return {"sujet": sujet, "corps": corps, "destinataire": dest,
            "niveau": niveau, "ton": ton, "libelle": libelle,
            "manquantes": list(manquantes), "jours": jours,
            "reference": reference}


# ─────────────────────────────────────────── l'historique

def relances_faites(conn, limite=200):
    """Les relances déjà parties, avec leur auteur.

    On ne relance pas dans le vide : savoir qu'on a déjà écrit deux fois
    change ce qu'on écrit la troisième. C'est aussi la seule mesure de
    l'utilité du mécanisme — une relance qui n'obtient jamais de réponse doit
    faire changer autre chose que le ton de la suivante.
    """
    return [dict(r) for r in conn.execute(
        """SELECT id, annonce_id, record_id, destinataire, sujet, niveau,
                  envoyee_le, envoyee_par, etat, motif
             FROM relances ORDER BY envoyee_le DESC LIMIT ?""", (limite,))]


def etat(conn):
    """Les compteurs de l'écran : ce qui est dû, ce qui est parti."""
    par = {}
    for r in conn.execute("SELECT niveau, COUNT(*) n FROM relances "
                          "GROUP BY niveau"):
        par[r["niveau"]] = r["n"]
    dues = pieces_dues(conn)
    # « dues » compte ce qui est RÉELLEMENT à relancer aujourd'hui. Une
    # première version comptait tous les manques confirmés : l'écran
    # annonçait alors « 1 dossier à relancer » et n'affichait aucune ligne,
    # parce que le dossier était trop récent pour être relancé. Un compteur
    # qui ne correspond à aucune ligne est pire qu'absent.
    return {"dues": sum(1 for d in dues if d["due"]),
            "en_attente": sum(1 for d in dues if not d["due"]),
            "sans_adresse": sum(1 for d in dues if d["due"] and not d["destinataire"]),
            "envoyees": sum(par.values()),
            "par_niveau": par}
