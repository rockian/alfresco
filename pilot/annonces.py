#!/usr/bin/env python3
"""Les pièces annoncées : ce qui manque, et ce dont on n'est pas sûr.

Le problème, dit simplement. Un courrier arrive : « vous trouverez ci-joint la
demande, l'avis de la commission et le plan de financement ». Deux pièces sont
attachées. Personne ne le remarque — l'agent enregistre ce qu'il a reçu, le
dossier avance, et trois semaines plus tard l'instruction bloque parce que
l'avis de la commission n'a jamais été transmis. Personne ne sait si la pièce
n'a pas été envoyée ou si elle a été envoyée et perdue : on ne sait même pas
qu'elle manquait.

Le contrôle devrait être trivial : compter les pièces annoncées, compter les
pièces reçues, comparer. Il ne l'est pas, et c'est tout l'objet de ce module.

**Le piège** : une annonce se reconnaît mal par la forme du texte. « Veuillez
trouver ci-joint la demande, l'avis de la commission et le plan de
financement » désigne trois choses ; « le service vous remercie de votre
courrier » n'en désigne aucune, mais contient aussi une virgule et un « et ».
Une règle qui compte les virgules se trompe en permanence, et un contrôle qui
se trompe en permanence apprend à être ignoré — ce qui est pire que pas de
contrôle du tout, parce qu'on croit que quelque chose veille.

**La réponse** : trois niveaux de certitude, jamais confondus, et le doute
toujours du côté de l'agent.

1. **CERTAIN** — une énumération qui se réfère explicitement à la
   pièce jointe. « ci-joint : a, b et c ». « les pièces jointes suivantes :
   a ; b ». Le référent est explicite, l'énumération est délimitée. Là, on
   peut dire « il en manque une » sans se tromper souvent.
2. **PROBABLE** — une énumération de pièces dans une phrase qui parle
   d'envoi ou de transmission, sans référence formelle à la pièce jointe.
   « je vous adresse la demande, l'avis et le plan ». On le signale à
   l'agent, on ne l'enregistre pas comme manque.
3. **DOUTEUX** — une phrase qui parle de pièces, sans qu'on puisse compter.
   « les pièces habituelles ». On ne dit rien, mais on le range : l'agent qui
   cherchera pourquoi une pièce manque le trouvera dans la trace.

Un manque n'est **jamais** déduit du niveau douteux, et jamais déduit d'un
niveau certain si les pièces réellement reçues ne sont pas toutes nommées :
si l'agent a renommé « scan_001.pdf » en « demande d'agrément », la
comparaison des noms échouerait et on crierait à tort. C'est pourquoi le
contrôle compare **d'abord les noms**, puis, s'il ne peut pas conclure,
**le nombre** — et signale un doute plutôt qu'un manque.

Ce que le module ne fait pas : il ne lit pas l'objet du courriel comme une
annonce. « Demande d'agrément — pièce manquante » dans l'objet n'est pas une
liste. Une annonce doit être dans le corps.
"""
from __future__ import annotations

import re
import unicodedata

# ─────────────────────────────────────────── vocabulaire

# Ce qui montre qu'un texte PARLE de pièces jointes. Sans l'un de ces
# marqueurs, une énumération est une énumération de n'importe quoi —
# « le directeur, le chef de service et le secrétaire » n'est pas une liste de
# pièces, et confondre les deux rendrait le contrôle inutilisable.
MARQUEURS_PIECE = [
    r"pi[eè]ce[s]?\s+jointes?",
    r"pi[eè]ce[s]?\s+annex[eé]es?",
    r"ci[- ]joints?",
    r"ci[- ]apr[eè]s",
    r"vous\s+trouverez",
    r"vous\s+trouverez\s+ci",
    r"joints?\s+[àa]\s+la\s+pr[eé]sente",
    r"les\s+documents\s+suivants",
    r"les\s+pi[eè]ces\s+suivantes",
]

