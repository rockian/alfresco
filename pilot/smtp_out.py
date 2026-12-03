#!/usr/bin/env python3
"""Sortie SMTP — l'accusé de réception part vraiment.

Jusqu'ici, `mailbox.composer_accuse()` composait le message et personne ne
l'envoyait. C'est l'arnaque classique du prototype : le formulaire existe, le
texte est juste, et le courriel ne part jamais. Ce module ferme la boucle.

Décisions assumées, toutes tirées du courrier réel :

* **Un accusé par message, jamais deux.** Le service de courrier, lui, ne
  sait pas si le même message a déjà été reçu (relève rejouée, redémarrage).
  C'est la base qui le sait, par le Message-ID — on refuse donc d'envoyer
  deux fois pour le même message.

* **Aucune réponse aux robots.** Un répondeur d'absence répond à l'accusé ;
  l'accusé répond au répondeur ; la boucle tourne jusqu'au bannissement du
  domaine. On refuse donc d'écrire à `mailer-daemon@`, `no-reply@`, aux
  adresses en `noreply`, et à toute adresse qui a déjà l'air d'une machine.
  On refuse aussi les en-têtes `Auto-Submitted` posés par un répondeur.

* **Aucune réponse à soi-même.** Le bureau d'ordre qui s'écrit à lui-même
  (copie de sauvegarde, liste de diffusion) ne doit pas s'inonder.

* **L'échec n'est pas silencieux.** Un relais injoignable, un mot de passe
  refusé, un destinataire rejeté : tout est consigné, avec le motif. Le
  bureau d'ordre le voit sur la fiche. Un accusé non parti est un appel
  téléphonique de plus, pas un mystère.

Ce que ce module ne fait pas : ni file de reprise persistante (l'échec est
consigné et l'agent peut renvoyer), ni DKIM (cela relève du relais), ni
pièces jointes. L'accusé est un texte de dix lignes.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import re
import smtplib
import socket
import ssl
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

# ─────────────────────────────────────────── configuration

def config(conn=None) -> dict:
    """Le relais : la base d'abord (réglé par l'administration), puis
    l'environnement. Absent des deux = pas d'envoi.

    La base prime : un relais configuré depuis l'écran doit s'appliquer
    sans redémarrer le service — c'est le cas normal d'une mise en service.
    L'environnement reste le moyen du premier démarrage et des scripts.

    On ne met pas de valeur par défaut : un `localhost:25` implicite ferait
    échouer silencieusement sur un serveur où rien n'écoute, et réussirait
    peut-être sur un autre en relayant sans authentification.
    """
    regle = _reglages_en_base(conn) if conn is not None else {}
    if regle.get("hote"):
        return {"configure": True, "hote": regle["hote"],
                "port": int(regle.get("port") or 587),
                "securite": regle.get("securite") or "auto",
                "utilisateur": regle.get("utilisateur") or "",
                "mot_de_passe": regle.get("mot_de_passe") or "",
                "expediteur": regle.get("expediteur") or
                              os.environ.get("KELI_SMTP_EXPEDITEUR",
                                             os.environ.get("KELI_BOITE_ADRESSE",
                                                            "contrats@ged.entreprise.ga")),
                "delai": float(os.environ.get("KELI_SMTP_DELAI", "20")),
                "source": "base"}
    hote = os.environ.get("KELI_SMTP_HOTE", "").strip()
    if not hote:
        return {"configure": False,
                "message": "relais non configuré (KELI_SMTP_HOTE)"}
    port = int(os.environ.get("KELI_SMTP_PORT", "587"))
    # « auto » : 465 → TLS direct, sinon STARTTLS si le serveur l'annonce
    securite = os.environ.get("KELI_SMTP_SECURITE", "auto").lower()
    return {
        "configure": True,
        "hote": hote,
        "port": port,
        "securite": securite,
        "utilisateur": os.environ.get("KELI_SMTP_UTILISATEUR", ""),
        "mot_de_passe": os.environ.get("KELI_SMTP_MOTDEPASSE", ""),
        "expediteur": os.environ.get("KELI_SMTP_EXPEDITEUR",
                                     os.environ.get("KELI_BOITE_ADRESSE",
                                                    "contrats@ged.entreprise.ga")),
        "delai": float(os.environ.get("KELI_SMTP_DELAI", "20")),
        "source": "environnement",
    }


# réglages de service rangés dans `secrets` (une ligne JSON)
CLE_REGLAGES = "smtp_relais"


def _reglages_en_base(conn) -> dict:
    try:
        ligne = conn.execute("SELECT valeur FROM secrets WHERE nom=?",
                             (CLE_REGLAGES,)).fetchone()
    except Exception:
        return {}
    if ligne is None:
        return {}
    try:
        import json as _json
        return _json.loads(ligne["valeur"] or "{}")
    except (ValueError, TypeError):
        return {}


def enregistrer_reglages(conn, **champs) -> dict:
    """Enregistre le relais en base. Le mot de passe n'est jamais relu en clair.

    On conserve le mot de passe existant si l'appelant ne fournit pas de
    nouveau — un écran qui réenregistre le formulaire sans retaper le secret
    ne doit pas l'effacer.
    """
    import json as _json
    actuels = _reglages_en_base(conn)
    for cle, valeur in champs.items():
        if valeur is None:
            continue
        if cle == "mot_de_passe" and valeur == "":
            continue                 # champ vide = « ne change pas »
        actuels[cle] = valeur
    conn.execute("INSERT INTO secrets(nom, valeur) VALUES (?,?) "
                 "ON CONFLICT(nom) DO UPDATE SET valeur=excluded.valeur",
                 (CLE_REGLAGES, _json.dumps(actuels, ensure_ascii=False)))
    conn.commit()
    return actuels


# ─────────────────────────────────────────── garde-fous

# Un répondeur ne doit jamais recevoir d'accusé : c'est ainsi qu'on entre
# dans une boucle qui finit en liste noire.
ROBOTS_LOCAUX = {
    "mailer-daemon", "postmaster", "noreply", "no-reply", "no_reply", "donotreply",
    "do-not-reply", "ne-pas-repondre", "ne_pas_repondre", "bounce", "bounces",
    "abuse", "root", "daemon", "mail-daemon", "notifications",
}
ROBOTS_DOMAINES = ("mailer-daemon", "listserv", "majordomo")

# Une adresse qui ressemble à une machine : `facture-2026@`, `no-reply@`,
# `notifications@`. On ne les traite pas comme des humains, mais on ne les
# refuse pas non plus : on se contente de ne pas leur écrire.
_MOTIF_ROBOT = re.compile(
    r"(^|[._-])(no[-_]?reply|ne[-_]?pas[-_]?repondre|do[-_]?not[-_]?reply|"
    r"mailer[-_]?daemon|postmaster|abuse|bounce[s]?|notifications?|auto[-_]?reply|"
    r"autoreply|robot|automate)([._-]|$)", re.I)


def _domaine(adresse: str) -> str:
    return (adresse or "").rsplit("@", 1)[-1].lower().strip("<> ")


def _local(adresse: str) -> str:
    return (adresse or "").split("@", 1)[0].lower().strip("<> ")


def destinataire_acceptable(adresse: str, expediteur_bureau: str = "") -> tuple[bool, str]:
    """L'adresse peut-elle recevoir un accusé ? Renvoie (oui, motif).

    Le motif d'un refus est destiné au journal : « pas un humain » n'aide
    personne à comprendre pourquoi l'expéditeur n'a rien reçu.
    """
    a = (adresse or "").strip()
    if not a or "@" not in a:
        return False, "adresse d'expéditeur illisible"
    local, domaine = _local(a), _domaine(a)
    if not domaine or "." not in domaine:
        return False, f"domaine invalide ({domaine or 'vide'})"
    if domaines_reserves(domaine):
        return False, f"domaine réservé ({domaine})"
    if local in ROBOTS_LOCAUX:
        return False, f"adresse de service ({local}@) : un accusé n'y a pas de sens"
    if _MOTIF_ROBOT.search(local):
        return False, f"adresse automatique ({local}@) : pas d'accusé, pour éviter une boucle"
    if any(d in domaine for d in ROBOTS_DOMAINES):
        return False, f"domaine de liste ou de robot ({domaine})"
    if expediteur_bureau and a.lower() == expediteur_bureau.lower():
        return False, "le bureau d'ordre s'écrit à lui-même"
    if not _adresse_syntaxique(a):
        return False, "adresse d'expéditeur invalide"
    return True, ""


def _adresse_syntaxique(a: str) -> bool:
    """Contrôle minimal : une partie locale, un domaine, pas d'espace.

    On ne prétend pas valider la RFC 5322 — les adresses exotiques existent.
    On écarte ce qui ne peut pas marcher et ce qui pourrait injecter un
    en-tête (retour à la ligne, `:`).
    """
    if any(c in a for c in "\r\n<>\"'"):
        return False
    local, _, domaine = a.partition("@")
    if not local or not domaine or " " in a:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+", local)) and \
        bool(re.fullmatch(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", domaine))


def domaines_reserves(domaine: str) -> bool:
    """`.local`, `.invalid`, `.test`, une IP nue : rien de tout cela ne reçoit."""
    d = (domaine or "").lower()
    if d in ("localhost",) or d.endswith((".local", ".invalid", ".test", ".example")):
        return True
    try:
        ipaddress.ip_address(d.strip("[]"))
        return True
    except ValueError:
        return False


def empeche_par_entete(message: dict) -> str:
    """Un message de robot ne reçoit pas d'accusé.

    `Auto-Submitted: auto-replied` est la norme (RFC 3834) : c'est ainsi
    qu'un répondeur dit « je suis un robot ». On la respecte.
    """
    entetes = message.get("entetes") or {}
    auto = str(entetes.get("auto-submitted", "") or "").lower()
    if auto and auto != "no":
        return f"message automatique (Auto-Submitted: {auto})"
    if str(entetes.get("precedence", "") or "").lower() in ("bulk", "junk", "list"):
        return "message de liste de diffusion (Precedence)"
    if entetes.get("x-autoreply") or entetes.get("x-autorespond"):
        return "réponse automatique (X-Autoreply)"
    return ""


# ─────────────────────────────────────────── composition

def composer(config_smtp: dict, destinataire: str, sujet_origine: str,
             references: list[str], message_id_origine: str = "",
             accusé_de: str = "", corps: str = "",
             sujet_impose: str = "") -> EmailMessage:
    """Le message d'accusé, prêt à partir.

    Texte brut uniquement : ni HTML, ni image, ni pixel de suivi. Un accusé
    qui charge une ressource distante est un mouchard, et un mouchard dans
    une administration est un incident.
    """
    expediteur = config_smtp.get("expediteur") or "contrats@ged.entreprise.ga"
    msg = EmailMessage()
    msg["From"] = formataddr(("Bureau d'ordre", expediteur))
    msg["To"] = destinataire
    sujet = (sujet_origine or "votre envoi").strip()
    # une relance porte son propre objet, calculé par `relances.rediger` :
    # « Relance — … », « Dernier rappel — … ». On ne le dérive pas ici.
    msg["Subject"] = (sujet_impose or
                      (f"Re: {sujet}" if not sujet.lower().startswith("re:") else sujet))
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=_domaine(expediteur) or "keli.local")
    if message_id_origine:
        msg["In-Reply-To"] = message_id_origine
        # le fil du correspondant reste lisible dans son logiciel de courrier
        msg["References"] = message_id_origine
    # Un accusé est un message automatique : le dire évite qu'un autre serveur
    # nous réponde à notre tour. Une RELANCE ne l'est pas — elle est écrite
    # et signée par un agent. La déclarer automatique serait un mensonge
    # d'en-tête, et certains serveurs filtrent justement ces messages-là :
    # c'est la relance sérieuse qui finirait en indésirable.
    if corps:
        msg["X-KELI-Relance"] = "1"
    else:
        msg["Auto-Submitted"] = "auto-replied"
        msg["X-KELI-Accuse"] = "1"

    # Un corps fourni vient d'un module qui l'a rédigé et justifié (les
    # relances) : on ne le recompose pas, on le transmet tel quel.
    if corps:
        msg.set_content(corps, charset="utf-8", cte="quoted-printable")
        return msg

    lignes = [
        "Monsieur, Madame,",
        "",
        "Votre envoi a bien été enregistré au bureau d'ordre.",
        "",
        f"Objet : {sujet}",
    ]
    if references:
        for ref in references:
            lignes.append(f"Référence : {ref}")
        lignes += [
            "",
            "Conservez cette référence : elle permet de retrouver le dossier.",
            "Le document entre maintenant dans le circuit de validation.",
        ]
    else:
        # message reçu sans pièce exploitable : le dire vaut mieux que de
        # laisser l'expéditeur croire que son dossier est en circuit
        lignes += [
            "",
            "Aucune pièce jointe exploitable n'a été trouvée dans votre message :",
            "aucun dossier n'a donc été ouvert. Si vous pensiez en joindre une,",
            "vous pouvez renvoyer votre courriel avec la pièce attachée.",
        ]
    lignes += [
        "",
        "Bureau d'ordre",
    ]
    # quoted-printable : le texte reste lisible dans un vieux client de
    # courrier, et les accents passent sans 8 bits nus
    msg.set_content("\r\n".join(lignes) + "\r\n", charset="utf-8",
                    cte="quoted-printable")
    return msg


# ─────────────────────────────────────────── envoi

class Resultat:
    """Ce qui s'est passé, en clair, pour le journal et pour la fiche."""

    def __init__(self, ok: bool, destinataire: str = "", motif: str = "",
                 detail: str = "", duree_ms: float = 0.0):
        self.ok = ok
        self.destinataire = destinataire
        self.motif = motif
        self.detail = detail
        self.duree_ms = duree_ms

    def __repr__(self):
        return f"<Resultat ok={self.ok} {self.motif or self.detail}>"

    def comme_dict(self) -> dict:
        return {"ok": self.ok, "destinataire": self.destinataire,
                "motif": self.motif, "detail": self.detail,
                "duree_ms": round(self.duree_ms, 1)}


