#!/usr/bin/env python3
"""Vérifie le dialogue IMAP réel, contre un serveur simulé.

    python3 pilot/test_imap.py

Le point de départ est un constat honnête : un client IMAP qui « marche » contre
un serveur fictif bienveillant peut échouer contre Dovecot. On ne prétend donc
pas valider la compatibilité — on vérifie que les ordres émis sont conformes à
la RFC 3501 et que la politique de reprise (ne pas marquer lu un message dont
le traitement a échoué) est réellement appliquée.
"""
import importlib.util
import os
import socket
import sys
import threading

APP_DIR = os.path.dirname(os.path.abspath(__file__))


def _charger(nom, fichier):
    spec = importlib.util.spec_from_file_location(nom, os.path.join(APP_DIR, fichier))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mailbox = _charger("keli_mailbox", "mailbox.py")

PASS, FAIL = [], []


def check(nom, cond, detail=""):
    (PASS if cond else FAIL).append(nom)
    print(("  ✓ " if cond else "  ✗ ") + nom + (f"  [{detail}]" if detail else ""))


MESSAGE = b"""From: "Societe Ogooue" <direction@ogooue.ga>\r
To: contras@ged.entreprise.ga\r
Subject: =?utf-8?q?Dossier_d=27agr=C3=A9ment?=\r
Message-ID: <uid-1@ogooue.ga>\r
Date: Mon, 01 Dec 2026 09:15:00 +0100\r
MIME-Version: 1.0\r
Content-Type: multipart/mixed; boundary="B"\r
\r
--B\r
Content-Type: text/plain; charset=utf-8\r
\r
Bonjour, voici le dossier.\r
--B\r
Content-Type: application/pdf\r
Content-Disposition: attachment; filename="dossier.pdf"\r
Content-Transfer-Encoding: base64\r
\r
JVBERi0xLjQK\r
--B--\r
"""