# Les formules qui évoquent des pièces sans permettre de les compter :
# « les pièces habituelles », « les documents d'usage ». Le contrôle doit le
# dire — sinon son silence se lit comme un quitus.
_MENTION_VAGUE = re.compile(
    r"pi[eè]ces?\s+(?:habituelles?|d'usage|requises?|demand[eé]es?)|"
    r"documents?\s+(?:habituels?|d'usage)", re.I)

# Ce qui montre qu'on ENVOIE quelque chose. Sert au niveau « probable » :
# sans référence formelle à la pièce jointe, on ne peut conclure tout seul.
MARQUEURS_ENVOI = [
    r"je\s+vous\s+(?:adresse|transmets|envoie|prie\s+de\s+trouver)",
    r"nous\s+vous\s+(?:adressons|transmettons|envoyons)",
    r"vous\s+prie\s+de\s+trouver",
    r"transmission\s+de",
    r"veuillez\s+trouver",
]

# Un nom de fichier ressemble à ça. Sert à rapprocher une annonce d'une pièce
# réellement reçue : « avis_commission.pdf » annonce « avis de la commission ».
_NOM_FICHIER = re.compile(r"\.(pdf|docx?|xlsx?|pptx?|odt|ods|png|jpe?g|tiff?|zip|txt|csv)$", re.I)

# Les mots qui ne désignent rien de précis et ne doivent pas servir à
# rapprocher deux libellés : « de », « la », « ci-joint »…
_VIDES = {"de", "la", "le", "les", "des", "du", "l", "d", "un", "une", "et",
          "ci", "joint", "jointe", "joints", "jointes", "piece", "pieces",
          "document", "documents", "fichier", "fichiers",
          "vous", "trouverez", "prie", "adresse", "transmets", "envoie",
          "ci-dessus", "ci-apres", "suivant", "suivante", "suivants",
          "suivantes", "mon", "ma", "mes", "notre", "nos", "votre", "vos",
          "a", "au", "aux", "en", "pour", "par", "sur", "sous", "avec"}

# Une puce d'énumération en début de ligne : « - la demande », « 1. l'avis »,
# « • le plan ». C'est la forme la plus fiable d'une liste de pièces.
_PUCE = re.compile(r"^\s*(?:[-–—•*·]|\d{1,2}[.)])\s*(.+)$")


