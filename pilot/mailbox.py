#!/usr/bin/env python3
"""Boîte aux lettres entrante — le canal où le document arrive sans personne.

Le problème résolu. Dix-huit mois après une mise en service, une GED se vide :
plus personne n'y dépose, parce que déposer demande d'ouvrir l'outil. Le courrier,
lui, arrive déjà par messagerie — factures, contrats, demandes d'agrément. Plutôt
que d'apprendre aux agents à exporter puis importer, on branche la GED sur la boîte
`contrats@ged.entreprise.ga` : le document entre dans le circuit sans qu'on y pense.

Décisions assumées :

* **Ce n'est pas un client de messagerie.** On prélève les pièces jointes, on les
  classe, on répond par un accusé de réception portant la référence. Personne ne
  « lit ses mails dans la GED » — c'est une erreur classique qui tue l'adoption.

* **Idempotence par Message-ID.** Une relève peut être rejouée (coupure réseau,
  redémarrage) sans créer de doublon. Le Message-ID est la clé stable du message.

* **Accusé de réception automatique.** L'expéditeur reçoit une référence
  immédiatement. C'est le bordereau du bureau d'ordre, et cela supprime les
  appels « vous avez bien reçu mon dossier ? ».

* **La trace est nominative.** Le journal d'audit porte l'expéditeur réel et le
  compte système `boite-arrivee`, jamais un acteur anonyme.

* **Ce qui n'entre pas est dit.** Un message trop lourd, un exécutable, une boîte
  injoignable : l'événement est consigné et visible dans l'interface. Un canal
  silencieux est un canal dont personne ne se sert.
"""
from __future__ import annotations

import email
import imaplib
import json
import re
import threading
import time
from email import policy
from email.utils import parseaddr, parsedate_to_datetime

# extensions qu'on refuse d'ouvrir : une GED n'est pas un bac à sable
EXECUTABLES = {".exe", ".com", ".bat", ".cmd", ".scr", ".pif", ".vbs", ".js",
               ".jar", ".msi", ".ps1", ".hta", ".wsf", ".lnk"}

DOCUMENTS = {".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".xls", ".xlsx",
             ".ods", ".csv", ".ppt", ".pptx", ".odp", ".png", ".jpg", ".jpeg",
             ".tif", ".tiff", ".zip"}

TAILLE_MAX = 40 * 1024 * 1024     # 40 Mo : au-delà, on prévient au lieu d'avaler


def _nom_sur(nom: str) -> str:
    """Nom de fichier utilisable en base et sur disque, sans traversée."""
    nom = (nom or "piece-jointe").replace("\\", "/").split("/")[-1]
    nom = re.sub(r"[\x00-\x1f]", "", nom).strip() or "piece-jointe"
    return nom[:180]


def decoder_message(brut: bytes) -> dict:
    """Analyse un message brut en un dictionnaire exploitable.

    Renvoie : message_id, sujet, expediteur (adresse), nom_expediteur, date,
    corps (texte lisible), pieces (liste de {filename, data, ctype}), a_jointes.
    """
    msg = email.message_from_bytes(brut, policy=policy.default)
    nom, adresse = parseaddr(str(msg.get("From", "")))
    try:
        date = parsedate_to_datetime(str(msg.get("Date", ""))).isoformat()
    except Exception:
        date = None

    corps = ""
    morceaux_html = []
    pieces = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = (part.get_content_type() or "application/octet-stream").lower()
        disposition = (part.get_content_disposition() or "").lower()
        nom_fichier = part.get_filename()

        if disposition == "attachment" or nom_fichier:
            try:
                donnees = part.get_payload(decode=True) or b""
            except Exception:
                continue
            pieces.append({
                "filename": _nom_sur(nom_fichier or f"piece-{len(pieces) + 1}"),
                "data": donnees,
                "ctype": ctype,
            })
            continue

        if ctype in ("text/plain", "text/html"):
            try:
                texte = part.get_content()
            except Exception:
                continue
            if ctype == "text/plain" and not corps:
                corps = texte
            elif ctype == "text/html":
                morceaux_html.append(texte)

    if not corps and morceaux_html:
        corps = _texte_depuis_html("".join(morceaux_html))

    destinataires = [parseaddr(str(v))[1].lower()
                     for v in msg.get_all("To", []) or []]
    return {
        "message_id": (str(msg.get("Message-ID", "")) or "").strip() or None,
        "destinataire": next((d for d in destinataires if d), None),
        "sujet": str(msg.get("Subject", "") or "").strip(),
        "expediteur": adresse.strip().lower() or None,
        "nom_expediteur": nom.strip() or None,
        "date": date,
        "corps": _nettoyer_corps(corps),
        "pieces": pieces,
        "a_jointes": bool(pieces),
        # en-têtes qui décident d'un accusé : un répondeur, une liste de
        # diffusion, un courriel en masse ne doivent pas en recevoir
        "entetes": {
            "auto-submitted": str(msg.get("Auto-Submitted", "") or "").strip(),
            "precedence": str(msg.get("Precedence", "") or "").strip(),
            "x-autoreply": str(msg.get("X-Autoreply", "") or "").strip(),
            "x-autorespond": str(msg.get("X-Autorespond", "") or "").strip(),
        },
    }