class FauxServeur(threading.Thread):
    """Serveur IMAP minimal, piloté par un scénario.

    `reponses` est la suite de statuts renvoyés aux SEARCH successifs
    (permet de simuler une coupure au milieu d'une relève).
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
        self.marques_lus = []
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
            except Exception as exc:      # le test dira ce qui a cassé
                self.erreur = f"{type(exc).__name__}: {exc}"
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    def _session(self, conn):
        conn.sendall(b"* OK KELI faux serveur pret\r\n")
        tampon = b""
        while not self._stop.is_set():
            donnees = conn.recv(65536)
            if not donnees:
                return
            tampon += donnees
            while b"\r\n" in tampon:
                ligne, _, tampon = tampon.partition(b"\r\n")
                if not ligne:
                    continue
                self._traiter(conn, ligne)

    def _traiter(self, conn, ligne: bytes):
        texte = ligne.decode("utf-8", "replace")
        self.ordres.append(texte)
        morceaux = texte.split()
        if len(morceaux) < 2:
            return
        etiquette, commande = morceaux[0], morceaux[1].upper()

        if commande == "CAPABILITY":
            conn.sendall(b"* CAPABILITY IMAP4rev1\r\n")
            conn.sendall(f"{etiquette} OK termine\r\n".encode())
        elif commande == "LOGIN":
            if self.scenario.get("authentification_refusee"):
                conn.sendall(f"{etiquette} NO identifiants refuses\r\n".encode())
            else:
                conn.sendall(f"{etiquette} OK connecte\r\n".encode())
        elif commande == "SELECT":
            if self.scenario.get("dossier_absent"):
                conn.sendall(f"{etiquette} NO dossier introuvable\r\n".encode())
            else:
                conn.sendall(b"* 1 EXISTS\r\n")
                conn.sendall(f"{etiquette} OK [READ-WRITE] selectionne\r\n".encode())
        elif commande == "UID":
            sous = morceaux[2].upper() if len(morceaux) > 2 else ""
            if sous == "SEARCH":
                if self.scenario.get("recherche_echoue"):
                    conn.sendall(f"{etiquette} NO recherche impossible\r\n".encode())
                else:
                    conn.sendall(b"* SEARCH 1\r\n")
                    conn.sendall(f"{etiquette} OK termine\r\n".encode())
            elif sous == "FETCH":
                conn.sendall(b"* 1 FETCH (UID 1 BODY[] {" +
                             str(len(MESSAGE)).encode() + b"}\r\n")
                conn.sendall(MESSAGE)
                conn.sendall(b")\r\n")
                conn.sendall(f"{etiquette} OK termine\r\n".encode())
            elif sous == "STORE":
                self.marques_lus.append(texte)
                conn.sendall(f"{etiquette} OK termine\r\n".encode())
            else:
                conn.sendall(f"{etiquette} BAD inconnu\r\n".encode())
        elif commande == "CLOSE" or commande == "LOGOUT":
            if commande == "LOGOUT":
                conn.sendall(b"* BYE au revoir\r\n")
            conn.sendall(f"{etiquette} OK termine\r\n".encode())
        else:
            conn.sendall(f"{etiquette} BAD commande non geree\r\n".encode())


def _client(serveur, traiter, **kw):
    return mailbox.BoiteEntrante(
        "127.0.0.1", "agent", "secret", traiter,
        dossier="INBOX", intervalle=999, ssl=False, port=serveur.port, **kw)


def main():
    print("\n=== DIALOGUE IMAP CONFORME ===")
    traites = []

    def traiter(message):
        traites.append(message)
        return {"documents": ["KELI-2026-000001"], "ignore": False, "motif": ""}

    serveur = FauxServeur()
    serveur.start()
    bilan = _client(serveur, traiter).relever()

    check("la relève aboutit", bilan["messages"] == 1, f"{bilan['messages']} message(s)")
    check("le message est analysé", len(traites) == 1)
    check("l'expéditeur est extrait", traites[0]["expediteur"] == "direction@ogooue.ga",
          traites[0]["expediteur"])
    check("le Message-ID est conservé",
          traites[0]["message_id"] == "<uid-1@ogooue.ga>", traites[0]["message_id"])
    check("la pièce jointe est décodée",
          len(traites[0]["pieces"]) == 1 and
          traites[0]["pieces"][0]["filename"] == "dossier.pdf",
          traites[0]["pieces"][0]["filename"] if traites[0]["pieces"] else "aucune")
    check("la pièce jointe est intacte",
          traites[0]["pieces"] and traites[0]["pieces"][0]["data"].startswith(b"%PDF"))

    ordres = " | ".join(serveur.ordres)
    check("LOGIN est émis", any("LOGIN" in o and "agent" in o for o in serveur.ordres), serveur.ordres[1][:40] if len(serveur.ordres) > 1 else "")
    check("SEARCH porte sur les non-lus", any("UNSEEN" in o for o in serveur.ordres))
    check("FETCH emploie BODY.PEEK (ne marque pas lu à la lecture)",
          any("BODY.PEEK" in o for o in serveur.ordres))
    check("le message n'est marqué lu qu'après traitement",
          len(serveur.marques_lus) == 1, f"{len(serveur.marques_lus)} STORE")
    check("le client se déconnecte proprement",
          any("LOGOUT" in o for o in serveur.ordres))
    serveur.stop()

    print("\n=== REPRISE : un échec ne doit pas perdre le message ===")

    def traiter_ok(message):
        return {"documents": ["x"], "ignore": False}

    def traiter_en_echec(message):
        return {"erreur": "base indisponible"}

    serveur2 = FauxServeur()
    serveur2.start()
    client2 = _client(serveur2, traiter_en_echec)
    bilan2 = client2.relever()
    check("l'échec est remonté", bilan2["erreurs"] == 1, f"{bilan2['erreurs']} erreur(s)")
    check("le message reste non lu (aucun STORE \\Seen)",
          len(serveur2.marques_lus) == 0, f"{len(serveur2.marques_lus)} STORE")
    check("le bilan porte le motif", bilan2["details"][0].get("erreur") == "base indisponible",
          str(bilan2["details"][0].get("erreur")))
    serveur2b = FauxServeur({"authentification_refusee": True})
    serveur2b.start()
    client2b = _client(serveur2b, traiter_ok)
    try:
        client2b.relever()
    except Exception:
        pass
    check("un incident de relève reste visible dans l'état",
          bool(client2b.etat()["dernier_erreur"]), str(client2b.etat()["dernier_erreur"])[:44])
    serveur2b.stop()
    serveur2.stop()

    print("\n=== PANNES DÉCLARÉES, PAS SUBIES ===")

    for cas, scenario, motif in [
        ("identifiants refusés", {"authentification_refusee": True}, "authentification"),
        ("dossier inexistant", {"dossier_absent": True}, "sélection"),
        ("recherche impossible", {"recherche_echoue": True}, "recherche"),
    ]:
        serveur3 = FauxServeur(scenario)
        serveur3.start()
        client3 = _client(serveur3, traiter_ok)
        try:
            client3.relever()
            leve = False
        except Exception as exc:
            leve = True
            message = f"{type(exc).__name__}: {exc}"
        check(f"{cas} → exception explicite", leve,
              message[:56] if leve else "aucune exception")
        serveur3.stop()

    print("\n=== CE QUI ENTRE, CE QUI RESTE DEHORS ===")
    message = mailbox.decoder_message(MESSAGE)
    retenues, refus = mailbox.choisir_pieces(message)
    check("une pièce PDF est retenue", len(retenues) == 1)
    gros = {"pieces": [{"filename": "enorme.pdf", "data": b"x" * (41 * 1024 * 1024),
                        "ctype": "application/pdf"}]}
    retenues2, refus2 = mailbox.choisir_pieces(gros)
    check("une pièce au-delà de la limite est écartée et motivée",
          not retenues2 and "limite" in refus2[0], refus2[0] if refus2 else "")
    piege = {"pieces": [{"filename": "../../etc/passwd", "data": b"x",
                         "ctype": "text/plain"}]}
    retenues3, _ = mailbox.choisir_pieces(piege)
    check("la traversée de chemin est neutralisée",
          retenues3 and "/" not in retenues3[0]["filename"],
          retenues3[0]["filename"] if retenues3 else "")

    print("\n" + "=" * 58)
    print(f"RÉSULTAT : {len(PASS)} réussis · {len(FAIL)} échoués")
    if FAIL:
        print("Échecs : " + ", ".join(FAIL))
    print("=" * 58)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