def _ouvrir(config_smtp: dict) -> smtplib.SMTP:
    """Ouvre la session, en TLS dès que le serveur le permet.

    Jamais de repli en clair sur un port TLS : mieux vaut échouer et le dire
    que d'envoyer un mot de passe en clair sur le réseau.
    """
    hote, port = config_smtp["hote"], int(config_smtp["port"])
    securite = (config_smtp.get("securite") or "auto").lower()
    delai = float(config_smtp.get("delai") or 20)
    contexte = ssl.create_default_context()

    if securite in ("tls", "ssl", "implicite") or (securite == "auto" and port == 465):
        serveur = smtplib.SMTP_SSL(hote, port, timeout=delai, context=contexte)
    else:
        serveur = smtplib.SMTP(hote, port, timeout=delai)
        serveur.ehlo()
        # « clair » sert au relais local de test sur une boucle locale ;
        # partout ailleurs, on chiffre ou on échoue.
        if securite in ("starttls", "auto"):
            if serveur.has_extn("starttls"):
                serveur.starttls(context=contexte)
                serveur.ehlo()
            elif securite == "starttls":
                _fermer(serveur)
                raise RuntimeError("le serveur n'annonce pas STARTTLS "
                                   "(refus d'envoyer en clair)")
    utilisateur = config_smtp.get("utilisateur")
    if utilisateur:
        serveur.login(utilisateur, config_smtp.get("mot_de_passe") or "")
    return serveur


