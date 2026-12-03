#!/usr/bin/env python3
"""Vérifie l'envoi SMTP réel, contre un relais simulé.

    python3 pilot/test_smtp.py

Comme pour IMAP, un client qui « marche » contre un serveur complaisant peut
échouer contre Postfix. On ne prétend donc pas valider la compatibilité : on
vérifie que le dialogue est conforme (EHLO, MAIL FROM, RCPT TO, DATA), que
TLS et AUTH sont utilisés quand ils sont annoncés, et que les garde-fous
anti-boucle sont réellement appliqués.
"""
import importlib.util
import os
import socket
import ssl
import sys
import threading

APP_DIR = os.path.dirname(os.path.abspath(__file__))


def _charger(nom, fichier):
    spec = importlib.util.spec_from_file_location(nom, os.path.join(APP_DIR, fichier))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


smtp_out = _charger("keli_smtp_out", "smtp_out.py")

import email  # noqa: E402
from email import policy as _policy  # noqa: E402


def corps_recu(brut: bytes) -> str:
    """Le corps reçu, décodé — les accents sont en quoted-printable."""
    msg = email.message_from_bytes(brut, policy=_policy.default)
    if msg.is_multipart():
        return "".join(p.get_content() for p in msg.walk()
                       if p.get_content_type() == "text/plain")
    return msg.get_content()

PASS, FAIL = [], []


def check(nom, cond, detail=""):
    (PASS if cond else FAIL).append(nom)
    print(("  ✓ " if cond else "  ✗ ") + nom + (f"  [{detail}]" if detail else ""))