def _plat(t: str) -> str:
    nfkd = unicodedata.normalize("NFKD", t or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def _mots_utiles(texte: str) -> set[str]:
    """Les mots qui portent du sens, pour rapprocher deux libellés."""
    mots = re.findall(r"[a-z0-9]{3,}", _plat(texte))
    return {m.rstrip("s") for m in mots} - {m.rstrip("s") for m in _VIDES}


def _segments(texte: str) -> list[str]:
    """Coupe une énumération en éléments, en gardant les groupes nominaux entiers.

    « la demande d'agrément, l'avis de la commission et le plan de financement »
    doit donner TROIS éléments, pas quatre. La difficulté est l'apostrophe et
    l'article : « l'avis de la commission » est un seul groupe, mais la virgule
    qui le suit ressemble à toutes les autres.

    La règle retenue est celle du français administratif : on coupe sur une
    virgule quand elle sépare deux désignations — c'est-à-dire quand ce qui
    suit commence par un article ou un déterminant (« la », « l' », « le »,
    « les », « un », « une », « des », « mon »…). Une virgule suivie d'un
    complément (« le plan de financement, signé par… ») ne coupe pas.
    C'est imparfait, et c'est pour cela que le niveau de certitude existe.
    """
    # les déterminants qui ouvrent une nouvelle désignation
    ouvrants = r"(?:la|le|les|l['’]|un|une|des|du|de la|mon|ma|mes|notre|nos|" \
               r"votre|vos|son|sa|ses|ce|cet|cette|ces)\b"
    # on protège d'abord les « et » internes aux noms (« comité et commission »)
    t = re.sub(r"(?:,\s+|\s+)(?:et|puis)\s+(?=" + ouvrants + r")", "\u0000", texte)
    t = re.sub(r";\s*(?=" + ouvrants + r")", "\u0000", t)
    # puis les virgules qui précèdent un déterminant
    t = re.sub(r",\s*(?=" + ouvrants + r")", "\u0000", t)
    parts = [p.strip(" .;,\u00a0") for p in t.split("\u0000")]
    return [p for p in parts if p]


# Les formules qui traînent en fin de phrase et ressemblent à des libellés
# quand on découpe mal : « je vous prie d'agréer », « cordialement ».
_POLITESSE = re.compile(
    r"^(?:je vous prie|nous vous prions|cordialement|bien [àa] vous|"
    r"sinc[èe]rement|salutations|vous remerciant|dans l'attente|"
    r"pour le (?:ministre|directeur)|le (?:directeur|ministre))\b", re.I)


def _nettoyer_libelle(s: str) -> str:
    """Enlève l'annonce du libellé : « les pièces jointes suivantes : a » → « a »."""
    s = re.sub(r"^.*?(?:ci[- ]joints?|pi[eè]ces?\s+(?:jointes?|annex[eé]es?|"
               r"suivantes?)|documents?\s+suivants?)\s*(?:suivantes?\s*)?[:：]?\s*",
               "", s, flags=re.I)
    s = re.sub(r"^(?:vous\s+trouverez|veuillez\s+trouver|je\s+vous\s+"
               r"(?:adresse|transmets|envoie)|nous\s+vous\s+(?:adressons|"
               r"transmettons|envoyons))\s*", "", s, flags=re.I)
    return s.strip(" .,:—–-•·").strip()


# ─────────────────────────────────────────── extraction d'annonces

class Annonce:
    """Une liste de pièces annoncées, avec son niveau de certitude."""

    __slots__ = ("libelles", "niveau", "source", "regle")

    def __init__(self, libelles: list[str], niveau: str, source: str, regle: str):
        self.libelles = libelles
        self.niveau = niveau        # certain | probable | douteux
        self.source = source        # la phrase exacte
        self.regle = regle          # la règle qui l'a reconnue

    def comme_dict(self) -> dict:
        return {"libelles": self.libelles, "niveau": self.niveau,
                "source": self.source, "regle": self.regle,
                "nombre": len(self.libelles)}


def _phrase_autour(texte: str, position: int, fin_max: int = 400) -> str:
    """La phrase qui contient la position, bornée.

    On s'arrête au point, au saut de ligne double, ou à la borne : une
    annonce tient en une phrase, et prendre le paragraphe entier quand le
    document n'est pas ponctué ramènerait le courrier complet.
    """
    debut = max(texte.rfind("\n\n", 0, position),
                texte.rfind(". ", 0, position),
                texte.rfind(".\n", 0, position))
    debut = 0 if debut < 0 else debut + 1
    fin = len(texte)
    for marque in ("\n\n", ". ", ".\n"):
        i = texte.find(marque, position)
        if i > 0:
            fin = min(fin, i + (2 if marque.startswith(".") else 0))
    fin = min(fin, debut + fin_max)
    return " ".join(texte[debut:fin].split())


def annonces(texte: str) -> list[Annonce]:
    """Toutes les annonces de pièces du texte, avec leur niveau.

    On préfère MANQUER une annonce que d'en inventer une : le silence est
    réparable (l'agent ouvre le dossier), un faux positif ne l'est pas (il
    apprend à ignorer l'alerte).
    """
    if not texte:
        return []
    trouvees = []
    plat = _plat(texte)

    # ── niveau 1 : une liste à puces après un marqueur de pièce jointe ──
    # C'est la forme la plus fiable : chaque ligne commence par un tiret ou
    # un numéro, et on sait exactement combien il y en a.
    lignes = texte.splitlines()
    for i, ligne in enumerate(lignes):
        puce = _PUCE.match(ligne)
        if not puce:
            continue
        # le marqueur doit précéder la liste de peu : dans les cinq lignes
        # au-dessus, ou être la ligne elle-même
        contexte = " ".join(lignes[max(0, i - 5):i + 1])
        if not any(re.search(m, _plat(contexte)) for m in MARQUEURS_PIECE):
            continue
        # on récolte les puces consécutives
        libelles = []
        j = i
        while j < len(lignes):
            p = _PUCE.match(lignes[j])
            if not p:
                # une ligne vide entre deux puces ne casse pas la liste
                if lignes[j].strip() == "" and j + 1 < len(lignes) and _PUCE.match(lignes[j + 1]):
                    j += 1
                    continue
                break
            texte_puce = _nettoyer_libelle(p.group(1))
            if texte_puce:
                libelles.append(texte_puce[:120])
            j += 1
        # une seule puce n'est pas une énumération : c'est une remarque
        if len(libelles) >= 2:
            trouvees.append(Annonce(
                libelles, "certain",
                " ".join(l.strip() for l in lignes[max(0, i - 2):j] if l.strip())[:400],
                "liste à puces après mention des pièces jointes"))
            break       # une liste suffit : c'est la meilleure preuve qu'on ait

    if trouvees:
        return trouvees

    # ── niveau 2 : une énumération en ligne, avec référent explicite ──
    for motif in MARQUEURS_PIECE:
        for m in re.finditer(motif, plat):
            phrase = _phrase_autour(texte, m.start())
            # l'index du marqueur dans la phrase n'est pas connu — la phrase
            # est une fenêtre autour de lui. On travaille donc sur la phrase
            # entière, débarrassée de son annonce par `_nettoyer_libelle`.
            corps = _nettoyer_libelle(phrase)
            segments = _segments(corps)
            if len(segments) < 2:
                continue
            # chaque segment doit ressembler à une désignation de pièce :
            # au moins un mot utile de trois lettres
            valides = [s for s in segments
                       if _mots_utiles(s) and not _POLITESSE.match(s)]
            if len(valides) < 2:
                continue
            # un segment qui contient un verbe conjugué n'est pas un libellé
            if any(re.search(r"\b(?:est|sont|sera|seront|doit|doivent|peut|"
                             r"peuvent|a|ont|reste|restent)\b", _plat(s))
                   for s in valides):
                continue
            trouvees.append(Annonce(
                [s[:120] for s in valides], "certain", phrase[:400],
                "énumération après une mention des pièces jointes"))
            break
        if trouvees:
            break

    if trouvees:
        return trouvees

    # ── niveau 3 : une énumération dans une phrase d'envoi, sans référent
    #    formel. On la signale comme « probable » : l'agent vérifie. ──
    for motif in MARQUEURS_ENVOI:
        for m in re.finditer(motif, plat):
            phrase = _phrase_autour(texte, m.start())
            corps = _nettoyer_libelle(phrase)
            segments = _segments(corps)
            valides = [s for s in segments if len(_mots_utiles(s)) >= 1]
            if len(valides) < 2:
                continue
            if any(re.search(r"\b(?:est|sont|sera|seront|doit|doivent)\b",
                             _plat(s)) for s in valides):
                continue
            trouvees.append(Annonce(
                [s[:120] for s in valides], "probable", phrase[:400],
                f"énumération après « {motif.replace(chr(92), '')} », sans "
                f"référence formelle à la pièce jointe"))
            break
        if trouvees:
            break

    # ── niveau 4 : on parle de pièces sans qu'on puisse compter ──
    if not trouvees:
        for motif in MARQUEURS_PIECE:
            m = re.search(motif, plat)
            if m:
                trouvees.append(Annonce(
                    [], "douteux",
                    _phrase_autour(texte, m.start())[:300],
                    "mention de pièces jointes sans énumération : rien à compter"))
                break
    return trouvees


# ─────────────────────────────────────────── confrontation au réel

def _ressemblance(libelle: str, nom_fichier: str) -> float:
    """À quel point un libellé annoncé ressemble au nom d'une pièce reçue.

    On ne compare pas les chaînes : « avis de la commission » et
    « AVIS_COMMISSION_2026.pdf » désignent la même chose. On compare les mots
    utiles, dans les deux sens possibles (le libellé peut être plus court ou
    plus long que le nom de fichier).
    """
    a = _mots_utiles(libelle)
    b = _mots_utiles(_NOM_FICHIER.sub("", nom_fichier).replace("_", " ").replace("-", " "))
    if not a or not b:
        return 0.0
    commun = a & b
    if not commun:
        return 0.0
    # un mot du libellé retrouvé dans le fichier pèse ; on exige qu'au moins
    # la moitié des mots du plus court des deux se retrouve
    return len(commun) / min(len(a), len(b))


# En dessous de ce seuil, on ne conclut pas que la pièce est présente : on
# préfère un doute à une affirmation. Calibré sur les cas du banc.
SEUIL_RESSEMBLANCE = 0.5


def confronter(annonce: Annonce, pieces: list[str]) -> dict:
    """Quelles pièces annoncées ne sont pas là, et avec quelle certitude.

    `pieces` sont les noms de fichier RÉELLEMENT enregistrés. On ne compare
    jamais à une liste vide sans le dire : un message sans pièce n'est pas un
    message dont des pièces manquent, c'est un message sans pièce — c'est un
    autre sujet (et l'ingestion le consigne déjà comme « reçu, sans suite »).
    """
    if annonce.niveau == "douteux":
        return {"niveau": "douteux", "annoncees": 0, "recues": len(pieces),
                "manquantes": [], "presentes": [], "motif": annonce.regle}

    if not pieces:
        # cas particulier, et il est fréquent : un message qui annonce des
        # pièces sans en porter aucune. C'est le manque le plus net, et le
        # plus grave — il n'y a rien à ouvrir.
        return {"niveau": annonce.niveau, "annoncees": len(annonce.libelles),
                "recues": 0, "manquantes": annonce.libelles,
                "presentes": [], "motif": "aucune pièce jointe reçue"}

    presentes, manquantes = [], []
    for libelle in annonce.libelles:
        meilleur = max((_ressemblance(libelle, p) for p in pieces), default=0.0)
        if meilleur >= SEUIL_RESSEMBLANCE:
            presentes.append({"libelle": libelle, "piece": _meilleure(libelle, pieces)})
        else:
            manquantes.append(libelle)

    # filet de sécurité : si TOUTES les annonces sont « manquantes » alors que
    # des pièces sont arrivées et qu'il y en a autant, c'est que le nom a
    # changé — on ne crie pas, on doute. C'est le cas « scan_001.pdf »,
    # « scan_002.pdf » : le bureau d'ordre a renommé à la main.
    if manquantes and len(manquantes) == len(annonce.libelles) and \
            len(pieces) >= len(annonce.libelles):
        return {"niveau": "douteux", "annoncees": len(annonce.libelles),
                "recues": len(pieces), "manquantes": [], "presentes": [],
                "motif": "autant de pièces que d'annonces, mais les noms ne se "
                         "correspondent pas : renommage probable"}

    return {"niveau": annonce.niveau, "annoncees": len(annonce.libelles),
            "recues": len(pieces),
            "manquantes": manquantes, "presentes": presentes,
            "motif": "" if not manquantes else
                     f"{len(manquantes)} pièce(s) annoncée(s) non retrouvée(s)"}


def _meilleure(libelle: str, pieces: list[str]) -> str:
    return max(pieces, key=lambda p: _ressemblance(libelle, p))


def controler(corps: str, pieces: list[str], refus: list[str] | None = None) -> dict:
    """Le contrôle complet d'un message : que manque-t-il, et à quel point en est-on sûr.

    Renvoie toujours un dictionnaire — jamais None, jamais une exception :
    une pièce jointe illisible ne doit pas faire échouer l'ingestion.
    """
    refus = refus or []
    liste = annonces(corps or "")
    if not liste:
        # « aucune » et « douteux » ne disent pas la même chose. « aucune » :
        # le message ne parle pas de pièces, il n'y avait rien à contrôler.
        # « douteux » : il en parle, mais sans qu'on puisse compter (« les
        # pièces habituelles »). Le second mérite un regard ; le confondre
        # avec le premier, c'est laisser passer un dossier incomplet en
        # croyant l'avoir vérifié.
        if _MENTION_VAGUE.search(_plat(corps or "")):
            return {"annonce": None, "manquantes": [], "niveau": "douteux",
                    "recues": len(pieces), "refusees": refus,
                    "motif": "mention de pièces sans énumération comptable",
                    "message": "des pièces sont évoquées, sans qu'on puisse les compter"}
        return {"annonce": None, "manquantes": [], "niveau": "aucune",
                "recues": len(pieces), "refusees": refus,
                "message": "aucune annonce de pièce dans le corps du message"}

    # On retient la meilleure annonce : la plus certaine, et à certitude
    # égale la plus longue (une liste de trois est plus informative qu'une
    # liste de deux).
    rang = {"certain": 0, "probable": 1, "douteux": 2}
    meilleure = sorted(liste, key=lambda a: (rang[a.niveau], -len(a.libelles)))[0]
    resultat = confronter(meilleure, pieces)
    resultat["annonce"] = meilleure.comme_dict()
    resultat["refusees"] = refus
    return resultat


def etat(conn, avec_droit: list[str] | None = None) -> dict:
    """Ce que l'écran montre : combien de dossiers ont un manque signalé.

    « en_attente » compte les dossiers réellement à trancher. L'écran ne peut
    pas le déduire de la somme des statuts : un dossier classé « manquante »
    puis confirmé change de statut, si bien qu'un total « manquantes +
    confirmees » compterait deux fois un dossier qui n'en fait qu'un. Le
    compter ici évite de faire faire de l'arithmétique à l'affichage.
    """
    # Le cloisonnement s'applique aux COMPTEURS aussi : savoir qu'un dossier
    # confidentiel est incomplet, c'est déjà savoir qu'il existe. Le filtre
    # est une liste blanche de classifications (« None » = tout).
    filtre, args = "", []
    if avec_droit is not None:
        filtre = (" AND (a.record_id IS NULL OR EXISTS (SELECT 1 FROM records r "
                  "WHERE r.id = a.record_id AND r.classification IN ("
                  + ",".join("?" for _ in avec_droit) + ")))")
        args = list(avec_droit)
    rows = conn.execute(
        "SELECT a.statut, COUNT(*) n FROM pieces_annoncees a WHERE 1" + filtre
        + " GROUP BY a.statut", args).fetchall()
    par = {r["statut"]: r["n"] for r in rows}
    # Les décisions se comptent par la colonne « decision », pas par le
    # statut : un manque confirmé garde le statut « manquante » (la pièce
    # manque toujours) et ne doit pas disparaître du compte des confirmés.
    dec = {r["decision"]: r["n"] for r in conn.execute(
        "SELECT a.decision, COUNT(*) n FROM pieces_annoncees a "
        "WHERE a.decision IS NOT NULL" + filtre + " GROUP BY a.decision", args)}
    return {"manquantes": par.get("manquante", 0),
            "a_verifier": par.get("a_verifier", 0),
            "confirmees": dec.get("confirmee", 0),
            "ignorees": dec.get("ignoree", 0),
            "en_attente": (conn.execute(
                "SELECT COUNT(*) n FROM pieces_annoncees a "
                "WHERE a.decision IS NULL" + filtre, args
            ).fetchone()["n"])}