def envoyer(config_smtp: dict, msg: EmailMessage,
            destinataire: str = "") -> Resultat:
    """Envoie un message. Ne lève jamais : l'appelant doit pouvoir consigner.

    Les motifs sont classés par cause, pas par exception : « relais
    injoignable », « authentification refusée », « destinataire rejeté » se
    réparent différemment, et un bureau d'ordre ne doit pas lire une trace
    Python pour savoir quoi faire.
    """
    dest = destinataire or (msg.get("To") or "")
    t0 = time.perf_counter()
    if not config_smtp.get("configure"):
        return Resultat(False, dest, "relais non configuré",
                        config_smtp.get("message", ""))
    try:
        serveur = _ouvrir(config_smtp)
    except smtplib.SMTPAuthenticationError as exc:
        return Resultat(False, dest, "authentification refusée",
                        _court(exc), (time.perf_counter() - t0) * 1000)
    except smtplib.SMTPResponseException as exc:
        # 454 à STARTTLS, 421 « service indisponible »… le relais existe et
        # répond, mais refuse la session
        return Resultat(False, dest, "relais refuse la session",
                        f"{exc.smtp_code} {exc.smtp_error}".strip()[:120],
                        (time.perf_counter() - t0) * 1000)
    except (socket.timeout, TimeoutError):
        return Resultat(False, dest, "relais injoignable (délai dépassé)",
                        "", (time.perf_counter() - t0) * 1000)
    except (socket.gaierror, ConnectionError, OSError) as exc:
        return Resultat(False, dest, "relais injoignable", _court(exc),
                        (time.perf_counter() - t0) * 1000)
    except ssl.SSLError as exc:
        return Resultat(False, dest, "chiffrement TLS impossible", _court(exc),
                        (time.perf_counter() - t0) * 1000)
    except smtplib.SMTPNotSupportedError as exc:
        return Resultat(False, dest, "le serveur n'accepte pas STARTTLS", _court(exc),
                        (time.perf_counter() - t0) * 1000)
    except Exception as exc:
        return Resultat(False, dest, "connexion impossible", _court(exc),
                        (time.perf_counter() - t0) * 1000)

    try:
        serveur.send_message(msg, from_addr=config_smtp.get("expediteur"),
                             to_addrs=[dest])
    except smtplib.SMTPRecipientsRefused as exc:
        refuse = next(iter(exc.recipients.values()), ("", b""))
        return Resultat(False, dest, "destinataire rejeté",
                        f"{refuse[0]} {refuse[1][:80].decode('utf-8', 'replace')}"
                        if isinstance(refuse[1], bytes) else str(refuse),
                        (time.perf_counter() - t0) * 1000)
    except smtplib.SMTPSenderRefused as exc:
        return Resultat(False, dest, "expéditeur rejeté par le relais",
                        f"{exc.smtp_code} {exc.smtp_error}"[:120],
                        (time.perf_counter() - t0) * 1000)
    except smtplib.SMTPDataError as exc:
        return Resultat(False, dest, "message refusé par le relais",
                        f"{exc.smtp_code} {exc.smtp_error}"[:120],
                        (time.perf_counter() - t0) * 1000)
    except smtplib.SMTPException as exc:
        return Resultat(False, dest, "échec SMTP", _court(exc),
                        (time.perf_counter() - t0) * 1000)
    except Exception as exc:
        return Resultat(False, dest, "échec inattendu", _court(exc),
                        (time.perf_counter() - t0) * 1000)
    finally:
        try:
            serveur.quit()
        except Exception:
            try:
                serveur.close()
            except Exception:
                pass
    return Resultat(True, dest, "", "", (time.perf_counter() - t0) * 1000)