class FauxRelais(threading.Thread):
    """Relais SMTP minimal, piloté par un scénario.

    `scenario` peut contenir : `authentification_refusee`, `destinataire_refuse`,
    `expediteur_refuse`, `refus_data`, `pas_de_starttls`, `coupure`.
    """

    def __init__(self, scenario=None):
        super().__init__(daemon=True)
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(4)
        self.scenario = scenario or {}
        self.ordres = []
        self.message = b""
        self.expediteur = ""
        self.destinataires = []
        self._stop = threading.Event()
        self.erreur = None

    def stop(self):
        self._stop.set()
        try:
            self.sock.close()
        except Exception:
            pass

    def run(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                self._session(conn)
            except Exception as exc:
                self.erreur = f"{type(exc).__name__}: {exc}"
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    def _session(self, conn):
        conn.sendall(b"220 keli faux relais\r\n")
        tampon = b""
        en_data = False
        donnees = b""
        while not self._stop.is_set():
            morceau = conn.recv(65536)
            if not morceau:
                return
            tampon += morceau
            while b"\r\n" in tampon:
                ligne, _, tampon = tampon.partition(b"\r\n")
                if en_data:
                    if ligne == b".":
                        en_data = False
                        self.message = donnees
                        if self.scenario.get("refus_data"):
                            conn.sendall(b"554 message refuse\r\n")
                        else:
                            conn.sendall(b"250 2.0.0 accepte\r\n")
                        donnees = b""
                    else:
                        donnees += ligne + b"\r\n"
                    continue
                texte = ligne.decode("utf-8", "replace")
                self.ordres.append(texte)
                haut = texte.upper()
                if haut.startswith("EHLO") or haut.startswith("HELO"):
                    capacites = [b"250-keli faux relais"]
                    if not self.scenario.get("pas_de_starttls"):
                        capacites.append(b"250-STARTTLS")
                    capacites.append(b"250-AUTH PLAIN LOGIN")
                    capacites.append(b"250 8BITMIME")
                    conn.sendall(b"\r\n".join(capacites) + b"\r\n")
                elif haut.startswith("STARTTLS"):
                    if self.scenario.get("tls_echoue"):
                        conn.sendall(b"454 TLS indisponible\r\n")
                        continue
                    # Un vrai relais enchaîne ici une poignée de main TLS. Le
                    # faux n'a pas de certificat : il refuse proprement, ce qui
                    # prouve que le client a bien DEMANDÉ le chiffrement et
                    # qu'il échoue plutôt que de continuer en clair.
                    conn.sendall(b"454 4.7.0 TLS indisponible sur ce faux relais\r\n")
                elif haut.startswith("AUTH"):
                    if self.scenario.get("authentification_refusee"):
                        conn.sendall(b"535 5.7.8 identifiants refuses\r\n")
                    else:
                        conn.sendall(b"235 2.7.0 authentifie\r\n")
                elif haut.startswith("MAIL FROM"):
                    self.expediteur = texte
                    if self.scenario.get("expediteur_refuse"):
                        conn.sendall(b"553 5.7.1 expediteur refuse\r\n")
                    else:
                        conn.sendall(b"250 2.1.0 ok\r\n")
                elif haut.startswith("RCPT TO"):
                    self.destinataires.append(texte)
                    if self.scenario.get("destinataire_refuse"):
                        conn.sendall(b"550 5.1.1 destinataire inconnu\r\n")
                    else:
                        conn.sendall(b"250 2.1.5 ok\r\n")
                elif haut.startswith("DATA"):
                    en_data = True
                    donnees = b""
                    conn.sendall(b"354 envoyez le message\r\n")
                elif haut.startswith("QUIT"):
                    conn.sendall(b"221 au revoir\r\n")
                    return
                elif haut.startswith("RSET") or haut.startswith("NOOP"):
                    conn.sendall(b"250 ok\r\n")
                else:
                    conn.sendall(b"502 commande non geree\r\n")


def _cfg(relais, **kw):
    cfg = {
        "configure": True,
        "hote": "127.0.0.1",
        "port": relais.port,
        "securite": "clair",   # le faux relais ne sait pas négocier TLS
        "utilisateur": "",
        "mot_de_passe": "",
        "expediteur": "contrats@ged.entreprise.ga",
        "delai": 5,
    }
    cfg.update(kw)
    return cfg


def main():
    print("\n=== DIALOGUE SMTP CONFORME ===")
    relais = FauxRelais()
    relais.start()
    cfg = _cfg(relais)

    msg = smtp_out.composer(cfg, "direction@ogooue.ga", "Dossier d'agrément",
                            ["KELI-2026-000006", "KELI-2026-000007"],
                            "<uid-1@ogooue.ga>")
    check("le message se compose sans erreur", msg is not None)
    check("le sujet garde le fil", str(msg["Subject"]).startswith("Re:"),
          str(msg["Subject"]))
    check("l'accusé est déclaré automatique (Auto-Submitted)",
          str(msg["Auto-Submitted"]) == "auto-replied")
    check("le message répond au message d'origine",
          str(msg["In-Reply-To"]) == "<uid-1@ogooue.ga>")

    r = smtp_out.envoyer(cfg, msg, "direction@ogooue.ga")
    check("l'envoi aboutit", r.ok, r.motif or r.detail)
    ordres = " | ".join(relais.ordres)
    check("EHLO est émis", any(o.upper().startswith("EHLO") for o in relais.ordres),
          ordres[:60])
    check("MAIL FROM porte l'expéditeur du bureau",
          "contrats@ged.entreprise.ga" in relais.expediteur, relais.expediteur)
    check("RCPT TO porte le destinataire",
          relais.destinataires and "direction@ogooue.ga" in relais.destinataires[0],
          relais.destinataires[0] if relais.destinataires else "aucun")
    check("QUIT est émis", any(o.upper().startswith("QUIT") for o in relais.ordres))
    corps = corps_recu(relais.message)
    check("le message reçu porte les deux références",
          "KELI-2026-000006" in corps and "KELI-2026-000007" in corps)
    check("le message reçu est en texte brut (pas de HTML)",
          "text/html" not in corps.lower())
    relais.stop()

    # La sécurité n'est pas optionnelle : si STARTTLS est exigé et que le
    # relais ne le fait pas, on échoue — on n'envoie pas en clair.
    relais = FauxRelais({"tls_echoue": True})
    relais.start()
    cfg_tls = _cfg(relais, securite="starttls")
    r = smtp_out.envoyer(cfg_tls, msg, "direction@ogooue.ga")
    check("STARTTLS est demandé quand il est annoncé",
          any(o.upper().startswith("STARTTLS") for o in relais.ordres),
          str(relais.ordres[:3]))
    check("un STARTTLS refusé fait échouer l'envoi, sans repli en clair",
          not r.ok and "TLS" in (r.motif + r.detail), f"{r.motif} {r.detail}")
    relais.stop()

    print("\n=== AUTHENTIFICATION ===")
    relais = FauxRelais()
    relais.start()
    cfg = _cfg(relais, utilisateur="boite", mot_de_passe="secret")
    r = smtp_out.envoyer(cfg, msg, "direction@ogooue.ga")
    check("l'authentification est demandée quand un compte est fourni",
          any(o.upper().startswith("AUTH") for o in relais.ordres),
          str(relais.ordres[:5]))
    check("l'envoi authentifié aboutit", r.ok, r.motif)
    relais.stop()

    relais = FauxRelais({"authentification_refusee": True})
    relais.start()
    r = smtp_out.envoyer(_cfg(relais, utilisateur="boite", mot_de_passe="faux"),
                         msg, "direction@ogooue.ga")
    check("un mot de passe refusé est dit clairement",
          not r.ok and "authentification" in r.motif, r.motif)
    relais.stop()

    print("\n=== PANNES DÉCLARÉES, PAS SUBIES ===")
    relais = FauxRelais({"destinataire_refuse": True})
    relais.start()
    r = smtp_out.envoyer(_cfg(relais), msg, "direction@ogooue.ga")
    check("un destinataire rejeté est dit clairement",
          not r.ok and "destinataire" in r.motif, r.motif)
    relais.stop()

    relais = FauxRelais({"expediteur_refuse": True})
    relais.start()
    r = smtp_out.envoyer(_cfg(relais), msg, "direction@ogooue.ga")
    check("un expéditeur rejeté est dit clairement",
          not r.ok and "expéditeur" in r.motif, r.motif)
    relais.stop()

    relais = FauxRelais({"refus_data": True})
    relais.start()
    r = smtp_out.envoyer(_cfg(relais), msg, "direction@ogooue.ga")
    check("un message refusé à l'émission est dit clairement",
          not r.ok and "refusé" in r.motif, r.motif)
    relais.stop()

    # port fermé : le cas le plus fréquent en production (pare-feu)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port_ferme = s.getsockname()[1]
    s.close()
    cfg = {"configure": True, "hote": "127.0.0.1", "port": port_ferme,
           "securite": "auto", "utilisateur": "", "mot_de_passe": "",
           "expediteur": "contrats@ged.entreprise.ga", "delai": 3}
    r = smtp_out.envoyer(cfg, msg, "direction@ogooue.ga")
    check("un relais injoignable est dit clairement",
          not r.ok and "injoignable" in r.motif, r.motif)

    cfg_absent = {"configure": False, "message": "relais non configuré"}
    r = smtp_out.envoyer(cfg_absent, msg, "direction@ogooue.ga")
    check("l'absence de relais n'est pas un faux succès",
          not r.ok and "configur" in r.motif, r.motif)

    print("\n=== GARDE-FOUS ANTI-BOUCLE ===")
    interdits = ["no-reply@ogooue.ga", "noreply@ogooue.ga", "MAILER-DAEMON@ogooue.ga",
                 "postmaster@ogooue.ga", "ne-pas-repondre@ogooue.ga",
                 "robot@ogooue.ga", "bounces@ogooue.ga"]
    for a in interdits:
        ok, motif = smtp_out.destinataire_acceptable(a, "contrats@ged.entreprise.ga")
        check(f"pas d'accusé à {a}", not ok, motif)
    for a in ["direction@ogooue.ga", "jean.dupont@ogooue.ga", "accueil@ogooue.ga"]:
        ok, motif = smtp_out.destinataire_acceptable(a, "contrats@ged.entreprise.ga")
        check(f"accusé possible à {a}", ok, motif)
    ok, motif = smtp_out.destinataire_acceptable("contrats@ged.entreprise.ga",
                                                 "contrats@ged.entreprise.ga")
    check("le bureau ne s'écrit pas à lui-même", not ok, motif)

    for entete, libelle in (({"auto-submitted": "auto-replied"}, "Auto-Submitted"),
                            ({"precedence": "bulk"}, "Precedence"),
                            ({"x-autoreply": "yes"}, "X-Autoreply")):
        refus = smtp_out.empeche_par_entete({"entetes": entete})
        check(f"un message marqué {libelle} ne reçoit pas d'accusé", bool(refus), refus)

    print("\n=== TRANSACTION COMPLÈTE : LE MESSAGE PART ===")
    relais = FauxRelais()
    relais.start()
    cfg = _cfg(relais)
    msg2 = smtp_out.composer(cfg, "direction@ogooue.ga", "Facture 2026-118", [])
    r = smtp_out.envoyer(cfg, msg2, "direction@ogooue.ga")
    corps = corps_recu(relais.message)
    check("un message sans pièce dit qu'il n'y avait rien à enregistrer",
          "Aucune pièce jointe exploitable" in corps, corps[:100])
    check("aucune référence n'est inventée quand il n'y en a pas",
          "Référence :" not in corps)
    check("l'envoi aboutit", r.ok, r.motif)
    relais.stop()

    print("\n" + "=" * 58)
    print(f"RÉSULTAT : {len(PASS)} réussis · {len(FAIL)} échoués")
    if FAIL:
        print("Échecs : " + ", ".join(FAIL))
    print("=" * 58)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