def _texte_depuis_html(html: str) -> str:
    """Extrait lisible d'un HTML de courrier — sans analyseur, volontairement.

    On ne cherche pas à rendre : on veut une trace indexable pour la recherche.
    """
    texte = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    texte = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", texte)
    texte = re.sub(r"<[^>]+>", " ", texte)
    for entite, signe in (("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"),
                          ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'")):
        texte = texte.replace(entite, signe)
    return texte


def _nettoyer_corps(texte: str) -> str:
    """Retire le bruit des réponses (citations, signatures) et les lignes vides."""
    lignes = []
    for ligne in (texte or "").splitlines():
        nu = ligne.strip()
        # les guillemets et « Le ... a écrit » sont des citations de l'historique
        if nu.startswith((">", "Le ", "On ")) and ("a écrit" in nu or "wrote" in nu):
            break
        if nu.startswith(">"):
            continue
        if re.fullmatch(r"-{2,}.*", nu) and len(nu) < 80:
            # séparateur de signature
            break
        lignes.append(ligne.rstrip())
    while lignes and not lignes[-1].strip():
        lignes.pop()
    return "\n".join(lignes)[:20000]


def choisir_pieces(message: dict) -> tuple[list[dict], list[str]]:
    """Décide ce qui entre dans la GED. Renvoie (retenues, refus motivés)."""
    retenues, refus = [], []
    for piece in message["pieces"]:
        nom = _nom_sur(piece.get("filename"))
        piece = dict(piece, filename=nom)
        ext = ("." + nom.rsplit(".", 1)[-1].lower()) if "." in nom else ""
        if ext in EXECUTABLES:
            refus.append(f"{nom} : exécutable refusé")
            continue
        if len(piece["data"]) > TAILLE_MAX:
            refus.append(f"{nom} : {len(piece['data']) / 1e6:.1f} Mo, au-delà de la limite")
            continue
        if not piece["data"]:
            refus.append(f"{nom} : pièce vide")
            continue
        retenues.append(piece)
    return retenues, refus


def objet_document(message: dict) -> str:
    """Titre du document : le sujet, débarrassé des préfixes de réponse."""
    sujet = message["sujet"] or ""
    sujet = re.sub(r"^(?:(?:re|fw|fwd|tr|rép|réf)\s*:\s*)+", "", sujet, flags=re.I)
    sujet = sujet.strip()
    if not sujet:
        sujet = f"Message de {message['nom_expediteur'] or message['expediteur'] or 'inconnu'}"
    return sujet[:200]


def dossier_cible(message: dict) -> str:
    """Rangement provisoire : le courrier entrant va au bureau d'ordre."""
    return "Courrier Arrivée"


def composer_accuse(message: dict, references: list[str]) -> bytes:
    """Accusé de réception adressé à l'expéditeur, en texte brut.

    Volontairement sans HTML ni suivi : un courriel qui s'affiche partout, qui ne
    charge rien et ne trahit pas de pixel espion.
    """
    dest = message["expediteur"] or "inconnu"
    sujet = objet_document(message)
    lignes = [
        f"De: Bureau d'ordre <{_adresse_bureau()}>",
        f"À: {dest}",
        f"Sujet: Re: {sujet}",
        f"In-Reply-To: {message['message_id'] or ''}",
        "",
        "Monsieur, Madame,",
        "",
        "Votre envoi a bien été enregistré au bureau d'ordre.",
        "",
        f"Objet : {sujet}",
    ]
    for ref in references:
        lignes.append(f"Référence : {ref}")
    lignes += [
        "",
        "Conservez cette référence : elle permet de retrouver le dossier.",
        "Le document entre maintenant dans le circuit de validation.",
        "",
        "Bureau d'ordre",
    ]
    return ("\r\n".join(lignes) + "\r\n").encode("utf-8")


def _adresse_bureau() -> str:
    import os
    return os.environ.get("KELI_BOITE_ADRESSE", "contrats@ged.entreprise.ga")


def analyser_dossier_imap(dossier: str) -> tuple[str, str]:
    """L'interprétation du dossier IMAP donne le classement et le correspondant.

    `contrats@` → contrats, `comptabilite@` → pièces comptables, `personnel@` →
    dossiers du personnel. C'est la règle de la « métadonnée héritée du dossier » :
    l'adresse de destination porte déjà l'information que l'on demanderait sinon.
    """
    boite = (dossier or "").split("@")[0].lower()
    table = {
        "contrats": ("courrier", "Contrats"),
        "comptabilite": ("facture", "Pièces Comptables"),
        "comptabilité": ("facture", "Pièces Comptables"),
        "factures": ("facture", "Pièces Comptables"),
        "personnel": ("courrier", "Dossiers du Personnel"),
        "rh": ("courrier", "Dossiers du Personnel"),
        "courrier": ("courrier", "Courrier Arrivée"),
        "contrats-ged": ("courrier", "Contrats"),
    }
    return table.get(boite, ("courrier", "Courrier Arrivée"))


class BoiteEntrante(threading.Thread):
    """Relève périodique d'une boîte IMAP et remise des pièces au noyau.

    `traiter_fn(message) -> dict` est fourni par l'application : ce module ne
    connaît pas la base. On garde ainsi le protocole et la politique de
    classement séparés du stockage.
    """

    def __init__(self, hote: str, utilisateur: str, mot_de_passe: str,
                 traiter_fn, dossier: str = "INBOX", intervalle: float = 60.0,
                 ssl: bool = True, port: int | None = None):
        super().__init__(daemon=True)
        self.hote = hote
        self.utilisateur = utilisateur
        self.mot_de_passe = mot_de_passe
        self.traiter = traiter_fn
        self.dossier = dossier
        self.intervalle = intervalle
        self.ssl = ssl
        self.port = port or (993 if ssl else 143)
        self._stop = threading.Event()
        self.messages = 0
        self.documents = 0
        self.erreurs = 0
        self.ignores = 0
        self.derniere_releve: str | None = None
        self.dernier_erreur: str | None = None
        self.dernier_message: dict | None = None

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.is_set():
            try:
                self.relever()
            except Exception as exc:          # le veilleur ne doit jamais mourir
                self.erreurs += 1
                self.dernier_erreur = f"{type(exc).__name__}: {exc}"
            self._stop.wait(self.intervalle)

    # ── protocole ────────────────────────────────────────────
    def _connecter(self):
        if self.ssl:
            boite = imaplib.IMAP4_SSL(self.hote, self.port)
        else:
            boite = imaplib.IMAP4(self.hote, self.port)
        boite.login(self.utilisateur, self.mot_de_passe)
        return boite

    def relever(self) -> dict:
        """Une passe de relève. Renvoie le compte rendu (exploitable en test)."""
        try:
            return self._relever()
        except Exception as exc:
            self.erreurs += 1
            self.dernier_erreur = f"{type(exc).__name__}: {exc}"
            raise

    def _relever(self) -> dict:
        boite = self._connecter()
        bilan = {"messages": 0, "documents": 0, "ignores": 0, "erreurs": 0,
                 "details": []}
        try:
            typ, donnees = boite.select(self.dossier, readonly=False)
            if typ != "OK":
                raise RuntimeError(f"sélection impossible : {donnees!r}")
            typ, liste = boite.uid("SEARCH", None, "UNSEEN")
            if typ != "OK":
                raise RuntimeError(f"recherche impossible : {liste!r}")
            uids = (liste[0] or b"").split()
            for uid in uids:
                try:
                    detail = self._traiter_uid(boite, uid)
                except Exception as exc:
                    bilan["erreurs"] += 1
                    detail = {"uid": uid.decode(), "erreur": f"{type(exc).__name__}: {exc}"}
                bilan["details"].append(detail)
                bilan["messages"] += 1
                bilan["documents"] += 1 if detail.get("documents") else 0
                bilan["ignores"] += 1 if detail.get("ignore") else 0
                bilan["erreurs"] += 1 if detail.get("erreur") else 0
            self.messages += bilan["messages"]
            self.documents += bilan["documents"]
            self.ignores += bilan["ignores"]
            self.erreurs += bilan["erreurs"]
            self.dernier_message = bilan
            self.derniere_releve = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            self.dernier_erreur = next((d["erreur"] for d in bilan["details"]
                                        if d.get("erreur")), self.dernier_erreur)
        finally:
            try:
                boite.close()
            except Exception:
                pass
            try:
                boite.logout()
            except Exception:
                pass
        return bilan

    def _traiter_uid(self, boite, uid: bytes) -> dict:
        typ, donnees = boite.uid("FETCH", uid, "(BODY.PEEK[])")
        if typ != "OK":
            return {"uid": uid.decode(), "erreur": "lecture impossible"}
        brut = None
        for item in donnees:
            if isinstance(item, tuple) and isinstance(item[1], (bytes, bytearray)):
                brut = bytes(item[1])
                break
        if not brut:
            return {"uid": uid.decode(), "erreur": "message vide"}
        message = decoder_message(brut)
        resultat = self.traiter(message)
        # le message est marqué lu seulement s'il a été accepté ou sciemment ignoré
        if not resultat.get("erreur"):
            boite.uid("STORE", uid, "+FLAGS", r"(\Seen)")
        resultat["uid"] = uid.decode()
        return resultat

    def etat(self) -> dict:
        return {
            "active": self.is_alive() and not self._stop.is_set(),
            "hote": self.hote,
            "dossier": self.dossier,
            "messages": self.messages,
            "documents": self.documents,
            "ignores": self.ignores,
            "erreurs": self.erreurs,
            "derniere_releve": self.derniere_releve,
            "dernier_erreur": self.dernier_erreur,
            "intervalle": self.intervalle,
        }