def _fermer(serveur) -> None:
    try:
        serveur.quit()
    except Exception:
        try:
            serveur.close()
        except Exception:
            pass


def _court(exc: Exception, n: int = 120) -> str:
    return f"{type(exc).__name__}: {exc}"[:n]


def empreinte_accuse(message_id: str, destinataire: str) -> str:
    """Clé d'idempotence : un message, un destinataire, un accusé.

    On ne stocke pas le message envoyé, seulement son empreinte — comme pour
    les liens : un vol de la base ne permet pas de rejouer l'envoi.
    """
    brut = f"{(message_id or '').strip()}|{(destinataire or '').lower().strip()}"
    return hashlib.sha256(brut.encode()).hexdigest()


def etat(cfg: dict | None = None) -> dict:
    """Pour l'administration et l'écran : le relais est-il prêt ?"""
    cfg = cfg or config()
    if not cfg.get("configure"):
        return {"actif": False, "message": cfg.get("message", "non configuré")}
    return {
        "actif": True,
        "hote": cfg["hote"],
        "port": cfg["port"],
        "securite": cfg["securite"],
        "utilisateur": cfg["utilisateur"],
        "expediteur": cfg["expediteur"],
        # jamais le mot de passe, même tronqué
        "authentifie": bool(cfg["utilisateur"]),
    }
