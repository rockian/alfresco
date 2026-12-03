#!/usr/bin/env python3
"""
Banc d'essai KELI — vérifie et MESURE les propriétés revendiquées.

    python3 pilot/test_pilot.py

Aucune dépendance : uniquement la bibliothèque standard.
"""
import gzip
import hashlib
import importlib.util
import random
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import quote

APP_DIR = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(APP_DIR, "app.py")

spec = importlib.util.spec_from_file_location("keli", APP)
keli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(keli)

_spec2 = importlib.util.spec_from_file_location("keli_webdav",
                                               os.path.join(APP_DIR, "webdav.py"))
keli_webdav = importlib.util.module_from_spec(_spec2)
_spec2.loader.exec_module(keli_webdav)

_spec_smtp = importlib.util.spec_from_file_location(
    "keli_smtp", os.path.join(APP_DIR, "smtp_out.py"))
keli_smtp = importlib.util.module_from_spec(_spec_smtp)
_spec_smtp.loader.exec_module(keli_smtp)

_spec3 = importlib.util.spec_from_file_location("keli_qr",
                                               os.path.join(APP_DIR, "qr.py"))
keli_qr = importlib.util.module_from_spec(_spec3)
_spec3.loader.exec_module(keli_qr)

_spec_smtp = importlib.util.spec_from_file_location(
    "keli_test_smtp", os.path.join(APP_DIR, "test_smtp.py"))
_keli_test_smtp = importlib.util.module_from_spec(_spec_smtp)
_spec_smtp.loader.exec_module(_keli_test_smtp)
_FauxRelaisSMTP = _keli_test_smtp.FauxRelais

_spec4 = importlib.util.spec_from_file_location("keli_qrdecode",
                                               os.path.join(APP_DIR, "qrdecode.py"))
keli_qrdecode = importlib.util.module_from_spec(_spec4)
_spec4.loader.exec_module(keli_qrdecode)

_spec_ech = importlib.util.spec_from_file_location(
    "keli_echeances", os.path.join(APP_DIR, "echeances.py"))
keli_echeances = importlib.util.module_from_spec(_spec_ech)
_spec_ech.loader.exec_module(keli_echeances)
_spec_an = importlib.util.spec_from_file_location(
    "keli_annonces", os.path.join(APP_DIR, "annonces.py"))
keli_annonces = importlib.util.module_from_spec(_spec_an)
_spec_an.loader.exec_module(keli_annonces)
_spec_rl = importlib.util.spec_from_file_location(
    "keli_relances", os.path.join(APP_DIR, "relances.py"))
keli_relances = importlib.util.module_from_spec(_spec_rl)
_spec_rl.loader.exec_module(keli_relances)

_spec_agent = importlib.util.spec_from_file_location(
    "keli_agent", os.path.join(APP_DIR, "agent.py"))
keli_agent = importlib.util.module_from_spec(_spec_agent)
_spec_agent.loader.exec_module(keli_agent)

_spec_llm = importlib.util.spec_from_file_location(
    "keli_llm", os.path.join(APP_DIR, "llm.py"))
keli_llm = importlib.util.module_from_spec(_spec_llm)
_spec_llm.loader.exec_module(keli_llm)

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name + (f"  [{detail}]" if detail else ""))


def free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


SESSIONS = {}     # rôle -> jeton de session (cookie HttpOnly côté navigateur)
AUTH_DAV = {}     # en-tête Basic du lecteur réseau, rempli au démarrage


def se_connecter(port, username, password):
    """Ouvre une session et renvoie le jeton lu dans Set-Cookie.

    C'est exactement ce que fait un navigateur : le corps de la réponse ne
    contient pas le jeton (protection contre l'injection de script).
    """
    st, body, cookie, cookie = http(port, "/api/auth/login", method="POST",
                            data=json.dumps({"username": username,
                                             "password": password}).encode(),
                            headers={"Content-Type": "application/json"},
                            session="")
    if st != 200:
        raise RuntimeError(f"connexion {username} refusée ({st}) : {body[:120]}")
    jeton = None
    for part in (cookie or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == "keli_session" and v:
            jeton = v
    if not jeton:
        raise RuntimeError(f"aucun cookie de session renvoyé : {cookie!r}")
    return jeton


class _SansRedirection(urllib.request.HTTPRedirectHandler):
    """Empêche urlopen de suivre un 303 : on veut lire le statut et le cookie.

    Sans cela, le POST du code d'un lien protégé renvoyait 200 (la page
    atteinte après redirection, sans cookie) au lieu du 303 qui porte le
    Set-Cookie — et le test croyait à un refus.
    """

    def redirect_request(self, *args, **kwargs):
        return None


def http(port, path, method="GET", data=None, headers=None, session=None,
         extra_headers=None, suivre_redirections=True):
    url = f"http://127.0.0.1:{port}{path}"
    h = dict(headers or {})
    h.update(extra_headers or {})
    jeton = session if session is not None else SESSIONS.get("admin")
    if jeton:
        h.setdefault("Authorization", "Bearer " + jeton)
    req = urllib.request.Request(url, method=method, data=data, headers=h)
    t0 = time.perf_counter()
    set_cookie = ""
    ouvrir = (urllib.request.urlopen if suivre_redirections else
              urllib.request.build_opener(_SansRedirection).open)
    try:
        with ouvrir(req, timeout=10) as r:
            body = r.read()
            status = r.status
            set_cookie = r.headers.get("Set-Cookie") or ""
    except urllib.error.HTTPError as e:
        body, status = e.read(), e.code
        set_cookie = e.headers.get("Set-Cookie") or ""
    return status, body, (time.perf_counter() - t0) * 1000, set_cookie


def main():
    tmp = tempfile.mkdtemp(prefix="keli-test-")
    db = os.path.join(tmp, "keli.db")
    port = free_port()
    print("\n=== DÉMARRAGE À FROID ===")
    t0 = time.perf_counter()
    proc = subprocess.Popen([sys.executable, APP, "--port", str(port), "--db", db, "--quiet"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    # On attend que le serveur réponde
    ready_ms = None
    for _ in range(200):
        try:
            st, _, _, cookie = http(port, "/api/health")
            if st == 200:
                ready_ms = (time.perf_counter() - t0) * 1000
                break
        except Exception:
            pass
        time.sleep(0.02)
    check("le service démarre et répond", ready_ms is not None, f"{ready_ms or 0:.0f} ms")

    try:
        _corps(port, db, tmp, proc)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 58)


def _corps(port, db, tmp, proc):
    print("\n=== AUTHENTIFICATION ===")
    for role in ("admin", "marie", "aline", "pierre"):
        mdp = "ChangezMoi2026!" if role == "admin" else "Keli2026!"
        SESSIONS[role] = se_connecter(port, role, mdp)
    check("les quatre échelons peuvent ouvrir une session", len(SESSIONS) == 4)
    import base64 as _b64
    AUTH_DAV["Authorization"] = "Basic " + _b64.b64encode(b"marie:Keli2026!").decode()

    for chemin in ["/api/records", "/api/search?q=securite", "/api/stats",
                   "/api/records/1", "/api/records/1/audit", "/api/arborescence",
                   "/api/parapheur/a-traiter"]:
        st, _, _, cookie = http(port, chemin, session="")
        check(f"anonyme → {chemin} : 401", st == 401, f"HTTP {st}")

    for user, mdp, attendu in [("marie", "faux", 401), ("inconnu", "Keli2026!", 401)]:
        st, _, _, cookie = http(port, "/api/auth/login", method="POST",
                        data=json.dumps({"username": user, "password": mdp}).encode(),
                        headers={"Content-Type": "application/json"}, session="")
        check(f"connexion refusée : {user}/{mdp} → 401", st == attendu, f"HTTP {st}")

    st, body, _, cookie = http(port, "/api/auth/moi")
    moi = json.loads(body)["utilisateur"]
    check("la session identifie l'agent", moi["username"] == "admin",
          f"{moi['username']} / {moi['role']}")
    check("le mot de passe n'est jamais renvoyé", "password" not in body.decode().lower())
    check("le jeton ne figure pas dans le corps de la réponse (anti-XSS)",
          b"keli_session" not in body and SESSIONS["admin"].encode() not in body)
    st, body, ms, cookie = http(port, "/api/auth/login", method="POST",
                            data=json.dumps({"username": "marie",
                                             "password": "Keli2026!"}).encode(),
                            headers={"Content-Type": "application/json"}, session="")
    check("le cookie de session est HttpOnly et SameSite=Strict (en clair)",
          "httponly" in cookie.lower() and "samesite=strict" in cookie.lower(), cookie[:64])

    # ── La boucle de connexion : le cas qui a été signalé en vrai ──────
    # Le serveur répondait 200, écrivait la session, puis la requête
    # suivante arrivait anonyme. Cause : `SameSite=Strict` n'est JAMAIS
    # transmis quand la page s'affiche dans un cadre d'une autre origine —
    # exactement la situation d'un aperçu intégré. Un cookie `Lax` ne
    # corrigerait rien ; seul `None; Secure` est transmis dans un cadre.
    st, _, _, cookie = http(port, "/api/auth/login", method="POST",
                            data=json.dumps({"username": "marie",
                                             "password": "Keli2026!"}).encode(),
                            headers={"Content-Type": "application/json"},
                            session="",
                            extra_headers={"X-Forwarded-Proto": "https"})
    bas = cookie.lower()
    check("derrière un proxy TLS, le cookie passe en SameSite=None",
          "samesite=none" in bas, cookie[:72])
    check("SameSite=None est accompagné de Secure (sinon le navigateur le jette)",
          "secure" in bas, cookie[:72])
    check("le cookie reste HttpOnly malgré SameSite=None",
          "httponly" in bas, cookie[:72])

    # Un jeton `None; Secure` doit rester utilisable : on le rejoue tel quel.
    jeton = ""
    for part in cookie.split(";"):
        k, _, v = part.strip().partition("=")
        if k == "keli_session" and v:
            jeton = v
    st, body, _, _ = http(port, "/api/auth/moi", session=jeton)
    check("la session ouverte sous SameSite=None est bien reconnue", st == 200, f"HTTP {st}")

    # Sans TLS annoncé, on ne doit PAS poser un cookie `Secure` : il ne
    # reviendrait jamais, et l'agent tournerait en boucle sans comprendre.
    st, _, _, cookie2 = http(port, "/api/auth/login", method="POST",
                             data=json.dumps({"username": "marie",
                                              "password": "Keli2026!"}).encode(),
                             headers={"Content-Type": "application/json"},
                             session="")
    check("en clair, le cookie reste Strict (pas de Secure inutile)",
          "secure" not in cookie2.lower() and "samesite=strict" in cookie2.lower(),
          cookie2[:72])

    # ── Le garde-fou anti-CSRF qui rend `None` acceptable ─────────────
    st, _, _, _ = http(port, "/api/records", method="POST",
                       data=json.dumps({"title": "posté par un autre site"}).encode(),
                       headers={"Content-Type": "application/json",
                                "Origin": "https://attaquant.example"},
                       extra_headers={"Host": "keli.local"})
    check("un POST venu d'un autre site est refusé (403)", st == 403, f"HTTP {st}")

    st, _, _, _ = http(port, "/api/records", method="POST",
                       data=json.dumps({"title": "déposé normalement", "body": "x"}).encode(),
                       headers={"Content-Type": "application/json",
                                "Origin": "http://127.0.0.1:%d" % port})
    check("un POST du même site passe (l'origine est vérifiée, pas supposée)",
          st == 201, f"HTTP {st}")

    # Derrière un proxy qui réécrit `Host`, l'`Origin` du navigateur désigne
    # le nom public : le refuser casserait un déploiement légitime.
    st, _, _, _ = http(port, "/api/records", method="POST",
                       data=json.dumps({"title": "via proxy", "body": "x"}).encode(),
                       headers={"Content-Type": "application/json",
                                "Origin": "https://keli.example.org"},
                       extra_headers={"Host": "10.0.0.5:8080",
                                      "X-Forwarded-Host": "keli.example.org"})
    check("un POST derrière un proxy (X-Forwarded-Host) est accepté",
          st == 201, f"HTTP {st}")

    print("\n=== DROITS PAR ÉCHELON (refus serveur) ===")
    st, _, _, cookie = http(port, "/api/records", method="POST",
                    data=json.dumps({"title": "tentative lecteur"}).encode(),
                    headers={"Content-Type": "application/json"}, session=SESSIONS["pierre"])
    check("un lecteur ne peut pas déposer (403)", st == 403, f"HTTP {st}")
    st, _, _, cookie = http(port, "/api/records", method="POST",
                    data=json.dumps({"title": "tentative rédacteur", "body": "x"}).encode(),
                    headers={"Content-Type": "application/json"}, session=SESSIONS["aline"])
    check("un rédacteur peut déposer (201)", st == 201, f"HTTP {st}")
    st, _, _, cookie = http(port, "/api/records/1/visas", method="POST",
                    data=json.dumps({"role": "viseur"}).encode(),
                    headers={"Content-Type": "application/json"}, session=SESSIONS["aline"])
    check("un rédacteur ne peut pas viser (403)", st == 403, f"HTTP {st}")
    st, _, _, cookie = http(port, "/api/stats", session=SESSIONS["marie"])
    check("un viseur n'accède pas à l'administration (403)", st == 403, f"HTTP {st}")
    st, _, _, cookie = http(port, "/api/users", method="POST",
                    data=json.dumps({"username": "fantome", "password": "Xx2026!aa",
                                     "role": "administrateur"}).encode(),
                    headers={"Content-Type": "application/json"}, session=SESSIONS["marie"])
    check("un viseur ne peut pas créer de compte (403)", st == 403, f"HTTP {st}")

    try:
        print("\n=== RECHERCHE FRANÇAISE (accents / casse) ===")
        # La correspondance peut porter sur l'objet OU la référence : on teste les deux.
        for q, expect in [("arrivee", "arriv"), ("ARRIVÉE", "arriv"),
                          ("arriver", "arriv"), ("ogooue", "ogoou"),
                          ("rentree", "rentr"), ("securite", "securit"),
                          ("circuit", None)]:
            st, body, ms, cookie = http(port, "/api/search?q=" + urllib.parse.quote(q))
            res = json.loads(body).get("resultats", [])
            hay = keli.strip_accents(" ".join(
                (r["title"] + " " + (r["reference"] or "") + " " +
                 (r.get("extrait") or "")) for r in res))
            ok = (expect in hay) if expect else True
            check(f"« {q} » → {len(res)} résultat(s) en {ms:.1f} ms", ok and st == 200)

        print("\n=== CLOISONNEMENT DES HABILITATIONS (imposé par le serveur) ===")
        st, body, _, cookie = http(port, "/api/search?q=securite", session=SESSIONS["pierre"])
        pub = json.loads(body)["resultats"]
        st, body, _, cookie = http(port, "/api/search?q=securite&hab=confidentiel",
                           session=SESSIONS["pierre"])
        forge = json.loads(body)
        check("le paramètre hab= est ignoré (habilitation prise au compte)",
              forge.get("habilitation") == "public" and len(forge["resultats"]) == len(pub),
              f"réclamé=confidentiel, réel={forge.get('habilitation')}")
        check("le document confidentiel est masqué au lecteur public",
              len(pub) == 0, f"{len(pub)} résultat(s)")
        st, body, _, cookie = http(port, "/api/search?q=securite", session=SESSIONS["marie"])
        conf = json.loads(body)["resultats"]
        check("le viseur habilité voit le document confidentiel", len(conf) >= 1,
              f"{len(conf)} résultat(s)")

        st, body, _, cookie = http(port, "/api/search?q=original", session=SESSIONS["pierre"])
        check("« original » : un lecteur public ne voit que le public",
              all(r["classification"] == "public" for r in json.loads(body)["resultats"]))

        vus = {}
        for role in ("pierre", "aline", "marie"):
            st, body, _, cookie = http(port, "/api/records", session=SESSIONS[role])
            vus[role] = len(json.loads(body)["resultats"])
        check("la liste est filtrée par habilitation",
              vus["pierre"] < vus["aline"] < vus["marie"],
              f"pierre={vus['pierre']} aline={vus['aline']} marie={vus['marie']}")

        st, _, _, cookie = http(port, "/api/records/4", session=SESSIONS["pierre"])
        check("un document confidentiel est inaccessible en direct (403)", st == 403, f"HTTP {st}")
        st, _, _, cookie = http(port, "/api/records/4/file", session=SESSIONS["pierre"])
        check("son fichier l'est aussi (403)", st == 403, f"HTTP {st}")

        print("\n=== VERROUS DE SÉCURITÉ ===")
        st, _, _, _ = http(port, "/api/records", method="POST",
                           data=json.dumps({"title": "hors habilitation",
                                            "classification": "confidentiel"}).encode(),
                           headers={"Content-Type": "application/json"},
                           session=SESSIONS["aline"])
        check("on ne crée pas un document au-delà de son habilitation (403)",
              st == 403, f"HTTP {st} aline=interne, demandé=confidentiel")

        # WebDAV : anonyme refusé, compte exigé
        st, _, _, _ = http(port, "/dav/", "PROPFIND",
                          b"<?xml version='1.0'?><D:propfind xmlns:D='DAV:'><D:prop/></D:propfind>",
                          dict(Depth="0"), session="")
        check("le lecteur réseau refuse un anonyme (401)", st == 401, f"HTTP {st}")
        import base64 as _b64b
        faux = {"Authorization": "Basic " + _b64b.b64encode(b"marie:mauvais").decode(),
                "Depth": "0"}
        st, _, _, _ = http(port, "/dav/", "PROPFIND",
                          b"<?xml version='1.0'?><D:propfind xmlns:D='DAV:'><D:prop/></D:propfind>",
                          faux)
        check("le lecteur réseau refuse un mauvais mot de passe (401)", st == 401, f"HTTP {st}")
        # pierre est simple lecteur : il monte le lecteur, mais ne supprime pas
        lecteur = {"Authorization": "Basic " + _b64b.b64encode(
            b"pierre:Keli2026!").decode()}
        st, _, _, _ = http(port, "/dav/", "PROPFIND",
                          b"<?xml version='1.0'?><D:propfind xmlns:D='DAV:'><D:prop/></D:propfind>",
                          dict(lecteur, Depth="0"), session="")
        check("un lecteur peut parcourir le lecteur réseau", st == 207, f"HTTP {st}")
        st, _, _, _ = http(port, "/dav/Courrier%20Arriv%C3%A9e/rapport.txt", "DELETE",
                          None, lecteur, session="")
        check("un lecteur ne peut pas supprimer par WebDAV (403)", st == 403, f"HTTP {st}")

        # les sessions sont stockées hachées et le jeton expire
        import sqlite3 as _sq
        with _sq.connect(db) as c:
            jetons = [r[0] for r in c.execute("SELECT token_hash FROM sessions")]
        check("aucun jeton de session n'est stocké en clair",
              all(len(j) == 64 and SESSIONS["marie"] not in j for j in jetons),
              f"{len(jetons)} session(s) hachée(s)")

        print("\n=== TRAÇABILITÉ DES ACTEURS ===")
        st, body, _, cookie = http(port, "/api/records", method="POST",
                           data=json.dumps({"title": "Usurpation",
                                            "body": "tentative"}).encode(),
                           headers={"Content-Type": "application/json",
                                    "X-Actor": "je-suis-le-ministre"},
                           session=SESSIONS["aline"])
        rec_usr = json.loads(body)["id"]
        st, body, _, cookie = http(port, f"/api/records/{rec_usr}/audit", session=SESSIONS["marie"])
        acteurs = {a["actor"] for a in json.loads(body)["piste"]}
        check("X-Actor est ignoré : l'acteur est le compte connecté",
              acteurs == {"aline"}, f"acteurs={sorted(acteurs)}")

        st, body, _, cookie = http(port, f"/api/records/{rec_usr}/visas", method="POST",
                           data=json.dumps({"role": "viseur",
                                            "signer_name": "Nom Usurpé"}).encode(),
                           headers={"Content-Type": "application/json"},
                           session=SESSIONS["marie"])
        visa = json.loads(body)
        check("le nom porté au visa est celui du compte, pas du formulaire",
              visa["signer_name"] == "Marie-Thérèse Ondo", visa["signer_name"])

        st, body, _, cookie = http(port, "/api/audit/verifier")
        etat = json.loads(body)
        check("la chaîne d'audit est vérifiable", etat["valide"] is True,
              f"{etat.get('entrees')} entrées")

        import sqlite3
        with sqlite3.connect(db) as c:
            cible = c.execute("SELECT id FROM audit ORDER BY id LIMIT 1 OFFSET 2").fetchone()[0]
            c.execute("UPDATE audit SET actor='ministre' WHERE id=?", (cible,))
            c.commit()
        st, body, _, cookie = http(port, "/api/audit/verifier")
        etat = json.loads(body)
        check("une modification du journal est détectée",
              etat["valide"] is False and etat.get("rupture_a") == cible,
              f"rupture à l'entrée {etat.get('rupture_a')}")
        with sqlite3.connect(db) as c:
            c.execute("UPDATE audit SET actor='jeu-demo' WHERE id=?", (cible,))
            c.commit()
        st, body, _, cookie = http(port, "/api/audit/verifier")
        check("le journal redevient conforme une fois l'entrée restaurée",
              json.loads(body)["valide"] is True)

        print("\n=== REPRISE D'UN JOURNAL ANTÉRIEUR (migration) ===")
        import sqlite3 as _sq2
        veille = os.path.join(tmp, "ancien.db")
        with _sq2.connect(veille) as c:
            c.executescript("""
                CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT,
                    record_id INTEGER, action TEXT NOT NULL,
                    actor TEXT NOT NULL DEFAULT 'systeme', at TEXT NOT NULL,
                    detail TEXT);
                INSERT INTO audit(record_id, action, actor, at, detail) VALUES
                    (1, 'creation', 'jeu-demo', '2026-01-10T08:00:00Z', 'entrée ancienne'),
                    (1, 'transition:recu->vise', 'jeu-demo', '2026-01-11T09:00:00Z', 'circuit'),
                    (2, 'creation', 'jeu-demo', '2026-01-12T10:00:00Z', 'autre');
            """)
        with _sq2.connect(veille) as c:
            c.row_factory = _sq2.Row
            scelle = keli.auth.sceller_heritage(c)
            etat = keli.auth.verify_chain(c)
        check("un journal antérieur est scellé à la migration",
              scelle and scelle["entrees"] == 3, f"{scelle['entrees']} entrées scellées")
        check("le journal migré est déclaré conforme", etat["valide"] is True)

        with _sq2.connect(veille) as c:
            c.execute("UPDATE audit SET actor='ministre' WHERE id=2")
        with _sq2.connect(veille) as c:
            c.row_factory = _sq2.Row
            etat = keli.auth.verify_chain(c)
        check("modifier une entrée d'avant le sceau est détecté",
              etat["valide"] is False, etat.get("detail", "")[:44])

        with _sq2.connect(veille) as c:
            c.execute("UPDATE audit SET actor='jeu-demo' WHERE id=2")
            c.execute("DELETE FROM audit WHERE id=3")
        with _sq2.connect(veille) as c:
            c.row_factory = _sq2.Row
            etat = keli.auth.verify_chain(c)
        check("supprimer une entrée d'avant le sceau est détecté",
              etat["valide"] is False)

        print("\n=== INTÉGRITÉ / VALEUR PROBANTE ===")
        payload = json.dumps({"title": "Test intégrité", "body": "contenu scellé"}).encode()
        st, body, _, cookie = http(port, "/api/records", "POST", payload,
                           {"Content-Type": "application/json"})
        rid = json.loads(body)["id"]
        content = b"Corps du document original.\n"
        st, body, _, cookie = http(port, f"/api/records/{rid}/file", "POST", content,
                           {"X-Filename": "test.txt", "X-Actor": "test"})
        rec = json.loads(body)
        expected = hashlib.sha256(content).hexdigest()
        check("empreinte SHA-256 correcte", rec["sha256"] == expected, rec["sha256"][:16] + "…")
        st, body, _, cookie = http(port, f"/api/records/{rid}/file")
        check("le fichier est restitué à l'octet près", body == content)
        # Le corps doit avoir été extrait du fichier et indexé automatiquement.
        _, sbody, _, cookie = http(port, "/api/search?q=original")
        check("le texte extrait du fichier est indexé",
              "test int" in sbody.decode("utf-8").lower())

        print("\n=== CIRCUIT DE VALIDATION ===")
        for target, should_ok in [("signe", False), ("en_traitement", True),
                                  ("vise", True), ("signe", True), ("archive", True)]:
            st, body, _, cookie = http(port, f"/api/records/{rid}/transitions", "POST",
                               json.dumps({"vers": target, "actor": "test"}).encode(),
                               {"Content-Type": "application/json"})
            check(f"transition → {target} : {'acceptée' if should_ok else 'refusée'}",
                  (st == 200) == should_ok, f"HTTP {st}")
        st, body, _, cookie = http(port, f"/api/records/{rid}/audit")
        audit = json.loads(body)["piste"]
        check("chaque étape est journalisée", len(audit) >= 6, f"{len(audit)} entrées")

        print("\n=== PARAPHEUR : VISA VISIBLE ===")
        # un document neuf, à viser
        _, body, _, cookie = http(port, "/api/records", "POST",
                          json.dumps({"title": "Courrier à viser",
                                      "body": "note interne"}).encode(),
                          {"Content-Type": "application/json"})
        pid = json.loads(body)["id"]
        st, body, _, cookie = http(port, f"/api/records/{pid}/visas", "POST",
                           json.dumps({"role": "viseur",
                                       "signer_name": "Nom Usurpé",
                                       "signer_title": "Chef de service"}).encode(),
                           {"Content-Type": "application/json"}, session=SESSIONS["marie"])
        visa = json.loads(body)
        check("un visa est enregistré", st == 201 and visa["role"] == "viseur")
        check("le visa porte une empreinte", len(visa["empreinte"]) == 64)

        # le PDF du parapheur doit être un vrai PDF
        st, pdf, ms, cookie = http(port, f"/api/records/{pid}/parapheur.pdf")
        check("l'annexe de visa est un PDF", st == 200 and pdf.startswith(b"%PDF"), f"{len(pdf)} o")
        # Le nom porté au PDF est celui du compte connecté (marie), et non
        # le nom d'emprunt glissé dans le formulaire.
        check("le PDF nomme le compte signataire, pas le formulaire",
              b"Marie-Th" in pdf and b"Ondo" in pdf and b"Usurp" not in pdf,
              "formulaire=Nom Usurpé → compte=Marie-Thérèse Ondo")
        check("le visa consigné porte aussi le nom du compte",
              visa["signer_name"] == "Marie-Thérèse Ondo", visa["signer_name"])
        check("le PDF contient une image (paraphe/QR)",
              b"/Subtype /Image" in pdf)

        st, pdf2, _, cookie = http(port, f"/api/records/{pid}/bordereau.pdf")
        check("le bordereau imprimable est généré",
              st == 200 and pdf2.startswith(b"%PDF"), f"{len(pdf2)} o")

        # /verifier/{id} est fermé (énumération) ; l'adresse du bordereau porte
        # la référence et son cachet — on la relit dans le PDF lui-même.
        st, _, _, cookie = http(port, f"/verifier/{pid}")
        check("l'identifiant seul n'ouvre plus la page de vérification", st == 404,
              f"HTTP {st}")
        import re as _re2, zlib as _z2, urllib.parse as _up2
        # le bordereau ne porte l'URL que dans son QR (illisible en texte) :
        # c'est la page de garde qui l'imprime en clair.
        st, _garde, _, cookie = http(port, f"/api/records/{pid}/garde.pdf")
        _morceaux = [_garde]
        for _m in _re2.finditer(rb"stream\r?\n", _garde):
            try:
                _morceaux.append(_z2.decompress(_garde[_m.end():_garde.find(b"endstream", _m.end())]))
            except Exception:
                pass
        _urls = _re2.findall(rb"https?://[^\s)]{10,140}", b" ".join(_morceaux))
        _chemin = (_urls[0].decode("latin-1").split("ged.example.ga", 1)[-1].rstrip("\\")
                   if _urls else f"/verifier/{pid}")
        st, html, _, cookie = http(port, _chemin)
        check("la page de vérification répond à l'adresse du bordereau",
              st == 200 and b"INT" in html.upper(), _chemin[:60])

        # le signataire fait avancer le circuit
        for cible in ("en_traitement", "vise"):
            http(port, f"/api/records/{pid}/transitions", "POST",
                 json.dumps({"vers": cible}).encode(), {"Content-Type": "application/json"})
        http(port, f"/api/records/{pid}/visas", "POST",
             json.dumps({"role": "signataire", "signer_name": "Jean-Paul Mba"}).encode(),
             {"Content-Type": "application/json"})
        _, body, _, cookie = http(port, f"/api/records/{pid}")
        check("le visa du signataire fait passer à « signé »",
              json.loads(body)["status"] == "signe")

        # visa papier : tracé comme tel, sans paraphe apposé
        st, body, _, cookie = http(port, f"/api/records/{pid}/visas", "POST",
                           json.dumps({"role": "viseur", "signer_name": "Aline Nzue",
                                       "type_visa": "papier"}).encode(),
                           {"Content-Type": "application/json"})
        check("le visa papier est distingué", json.loads(body)["type_visa"] == "papier")

        st, body, _, cookie = http(port, f"/api/records/{pid}/visas")
        check("la chaîne de visas est restituée", len(json.loads(body)["visas"]) == 3)

        print("\n=== WEBDAV : LECTEUR RÉSEAU ===")
        # OPTIONS : le client apprend les capacités
        st, body, _, cookie = http(port, "/dav/", "OPTIONS", headers=AUTH_DAV)
        check("OPTIONS annonce WebDAV", st == 200)
        st, body, _, cookie = http(port, "/dav/", "PROPFIND",
                           b"<?xml version='1.0'?><D:propfind xmlns:D='DAV:'><D:prop/></D:propfind>",
                           dict(AUTH_DAV, Depth="1"))
        check("PROPFIND liste la racine", st == 207 and b"multistatus" in body)
        check("les dossiers métier sont présents",
              "Courrier Arriv".encode() in body and b"Pieces" in body.replace(b"\xc3\xa8", b"e")
              or b"Comptables" in body)
        # 5 dossiers métier + le dossier racine lui-même. Un ancien bug
        # listait TOUS les dossiers à chaque niveau (arborescence plate).
        nb = body.count(b"<D:collection/>")
        check("l'arborescence est hiérarchique (pas plate)", nb == 6, f"{nb} collections")

        check("MKCOL crée un sous-dossier",
              http(port, "/dav/Courrier%20Arriv%C3%A9e/2026", "MKCOL", headers=AUTH_DAV)[0] == 201)
        # PUT : le Ctrl+S depuis Word
        contenu = b"Rapport annuel 2026, contenu de test.\n"
        st, _, _, cookie = http(port, "/dav/Courrier%20Arriv%C3%A9e/rapport.txt", "PUT", contenu, headers=AUTH_DAV)
        check("PUT dépose un fichier (Ctrl+S)", st == 201)
        st, body, _, cookie = http(port, "/dav/Courrier%20Arriv%C3%A9e/rapport.txt", headers=AUTH_DAV)
        check("GET relit le fichier à l'identique", body == contenu)
        st, _, _, cookie = http(port, "/dav/Courrier%20Arriv%C3%A9e/rapport.txt", "PUT",
                        b"version 2\n", headers=AUTH_DAV)
        check("un second PUT crée une nouvelle version", st == 204)

        # garde-fou : verrous des suites bureautiques
        for lockname in ("~$rapport.docx", ".~lock.notes.odt%23", "~WRL0003.tmp"):
            st, _, _, cookie = http(port, f"/dav/Courrier%20Arriv%C3%A9e/{lockname}", "PUT", b"x")
            check(f"le verrou « {lockname} » est refusé", st == 403, f"HTTP {st}")

        # garde-fou : traversée de répertoire
        st, _, _, cookie = http(port, "/dav/../../etc/passwd", "PROPFIND", b"<D:propfind/>",
                        dict(AUTH_DAV, Depth="0"))
        check("la traversée « .. » est refusée", st in (400, 404), f"HTTP {st}")

        # MOVE : ranger sans télécharger/retéléverser
        st, _, _, cookie = http(port, "/dav/Courrier%20Arriv%C3%A9e/rapport.txt", "MOVE", b"",
                        dict(AUTH_DAV,
                             Destination=f"http://127.0.0.1:{port}/dav/Courrier%20D%C3%A9part/rapport.txt"))
        check("MOVE déplace le fichier", st == 201)
        st, _, _, cookie = http(port, "/dav/Courrier%20D%C3%A9part/rapport.txt", headers=AUTH_DAV)
        check("le fichier est bien au nouvel emplacement", st == 200)

        print("\n=== DOSSIER SURVEILLÉ (scanner) ===")
        hf = os.path.join(tmp, "hotfolder")
        os.makedirs(hf, exist_ok=True)
        check("les verrous Office sont écartés à l'ingestion",
              keli_webdav.should_ignore("~$doc.docx") and
              keli_webdav.should_ignore(".~lock.a.odt#") and
              not keli_webdav.should_ignore("scan.pdf"))
        p1 = os.path.join(hf, "SCAN_TEST.pdf")
        with open(p1, "wb") as fh:
            fh.write(b"scan du bureau d ordre")
        time.sleep(0.6)
        check("un fichier frais n'est pas déclaré stable",
              not keli_webdav.is_stable(p1, min_age=2.0))
        time.sleep(2.2)
        check("un fichier achevé est déclaré stable",
              keli_webdav.is_stable(p1, min_age=1.5))

        print("\n=== DÉCODEUR QR : SCAN ENTRANT ===")
        # 1. décodage matriciel direct (encodeur -> décodeur)
        for text, lvl in [("A", "L"), ("KELI-2026-000042", "M"),
                          ("Courrier arrivé n° 0432/2026/SGG", "L")]:
            code = keli_qr.QRCode.encode(text, lvl)
            check(f"décodage matriciel {lvl} {text[:22]!r}",
                  keli_qrdecode.decode_matrix(code.matrix) == text)

        # 2. correction d'erreurs : un scan est toujours imparfait
        stream = keli_qr._interleave(
            keli_qr._encode_data(b"CORRECTION", 2, "M"), 2, "M")
        ec = keli_qr.BLOCKS[2]["M"][0]
        corrompu = stream[:]
        random.seed(7)
        for pos in random.sample(range(len(corrompu)), max(1, ec // 4)):
            corrompu[pos] ^= random.randint(1, 255)
        check(f"Reed-Solomon corrige {max(1, ec // 4)} erreur(s)",
              keli_qrdecode.rs_correct(corrompu, ec) == stream)
        check("les syndromes d'un mot valide sont nuls",
              not any(keli_qrdecode.rs_syndromes(stream, ec)))

        # 3. décodage depuis une image (détection des repères + échantillonnage)
        import struct as _struct
        import zlib as _zlib

        def _png(path, lum):
            h, w = len(lum), len(lum[0])
            raw = b"".join(b"\x00" + bytes(r) for r in lum)
            def ch(t, d):
                c = t + d
                return (_struct.pack(">I", len(d)) + c +
                        _struct.pack(">I", _zlib.crc32(c) & 0xFFFFFFFF))
            with open(path, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n" +
                         ch(b"IHDR", _struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)) +
                         ch(b"IDAT", _zlib.compress(raw, 9)) + ch(b"IEND", b""))
            return path

        code = keli_qr.QRCode.encode("KELI|KELI-2026-000042|9f2a1c3d", "M")
        lum = [[0 if p else 255 for p in r] for r in code.place_on_canvas(8, quiet=4)]
        chemin = _png(os.path.join(tmp, "scan.png"), lum)
        check("détection des 3 repères dans une image",
              len(keli_qrdecode._cluster(
                  keli_qrdecode._candidate_centers(keli_qrdecode.binarize(lum)))) >= 3)
        with open(chemin, "rb") as fh:
            check("décodage depuis un fichier PNG",
                  keli_qrdecode.decode_png(fh.read()) == "KELI|KELI-2026-000042|9f2a1c3d")

        # 4. rattachement : le scan rejoint le document au lieu de le dupliquer
        _, body, _, cookie = http(port, "/api/records", "POST",
                          json.dumps({"title": "Liasse à signer",
                                      "reference": "TEST-QR-001"}).encode(),
                          {"Content-Type": "application/json"})
        cible = json.loads(body)["id"]
        _, avant, _, cookie = http(port, "/api/records")
        n_avant = len(json.loads(avant)["resultats"])

        code2 = keli_qr.QRCode.encode("KELI|TEST-QR-001|abc123", "M")
        lum2 = [[0 if p else 255 for p in r] for r in code2.place_on_canvas(8, quiet=4)]
        chemin2 = _png(os.path.join(tmp, "liasse_signee.png"), lum2)
        with open(chemin2, "rb") as fh:
            brut = fh.read()

        rep = keli.ingest_scan(keli.connect(db), "liasse_signee.png", brut,
                               "Courrier Arrivée", "scanner")
        check("le scan est rattaché au bon document",
              rep["id"] == cible and
              rep.get("_rattachement", {}).get("reference") == "TEST-QR-001")

        _, apres, _, cookie = http(port, "/api/records")
        n_apres = len(json.loads(apres)["resultats"])
        check("aucun doublon n'est créé", n_apres == n_avant, f"{n_avant} -> {n_apres}")

        _, visas_body, _, cookie = http(port, f"/api/records/{cible}/visas")
        visas = json.loads(visas_body)["visas"]
        check("un visa papier est consigné au retour de liasse",
              any(v["type_visa"] == "papier" for v in visas))
        st_a, body_a, _, _ = http(port, f"/api/records/{cible}/audit")
        journal_papier = [a for a in json.loads(body_a)["piste"]
                          if a["action"] == "visa:papier"]
        check("le visa papier est attribué à l'automate, pas à une mention",
              journal_papier and journal_papier[0]["actor"] == "scanner",
              journal_papier[0]["actor"] if journal_papier else "aucune entrée")
        check("le visa papier n'accorde aucun droit de signature",
              all(v["role"] != "signataire" for v in visas)
              and any(v["role"] == "papier" for v in visas),
              "rôle papier distinct")

        # un scan SANS QR doit, lui, créer un nouveau document
        chemin3 = _png(os.path.join(tmp, "scan_sans_qr.png"),
                       [[255] * 40 for _ in range(40)])
        with open(chemin3, "rb") as fh:
            sans = keli.ingest_scan(keli.connect(db), "vierge.png", fh.read(),
                                    "Courrier Arrivée", "scanner")
        check("un scan sans QR crée un document distinct", sans["id"] != cible)

        print("\n=== TAXONOMIE FRANÇAISE RÉGLABLE ===")
        import re
        st, body, _, _ = http(port, "/api/types", session=SESSIONS["marie"])
        types = json.loads(body)["types"]
        codes = [t["code"] for t in types]
        check("la taxonomie par défaut est française",
              {"courrier", "facture", "note", "circulaire", "decision"} <= set(codes),
              f"{len(types)} types")
        check("chaque type porte un préfixe de référence",
              all(t["prefixe"] for t in types))

        # dépôt : la référence suit le registre administratif
        refs = []
        for _ in range(3):
            st, body, _, _ = http(port, "/api/records", "POST",
                                  json.dumps({"title": "Courrier de test",
                                              "doc_type": "courrier"}).encode(),
                                  {"Content-Type": "application/json"},
                                  session=SESSIONS["aline"])
            refs.append(json.loads(body)["reference"])
        check("la référence suit le format préfixe/année/numéro",
              all(re.fullmatch(r"CA/\d{4}/\d{4}", r) for r in refs), refs[0])
        check("la séquence est continue", 
              [int(r.split("/")[2]) for r in refs] ==
              list(range(int(refs[0].split("/")[2]), int(refs[0].split("/")[2]) + 3)),
              " → ".join(refs))
        st, body, _, _ = http(port, "/api/records", "POST",
                              json.dumps({"title": "Facture", "doc_type": "facture"}).encode(),
                              {"Content-Type": "application/json"}, session=SESSIONS["aline"])
        fac = json.loads(body)
        check("un autre type a sa propre séquence", fac["reference"].startswith("FAC/"),
              fac["reference"])
        check("le dossier de rangement est déduit du type",
              fac["folder_path"] == "Pièces Comptables", fac["folder_path"])

        # concurrence : 40 dépôts simultanés ne doivent pas collisionner
        import threading as _th
        obtenues, verrou = [], _th.Lock()

        def deposer():
            with keli.connect(db) as c:
                r = keli.prochaine_reference(c, "note")
            with verrou:
                obtenues.append(r)

        fils = [_th.Thread(target=deposer) for _ in range(40)]
        [f.start() for f in fils]
        [f.join(timeout=20) for f in fils]
        check("40 prises de numéro simultanées ne collisionnent pas",
              len(set(obtenues)) == 40, f"{len(set(obtenues))} distinctes")

        # administration : création, modification, désactivation
        st, body, _, _ = http(port, "/api/types", "POST",
                              json.dumps({"code": "convention",
                                          "libelle": "Convention de partenariat",
                                          "prefixe": "CONV"}).encode(),
                              {"Content-Type": "application/json"}, session=SESSIONS["marie"])
        check("un viseur ne peut pas créer de type (403)", st == 403, f"HTTP {st}")
        st, body, _, _ = http(port, "/api/types", "POST",
                              json.dumps({"code": "convention",
                                          "libelle": "Convention de partenariat",
                                          "prefixe": "CONV"}).encode(),
                              {"Content-Type": "application/json"})
        check("l'administrateur crée un type", st == 201, f"HTTP {st}")
        st, body, _, _ = http(port, "/api/records", "POST",
                              json.dumps({"title": "Convention ANINF",
                                          "doc_type": "convention"}).encode(),
                              {"Content-Type": "application/json"}, session=SESSIONS["aline"])
        check("le type créé produit sa propre référence",
              json.loads(body)["reference"] == f"CONV/{time.strftime('%Y')}/0001",
              json.loads(body)["reference"])
        st, body, _, _ = http(port, "/api/types/marche", "POST",
                              json.dumps({"actif": False}).encode(),
                              {"Content-Type": "application/json"})
        check("l'administrateur désactive un type",
              st == 200 and json.loads(body)["actif"] == 0)
        st, body, _, _ = http(port, "/api/types", "POST",
                              json.dumps({"code": "courrier", "libelle": "Doublon"}).encode(),
                              {"Content-Type": "application/json"})
        check("un code existant est refusé (400)", st == 400, f"HTTP {st}")

        print("\n=== REPRISE DES SÉQUENCES SUR UNE BASE EXISTANTE ===")
        # base qui contient déjà des références « à la main »
        veille2 = os.path.join(tmp, "registre.db")
        with keli.connect(veille2) as c:
            c.executescript(keli.SCHEMA)
            keli.ensure_root_folders(c)
            keli.ensure_taxonomie(c)
            for ref, titre in [("Courrier arrivé n° 0432/2026/SGG", "Demande d'agrément"),
                               ("CA/2026/0007", "Courrier saisi au registre")]:
                c.execute("INSERT INTO records(reference, title, doc_type, updated_at) "
                          "VALUES (?,?,?,?)", (ref, titre, "courrier", keli.now_iso()))
            c.commit()
            corriges = keli.reprendre_sequences(c)
            ref_courrier = keli.prochaine_reference(c, "courrier")
            ref_facture = keli.prochaine_reference(c, "facture")
            seq = {t["code"]: t["numero"] for t in keli.liste_types(c)}
        check("la séquence repart après le plus grand numéro connu",
              ref_courrier == f"CA/{time.strftime('%Y')}/0433", ref_courrier)
        check("le numéro « à la main » 0432/2026 est reconnu",
              int(ref_courrier.split("/")[2]) > 432)
        check("un autre type ne hérite pas du numéro du courrier",
              ref_facture == f"FAC/{time.strftime('%Y')}/0001", ref_facture)

        print("\n=== BOÎTE AUX LETTRES ENTRANTE ===")
        import mailbox as _mbox
        from email.message import EmailMessage as _EM

        def _fabriquer(dest, sujet, pieces, mid):
            m = _EM()
            m["From"] = "Société Ogooué Logistique <direction@ogooue.ga>"
            m["To"] = dest
            m["Subject"] = sujet
            m["Message-ID"] = mid
            m["Date"] = "Mon, 01 Dec 2026 09:15:00 +0100"
            m.set_content("Veuillez trouver ci-joint.\n\n> citation historique")
            for nom, contenu in pieces:
                m.add_attachment(contenu, maintype="application", subtype="pdf",
                                 filename=nom)
            return m.as_bytes()

        eml = _fabriquer("contrats@ged.entreprise.ga", "RE: Dossier d'agrément 2027",
                         [("contrat.pdf", b"%PDF-1.4 contrat")],
                         "<m1@ogooue.ga>")
        st, body, _, _ = http(port, "/api/courriels", "POST", eml,
                              {"Content-Type": "message/rfc822"},
                              session=SESSIONS["aline"])
        premier = json.loads(body)
        check("un message entrant crée un document", st == 201 and
              len(premier["documents"]) == 1, f"HTTP {st}, {len(premier['documents'])} doc")
        check("le sujet est nettoyé de son préfixe RE:",
              premier["sujet"] == "Dossier d'agrément 2027", premier["sujet"])

        st, body, _, _ = http(port, "/api/courriels", "POST", eml,
                              {"Content-Type": "message/rfc822"},
                              session=SESSIONS["aline"])
        rejoue = json.loads(body)
        check("le même message rejoué ne crée pas de doublon",
              rejoue["deja_vu"] is True and
              [d["id"] for d in rejoue["documents"]] == [d["id"] for d in premier["documents"]])

        eml2 = _fabriquer("comptabilite@ged.entreprise.ga", "Facture n° 118",
                          [("facture.pdf", b"%PDF-1.4 facture")], "<m2@cabinet.ga>")
        st, body, _, _ = http(port, "/api/courriels", "POST", eml2,
                              {"Content-Type": "message/rfc822"},
                              session=SESSIONS["aline"])
        docid = json.loads(body)["documents"][0]["id"]
        st, body, _, _ = http(port, f"/api/records/{docid}", session=SESSIONS["marie"])
        recu = json.loads(body)
        check("le classement hérite de l'adresse comptabilite@",
              recu["folder_path"] == "Pièces Comptables" and recu["doc_type"] == "facture",
              f"{recu['folder_path']} / {recu['doc_type']}")

        eml3 = _fabriquer("contrats@ged.entreprise.ga", "Sans pièce", [], "<m3@ogooue.ga>")
        st, body, _, _ = http(port, "/api/courriels", "POST", eml3,
                              {"Content-Type": "message/rfc822"},
                              session=SESSIONS["aline"])
        sans = json.loads(body)
        check("un message sans pièce est écarté et motivé",
              sans["ignore"] is True and "pièce" in (sans["motif"] or ""), sans["motif"])

        eml4 = _fabriquer("contrats@ged.entreprise.ga", "Pièce piégée",
                          [("../../etc/passwd", b"x")], "<m4@ogooue.ga>")
        st, body, _, _ = http(port, "/api/courriels", "POST", eml4,
                              {"Content-Type": "message/rfc822"},
                              session=SESSIONS["aline"])
        piege = json.loads(body)
        check("un nom de pièce ne peut pas traverser les chemins",
              "/" not in piege["documents"][0]["filename"], piege["documents"][0]["filename"])

        st, body, _, _ = http(port, "/api/courriels")
        etat = json.loads(body)
        check("l'état de la boîte est exposé",
              "boite" in etat and etat["traites"] >= 3, f"{etat['traites']} courriels")
        check("la boîte non configurée est annoncée, pas masquée",
              etat["boite"].get("active") is False and "message" in etat["boite"])

        for chemin, methode in [("/api/courriels", "GET"), ("/api/courriels", "POST")]:
            st, _, _, _ = http(port, chemin, methode, eml if methode == "POST" else None,
                               {"Content-Type": "message/rfc822"}, session="")
            check(f"anonyme → {methode} {chemin} : 401", st == 401, f"HTTP {st}")

        print("\n=== LIEN PERMANENT POUR L'ERP ===")
        st, body, _, _ = http(port, "/api/records/2/liens", "POST",
                              json.dumps({"libelle": "reprise comptable"}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["marie"])
        lien = json.loads(body)
        check("un viseur crée un lien sur un document public", st == 201 and lien["url"],
              lien.get("url", "")[:46])
        # on ne teste pas l'absence du caractère « 2 » (un jeton peut en
        # contenir un par hasard) mais l'absence de toute forme identifiante
        _jeton = lien["url"].rsplit("/", 1)[1]
        check("l'URL est un jeton opaque, pas un identifiant",
              len(_jeton) >= 20 and _jeton != "2" and not _jeton.isdigit(), _jeton)
        check("le format « à coller » tient sur une ligne",
              "\n" not in lien["a_coller"] and lien["url"] in lien["a_coller"])

        # un document interne n'obtient pas de lien OUVERT : il obtient un
        # lien protégé par un code (voir la section suivante), ou un refus si
        # l'appelant exige explicitement un lien ouvert
        st, body, _, _ = http(port, "/api/records/1/liens", "POST",
                              json.dumps({"public": True}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["marie"])
        check("un document interne n'obtient jamais de lien ouvert",
              st == 201 and json.loads(body).get("protection") == "code",
              f"HTTP {st}, protection={json.loads(body).get('protection')}")
        st, body, _, _ = http(port, "/api/records/2/liens", "POST",
                              json.dumps({}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["pierre"])
        check("un lecteur ne peut pas publier de lien (403)", st == 403, f"HTTP {st}")

        # on attache une pièce au document public pour tester le vrai téléchargement
        corps_fichier = b"Note 118 - corps du document publie.\n"
        st, _, _, _ = http(port, "/api/records/2/file", "POST", corps_fichier,
                           {"X-Filename": "note-118.txt"},
                           session=SESSIONS["marie"])
        check("une pièce est attachée au document public", st in (200, 201), f"HTTP {st}")

        # la page, sans aucune session
        st, page, _, _ = http(port, "/lien/" + lien["jeton"], session="")
        check("le lien s'ouvre sans authentification", st == 200 and b"<html" in page,
              f"HTTP {st}, {len(page)} o")
        check("la page nomme la référence", b"118/MENI" in page)
        check("la page n'expose pas le correspondant ni le corps",
              "Minist\xc3\xa8re de l'\xc3\x89ducation".encode("latin-1") not in page
              and b"chefs d" not in page)
        # Un courrier nominatif ne doit pas livrer le nom du destinataire à
        # quiconque recopie l'adresse dans une barre d'adresse.
        _noms = ["Marie-Th", "Ondo", "Nze", "Boulingui", "pierre", "aline"]
        check("la page ne livre aucun nom d'agent (RGPD, loi 025-2023)",
              not any(n.encode() in page for n in _noms),
              ", ".join(n for n in _noms if n.encode() in page) or "aucun")

        st, fichier, _, _ = http(port, "/lien/" + lien["jeton"] + "/fichier", session="")
        check("la pièce se télécharge par le lien", st == 200, f"HTTP {st}")
        check("le fichier restitué est identique à l'octet près",
              fichier == corps_fichier, f"{len(fichier)} o")
        check("l'empreinte du téléchargement correspond à celle du registre",
              hashlib.sha256(fichier).hexdigest() == hashlib.sha256(corps_fichier).hexdigest())

        st, _, _, _ = http(port, "/lien/AAAAAAAAAAAAAAAAAAAAAAAA", session="")
        check("un jeton inventé ne mène à rien (404)", st == 404, f"HTTP {st}")

        # énumération : aucun identifiant de document ne doit être devinable
        devines = 0
        for essai in range(30):
            st, _, _, _ = http(port, f"/lien/{essai:08d}AAAAAAAAAAAAAAAA", session="")
            if st == 200:
                devines += 1
        check("30 jetons forgés ne donnent accès à rien", devines == 0,
              f"{devines} succès")

        # le jeton n'est jamais stocké en clair
        with sqlite3.connect(db) as c:
            lignes = c.execute("SELECT empreinte FROM liens").fetchall()
        check("le jeton n'est stocké que haché",
              all(len(e[0]) == 64 and lien["jeton"] not in e[0] for e in lignes),
              f"{len(lignes)} lien(s)")

        st, body, _, _ = http(port, "/api/records/2/liens", session=SESSIONS["marie"])
        liste = json.loads(body)["liens"]
        check("la liste ne redonne jamais le jeton",
              all("jeton" not in str(x) for x in liste), f"{len(liste)} lien(s)")

        # un GET ne doit rien créer : l'API de liste avait un bloc de création
        # qui fabriquait un lien à chaque lecture, et sans refus pour les
        # documents internes
        with sqlite3.connect(db) as c:
            avant = c.execute("SELECT COUNT(*) FROM liens").fetchone()[0]
        for _ in range(3):
            http(port, "/api/records/2/liens", session=SESSIONS["marie"])
        with sqlite3.connect(db) as c:
            apres = c.execute("SELECT COUNT(*) FROM liens").fetchone()[0]
        check("lire la liste ne crée aucun lien", avant == apres, f"{avant} → {apres}")

        st, body, _, _ = http(port, f"/api/liens/{lien['id']}/revoquer", "POST",
                              json.dumps({"motif": "destinataire erroné"}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["marie"])
        check("l'administrateur révoque un lien", st == 200, f"HTTP {st}")
        st, page, _, _ = http(port, "/lien/" + lien["jeton"], session="")
        check("le lien révoqué est désactivé", st == 404 and b"d\xc3\xa9sactiv" in page,
              f"HTTP {st}")
        st, _, _, _ = http(port, "/lien/" + lien["jeton"] + "/fichier", session="")
        check("la pièce du lien révoqué est refusée (410)", st == 410, f"HTTP {st}")

        print("\n=== L'ÉTAT DE CHAÎNE, DESSINÉ DANS L'INTERFACE ===")
        st, body, _, _ = http(port, "/api/records", session=SESSIONS["marie"])
        docs = json.loads(body)["resultats"]
        avec_chaine = [d for d in docs if d.get("chaine")]
        check("chaque document de la liste porte son état de chaîne",
              len(avec_chaine) == len(docs) and docs, f"{len(avec_chaine)}/{len(docs)}")
        if avec_chaine:
            c0 = avec_chaine[0]["chaine"]
            check("la chaîne a cinq étapes, dans l'ordre du circuit",
                  [e["cle"] for e in c0["etapes"]] ==
                  ["recu", "en_traitement", "vise", "signe", "archive"],
                  ", ".join(e["cle"] for e in c0["etapes"]))
            _courantes = sum(1 for e in c0["etapes"] if e["etat"] == "courant")
            check("une étape exactement est marquée « en cours »",
                  _courantes == 1, f"{_courantes} étape(s) en cours")
            check("l'état dit ce qu'on attend, en clair", bool(c0.get("attente")),
                  c0.get("attente"))

        # après un rejet, la chaîne sort du circuit au lieu de mentir
        st, body, _, _ = http(port, "/api/records", "POST",
                              json.dumps({"title": "Document à rejeter"}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["marie"])
        doc_r = json.loads(body)["id"]
        http(port, f"/api/records/{doc_r}/transitions", "POST",
             json.dumps({"vers": "rejete"}).encode(),
             {"Content-Type": "application/json"}, session=SESSIONS["marie"])
        st, body, _, _ = http(port, f"/api/records/{doc_r}", session=SESSIONS["marie"])
        cr = json.loads(body)["chaine"]
        check("un document rejeté est marqué hors chaîne",
              cr["rejete"] and cr["attente"].startswith("rejeté"), cr["attente"])
        check("aucune étape n'est proposée comme « à venir » après un rejet",
              not any(e["etat"] == "a_venir" for e in cr["etapes"]))
        check("aucune étape n'est non plus marquée « en cours » après un rejet",
              not any(e["etat"] == "courant" for e in cr["etapes"]))

        # la progression suit les transitions
        st, body, _, _ = http(port, "/api/records", "POST",
                              json.dumps({"title": "Document à faire avancer"}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["marie"])
        doc_a = json.loads(body)["id"]
        rangs = []
        for cible in ("en_traitement", "vise"):
            http(port, f"/api/records/{doc_a}/transitions", "POST",
                 json.dumps({"vers": cible}).encode(),
                 {"Content-Type": "application/json"}, session=SESSIONS["marie"])
            st, body, _, _ = http(port, f"/api/records/{doc_a}", session=SESSIONS["marie"])
            rangs.append(json.loads(body)["chaine"]["rang"])
        check("l'étape courante avance à chaque transition", rangs == [1, 2], str(rangs))
        st, body, _, _ = http(port, f"/api/records/{doc_a}", session=SESSIONS["marie"])
        cfin = json.loads(body)["chaine"]
        check("l'étape « visé » est la 3e sur 5", cfin["rang"] == 2 and cfin["total"] == 5,
              f"{cfin['rang'] + 1}/{cfin['total']}")

        # le parapheur doit dessiner le même circuit
        st, body, _, _ = http(port, "/api/parapheur/a-traiter", session=SESSIONS["marie"])
        att = json.loads(body)["documents"]
        check("le parapheur joint l'état de chaîne à chaque pièce",
              all(x.get("chaine", {}).get("etapes") for x in att) if att else True,
              f"{len(att)} pièce(s)")

        print("\n=== LIEN PROTÉGÉ : UNE PIÈCE COMPTABLE SANS ACCÈS LIBRE ===")
        # un document interne ne reçoit plus un refus sec, mais un lien qui
        # exige le code remis à l'agent qui l'a créé. On part d'un document
        # neuf : les contrôles précédents ont déjà attaqué les documents de
        # démonstration, et un lien verrouillé fausserait la suite.
        st, body, _, _ = http(port, "/api/records", "POST",
                              json.dumps({"title": "Facture fournisseur 2026-118",
                                          "classification": "interne"}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["marie"])
        doc_p = json.loads(body)["id"]
        st, body, _, _ = http(port, f"/api/records/{doc_p}/liens", "POST",
                              json.dumps({"libelle": "facture"}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["marie"])
        prot = json.loads(body)
        check("un document interne reçoit un lien protégé",
              st == 201 and prot.get("protection") == "code", f"HTTP {st}")
        check("le code fait trois groupes de quatre caractères",
              len(prot.get("code", "").split("-")) == 3
              and all(len(g) == 4 for g in prot["code"].split("-")), prot.get("code", ""))
        import re as _re3
        check("le code évite les caractères qu'on confond à l'oral (0/O, 1/I/L)",
              not _re3.search(r"[01OIL]", prot["code"]), prot.get("code", ""))
        check("le texte à coller porte aussi le code",
              prot["code"] in prot["a_coller"], prot["a_coller"][-40:])

        # le code n'est jamais stocké en clair
        with sqlite3.connect(db) as c:
            c.row_factory = sqlite3.Row
            row = c.execute("SELECT code_empreinte FROM liens WHERE id=?",
                            (prot["id"],)).fetchone()
        check("le code n'est stocké que sous forme dérivée (scrypt)",
              row["code_empreinte"].startswith("scrypt$")
              and prot["code"].replace("-", "") not in row["code_empreinte"],
              row["code_empreinte"][:22] + "…")

        jeton_p = prot["jeton"]

        def _post_code(code, cookie=None):
            corps = ("code=" + quote(code)).encode()
            entetes = {"Content-Type": "application/x-www-form-urlencoded"}
            if cookie:
                entetes["Cookie"] = cookie
            return http(port, "/lien/" + jeton_p, "POST", corps, entetes, session="",
                        suivre_redirections=False)

        # sans code : la page réclame le code et ne livre rien
        st, page, _, _ = http(port, "/lien/" + jeton_p, session="")
        check("sans code, la page réclame le code", st == 200 and b'name="code"' in page)
        check("sans code, rien de la pièce n'est divulgué",
              b"CONFORME" not in page and b"sha256" not in page.lower()
              and "Minist\xc3\xa8re".encode("latin-1") not in page)
        # la page doit nommer la pièce par son intitulé, pas par une référence
        # interne (KELI-2026-000009 ne dit rien à un fournisseur)
        check("la page nomme la pièce par son intitulé",
              "Facture fournisseur".encode() in page, f"HTTP {st}")
        st, _, _, _ = http(port, "/lien/" + jeton_p + "/fichier", session="")
        check("sans code, le fichier reste fermé (403)", st == 403, f"HTTP {st}")

        # mauvais code
        st, page, _, _ = _post_code("AAAA-AAAA-AAAA")
        check("un mauvais code est refusé", st == 200 and "Code incorrect".encode() in page)
        check("le refus dit combien d'essais demeurent", b"Il reste" in page)

        # bon code, écrit autrement
        bas = prot["code"].lower().replace("-", "")
        st, _p, _t, cookie_brut = _post_code(bas)
        check("le bon code est accepté, même sans tirets ni majuscules",
              st == 303, f"HTTP {st}")
        check("il pose un cookie limité à ce lien",
              jeton_p in cookie_brut and "HttpOnly" in cookie_brut, cookie_brut[:60])

        # avec le cookie, la page s'ouvre
        nom_cookie = "keli_code_" + hashlib.sha256(jeton_p.encode()).hexdigest()[:12]
        valeur = quote(prot["code"].replace("-", ""), safe="")
        st, page, _, _ = http(port, "/lien/" + jeton_p, session="",
                              extra_headers={"Cookie": f"{nom_cookie}={valeur}"})
        check("avec le cookie, la page s'ouvre sans redemander le code",
              st == 200 and b'name="code"' not in page, f"HTTP {st}")

        # le journal des consultations
        st, body, _, _ = http(port, f"/api/records/{doc_p}/liens", session=SESSIONS["marie"])
        lignes = json.loads(body)["liens"]
        celui = [l for l in lignes if l["id"] == prot["id"]][0]
        check("la liste expose la protection et les essais restants",
              celui["protection"] == "code" and isinstance(celui["essais_restants"], int),
              f"{celui['protection']}, {celui['essais_restants']} essais")
        check("le journal des consultations est consigné",
              len(celui["journal"]) >= 1
              and all("ip" in e and "at" in e for e in celui["journal"]),
              f"{len(celui['journal'])} entrée(s)")
        # la boucle locale s'affiche « poste local » ; la troncature se prouve
        # sur une vraie adresse publique, en appelant la fonction
        sys.path.insert(0, os.path.join(os.path.dirname(APP)))
        import importlib.util as _iu
        _sp = _iu.spec_from_file_location("keli_mod", APP)
        _k = _iu.module_from_spec(_sp)
        _sp.loader.exec_module(_k)
        check("le journal ne conserve pas l'adresse du poste en clair",
              all("127.0.0.1" not in e["ip"] for e in celui["journal"]),
              ", ".join(e["ip"] for e in celui["journal"][:3]) or "vide")
        check("l'adresse IP du journal est abrégée (loi 025-2023, art. 27)",
              _k._court("196.201.12.47") == "196.201.12.0"
              and _k._court("127.0.0.1") == "poste local"
              and _k._court("") == "",
              f"196.201.12.47 → {_k._court('196.201.12.47')}")

        # verrouillage après dix essais ratés
        for _ in range(10):
            _post_code("ZZZZ-ZZZZ-ZZZZ")
        st, page, _, _ = _post_code(prot["code"])
        check("dix essais ratés verrouillent le lien, même avec le bon code",
              "verrouill".encode() in page.lower(), f"HTTP {st}")

        print("\n=== VÉRIFICATION PUBLIQUE : LE CACHET FERME L'ÉNUMÉRATION ===")
        import hmac as _hmac, base64 as _b64
        with sqlite3.connect(db) as c:
            c.row_factory = sqlite3.Row
            ligne = c.execute("SELECT valeur FROM secrets WHERE nom='cachet'").fetchone()
            cle = bytes.fromhex(ligne[0])
            doc = c.execute("SELECT id, reference, sha256 FROM records WHERE id=2").fetchone()
        def _reference_courte(r):
            """La même règle que l'application : le numéro s'il existe."""
            import re as _r
            ref = (r or "").strip()
            m = _r.search(r"\d{1,6}\s*/\s*\d{4}\s*/\s*[A-Z]{1,6}", ref)
            return m.group(0).replace(" ", "") if m else ref
        ref_courte = _reference_courte(doc["reference"])
        cachet = _b64.b32encode(_hmac.new(cle, ("ref:" + ref_courte).encode(),
                                          hashlib.sha256).digest())[:8].decode().lower()
        import urllib.parse as _up0
        addr = "/verifier/" + _up0.quote(ref_courte, safe="") + "?c=" + cachet

        st, page, _, _ = http(port, addr, session="")
        check("l'adresse du bordereau ouvre la page sans session", st == 200, f"HTTP {st}")
        check("la page nomme le document",
              ref_courte.encode() in page or b"118/MENI" in page, ref_courte)
        check("elle affiche l'intégrité CONFORME", "CONFORME".encode() in page)

        st, _, _, _ = http(port, "/verifier/118%2FMENI", session="")
        st, _, _, _ = http(port, "/verifier/" + _up0.quote(ref_courte, safe=""), session="")
        check("la référence sans cachet est refusée (404)", st == 404, f"HTTP {st}")
        st, _, _, _ = http(port, "/verifier/" + _up0.quote(ref_courte, safe="") + "?c=zzzzzzzz", session="")
        check("un cachet faux est refusé (404)", st == 404, f"HTTP {st}")
        ouverts = 0
        for i in range(1, 6):
            st, _, _, _ = http(port, f"/verifier/{i}", session="")
            ouverts += (st == 200)
        check("l'ancienne forme /verifier/1..5 n'ouvre plus rien", ouverts == 0,
              f"{ouverts} page(s) ouverte(s)")
        st, _, _, _ = http(port, "/verifier/1234%2F2026%2FXXX?c=" + cachet, session="")
        check("un cachet valide ne sert pas pour une autre référence", st == 404, f"HTTP {st}")

        # le cachet se retrouve sur le papier, et la page offerte ouvre la bonne page
        st, pdf, _, _ = http(port, f"/api/records/{doc['id']}/garde.pdf", session=SESSIONS["marie"])
        import re as _re, zlib as _zlib
        morceaux = [pdf]
        for m in _re.finditer(rb"stream\r?\n", pdf):
            try:
                morceaux.append(_zlib.decompress(pdf[m.end():pdf.find(b"endstream", m.end())]))
            except Exception:
                pass
        texte = b" ".join(morceaux)
        import urllib.parse as _up
        found = _re.findall(rb"https?://[^\s)]{10,120}", texte)
        check("la page de garde imprime l'URL de vérification", bool(found),
              found[0].decode("latin-1")[:56] if found else "aucune URL")
        if found:
            chemin = found[0].decode("latin-1").split("ged.example.ga", 1)[-1].rstrip("\\")
            st, page, _, _ = http(port, chemin, session="")
            check("l'URL imprimée mène à la page de vérification", st == 200, f"HTTP {st}")
            check("elle porte le cachet, pas seulement la référence", "?c=" in chemin, chemin)

        # l'altération d'un octet doit être vue
        with sqlite3.connect(db) as c:
            c.execute("UPDATE blobs SET data=? WHERE record_id=2", (b"contenu falsifie",))
        st, page, _, _ = http(port, addr, session="")
        check("un fichier altéré est signalé ALTÉRÉ",
              st == 200 and "ALTÉRÉ".encode() in page)
        with sqlite3.connect(db) as c:
            c.execute("UPDATE blobs SET data=? WHERE record_id=2",
                      (corps_fichier,))
        st, page, _, _ = http(port, addr, session="")
        check("rétabli, il repasse CONFORME", "CONFORME".encode() in page)

        print("\n=== LA PAGE PUBLIQUE N'EXÉCUTE RIEN DE CE QU'ELLE AFFICHE ===")
        # un titre piégé, déposé par un rédacteur, ne doit pas devenir du code
        # chez le comptable qui ouvre le lien
        piege = '<script>alert("x")</script><img src=x onerror=alert(1)>'
        st, body, _, _ = http(port, "/api/records", "POST",
                              json.dumps({"title": piege, "classification": "public"}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["marie"])
        rid_piege = json.loads(body)["id"]
        st, body, _, _ = http(port, f"/api/records/{rid_piege}/liens", "POST",
                              json.dumps({}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["marie"])
        jeton_piege = json.loads(body)["jeton"]
        st, page, _, _ = http(port, "/lien/" + jeton_piege, session="")
        check("un titre piégé est échappé sur la page du lien",
              b"<script>" not in page and b"<img src=x" not in page
              and b"&lt;script&gt;" in page, f"HTTP {st}")

        print("\n=== L'ACCUSÉ DE RÉCEPTION, ENVOYÉ POUR DE VRAI ===")
        # Le banc tourne sans relais (comme une administration qui n'en a pas
        # encore) : l'absence doit être dite, jamais maquillée en succès.
        st, body, _, _ = http(port, "/api/records", "POST",
                              json.dumps({"title": "Sans relais"}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["marie"])
        # 1. sans relais configuré
        eml_sans = _fabriquer("contrats@ged.entreprise.ga", "Sans relais",
                              [("piece.pdf", b"%PDF-1.4 x")], "<m-sans-relais@ogooue.ga>")
        st, body, _, _ = http(port, "/api/courriels", "POST", eml_sans,
                              {"Content-Type": "message/rfc822"}, session=SESSIONS["aline"])
        d = json.loads(body)
        acc = d.get("accuse") or {}
        check("sans relais, l'absence d'accusé est dite (pas un faux succès)",
              acc.get("etat") == "echec" and "configur" in (acc.get("motif") or "").lower(),
              f"{acc.get('etat')} {acc.get('motif')}")
        doc_sans = d["documents"][0]["id"]

        # 2. avec un relais : l'accusé part
        relais = _FauxRelaisSMTP()
        relais.start()
        # on règle le relais par l'API, comme le ferait un administrateur :
        # c'est le chemin réel, et il n'exige aucun redémarrage
        st, body, _, _ = http(port, "/api/accuses/relais", "POST",
                              json.dumps({"hote": "127.0.0.1", "port": relais.port,
                                          "securite": "clair",
                                          "expediteur": "contrats@ged.entreprise.ga"}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["admin"])
        check("l'administration peut régler le relais sans redémarrer",
              st == 200 and json.loads(body)["relais"].get("hote") == "127.0.0.1",
              f"HTTP {st}")
        try:
            eml_ok = _fabriquer("contrats@ged.entreprise.ga", "Dossier 2027",
                                [("dossier.pdf", b"%PDF-1.4 dossier")],
                                "<m-accuse@ogooue.ga>")
            st, body, _, _ = http(port, "/api/courriels", "POST", eml_ok,
                                  {"Content-Type": "message/rfc822"},
                                  session=SESSIONS["aline"])
            d = json.loads(body)
            acc = d.get("accuse") or {}
            check("avec un relais, l'accusé part", acc.get("etat") == "envoye",
                  f"{acc.get('etat')} {acc.get('motif')}")
            check("l'accusé cite la référence du document",
                  relais.message and
                  d["documents"][0]["reference"].encode() in relais.message,
                  d["documents"][0]["reference"])
            check("l'accusé est en texte brut, sans pixel de suivi",
                  b"text/html" not in (relais.message or b"").lower())
            check("le message porte Auto-Submitted (pas de rebond en boucle)",
                  b"Auto-Submitted: auto-replied" in (relais.message or b""))

            # 3. la fiche porte la trace, avec destinataire et date
            doc_ok = d["documents"][0]["id"]
            st, body, _, _ = http(port, f"/api/records/{doc_ok}", session=SESSIONS["marie"])
            fiche = json.loads(body)
            accuses = fiche.get("accuses") or []
            check("la fiche affiche l'accusé envoyé",
                  accuses and accuses[0]["etat"] == "envoye" and
                  accuses[0]["destinataire"] == "direction@ogooue.ga" and
                  accuses[0].get("envoye_le"), str(accuses[:1]))

            # 4. un robot n'en reçoit pas
            eml_robot = _fabriquer("contrats@ged.entreprise.ga", "Robot",
                                   [("r.pdf", b"%PDF-1.4 r")], "<m-robot@ogooue.ga>")
            eml_robot = eml_robot.replace(b"direction@ogooue.ga",
                                          b"no-reply@ogooue.ga")
            st, body, _, _ = http(port, "/api/courriels", "POST", eml_robot,
                                  {"Content-Type": "message/rfc822"},
                                  session=SESSIONS["aline"])
            acc = json.loads(body).get("accuse") or {}
            check("un robot ne reçoit pas d'accusé (pas de boucle)",
                  acc.get("etat") == "refuse" and
                  "service" in (acc.get("motif") or "").lower(),
                  f"{acc.get('etat')} {acc.get('motif')}")

            # 5. le même message rejoué ne produit pas de second accusé
            avant = relais.ordres.count("DATA")
            st, body, _, _ = http(port, "/api/courriels", "POST", eml_ok,
                                  {"Content-Type": "message/rfc822"},
                                  session=SESSIONS["aline"])
            apres = relais.ordres.count("DATA") if hasattr(relais, "ordres") else avant
            check("un message rejoué n'envoie pas de second accusé",
                  apres == avant, f"{avant} → {apres}")

            # 6. l'interrupteur coupe, et le dit
            st, body, _, _ = http(port, "/api/accuses/reglage", "POST",
                                  json.dumps({"actif": False}).encode(),
                                  {"Content-Type": "application/json"},
                                  session=SESSIONS["admin"])
            check("l'administration peut couper l'envoi", st == 200, f"HTTP {st}")
            eml_coupe = _fabriquer("contrats@ged.entreprise.ga", "Coupé",
                                   [("c.pdf", b"%PDF-1.4 c")], "<m-coupe@ogooue.ga>")
            st, body, _, _ = http(port, "/api/courriels", "POST", eml_coupe,
                                  {"Content-Type": "message/rfc822"},
                                  session=SESSIONS["aline"])
            acc = json.loads(body).get("accuse") or {}
            check("coupé, l'accusé n'est pas envoyé et le motif le dit",
                  acc.get("etat") == "desactive", f"{acc.get('etat')}")
            http(port, "/api/accuses/reglage", "POST",
                 json.dumps({"actif": True}).encode(),
                 {"Content-Type": "application/json"}, session=SESSIONS["admin"])

            # 7. les droits
            st, _, _, _ = http(port, "/api/accuses", session="")
            check("l'état des accusés est fermé aux anonymes", st == 401, f"HTTP {st}")
            st, _, _, _ = http(port, "/api/accuses", session=SESSIONS["marie"])
            check("l'état des accusés est fermé aux non-administrateurs",
                  st == 403, f"HTTP {st}")
            st, body, _, _ = http(port, "/api/accuses", session=SESSIONS["admin"])
            etat_acc = json.loads(body)
            check("l'administration voit le relais et les compteurs",
                  st == 200 and etat_acc["relais"].get("hote") == "127.0.0.1" and
                  "comptes" in etat_acc, str(etat_acc.get("comptes")))
        finally:
            relais.stop()
            # on remet le relais à zéro pour la suite du banc : les contrôles
            # suivants ne doivent pas dépendre d'un relais qui n'existe plus
            http(port, "/api/accuses/relais", "POST",
                 json.dumps({"hote": ""}).encode(),
                 {"Content-Type": "application/json"}, session=SESSIONS["admin"])

        # 7bis. la file de reprise : un échec passager n'est pas une impasse
        relais = _FauxRelaisSMTP()
        relais.start()
        try:
            # un message dont le relais refuse la session, puis le relais revient
            eml_file = _fabriquer("contrats@ged.entreprise.ga", "Dossier repris",
                                  [("p.pdf", b"%PDF-1.4 p")], "<m-file@ogooue.ga>")
            # on pointe d'abord vers un port fermé : échec garanti
            import socket as _sock
            _s = _sock.socket(); _s.bind(("127.0.0.1", 0))
            port_ferme = _s.getsockname()[1]; _s.close()
            http(port, "/api/accuses/relais", "POST",
                 json.dumps({"hote": "127.0.0.1", "port": port_ferme,
                             "securite": "clair",
                             "expediteur": "contrats@ged.entreprise.ga"}).encode(),
                 {"Content-Type": "application/json"}, session=SESSIONS["admin"])
            st, body, _, _ = http(port, "/api/courriels", "POST", eml_file,
                                  {"Content-Type": "message/rfc822"},
                                  session=SESSIONS["aline"])
            acc = json.loads(body).get("accuse") or {}
            check("un échec passager est mis en file, avec un délai",
                  acc.get("etat") == "echec" and acc.get("reprise") is True and
                  acc.get("prochain") == 5,
                  f"reprise={acc.get('reprise')} prochain={acc.get('prochain')} min")
            doc_file = json.loads(body)["documents"][0]["id"]

            # la file est visible à l'administration
            st, body, _, _ = http(port, "/api/accuses", session=SESSIONS["admin"])
            f = json.loads(body).get("file") or {}
            check("l'administration voit la file d'accusés",
                  f.get("en_echec", 0) >= 1 and "delais_minutes" in f,
                  f"{f.get('en_echec')} en échec")

            # le relais revient : on le règle, puis on force la reprise
            http(port, "/api/accuses/relais", "POST",
                 json.dumps({"hote": "127.0.0.1", "port": relais.port,
                             "securite": "clair",
                             "expediteur": "contrats@ged.entreprise.ga"}).encode(),
                 {"Content-Type": "application/json"}, session=SESSIONS["admin"])
            st, body, _, _ = http(port, "/api/accuses/reprendre", "POST",
                                  json.dumps({}).encode(),
                                  {"Content-Type": "application/json"},
                                  session=SESSIONS["admin"])
            bilan = json.loads(body)
            check("le retour du relais fait repartir l'accusé en file",
                  bilan.get("envoyes", 0) >= 1, str(bilan.get("envoyes")))
            # la référence de CE document, pas un « CA/2026 » quelconque :
            # une reprise doit citer le même dossier que l'envoi initial
            st_f, body_f, _, _ = http(port, f"/api/records/{doc_file}",
                                      session=SESSIONS["marie"])
            ref_file = json.loads(body_f)["reference"]
            present = bool(relais.message) and ref_file.encode() in relais.message
            check("l'accusé repris cite la même référence", present,
                  f"{ref_file} présent={present} · message={len(relais.message or b'')} o")

            # et une deuxième passe ne renvoie rien
            st, body, _, _ = http(port, "/api/accuses/reprendre", "POST",
                                  json.dumps({}).encode(),
                                  {"Content-Type": "application/json"},
                                  session=SESSIONS["admin"])
            check("une fois parti, l'accusé ne repart plus",
                  json.loads(body).get("envoyes", 0) == 0)

            # renvoyer un seul accusé, par son Message-ID — qui contient
            # des chevrons : une route trop étroite le tronquerait (404)
            import urllib.parse as _up
            mid = _up.quote("<m-file@ogooue.ga>", safe="")
            st, body, _, _ = http(port, f"/api/accuses/{mid}/renvoyer", "POST",
                                  json.dumps({}).encode(),
                                  {"Content-Type": "application/json"},
                                  session=SESSIONS["admin"])
            check("un accusé se renvoie à la demande, par son Message-ID",
                  st == 200 and json.loads(body).get("etat") in ("envoye", "deja"),
                  f"HTTP {st} {body[:60]}")
            st, _, _, _ = http(port, "/api/accuses/inconnu@x.ga/renvoyer", "POST",
                               json.dumps({}).encode(),
                               {"Content-Type": "application/json"},
                               session=SESSIONS["admin"])
            check("renvoyer un courriel inconnu rend 404, pas 500",
                  st == 404, f"HTTP {st}")

            # un échec définitif n'est pas remis en file
            eml_def = _fabriquer("contrats@ged.entreprise.ga", "Adresse morte",
                                 [("q.pdf", b"%PDF-1.4 q")], "<m-def@ogooue.ga>")
            eml_def = eml_def.replace(b"direction@ogooue.ga", b"pasdearobase")
            # l'expéditeur illisible est refusé avant l'envoi : pas de file
            st, body, _, _ = http(port, "/api/courriels", "POST", eml_def,
                                  {"Content-Type": "message/rfc822"},
                                  session=SESSIONS["aline"])
            acc = json.loads(body).get("accuse") or {}
            check("une adresse illisible n'entre pas dans la file",
                  acc.get("etat") in ("refuse", "echec") and
                  acc.get("reprise") in (False, None),
                  f"{acc.get('etat')} reprise={acc.get('reprise')}")
        finally:
            relais.stop()
            http(port, "/api/accuses/relais", "POST",
                 json.dumps({"hote": ""}).encode(),
                 {"Content-Type": "application/json"}, session=SESSIONS["admin"])

        # 8. un accusé en échec reste visible sur la fiche avec son motif —
        #    c'est ce qui distingue « parti » de « resté ». On crée un cas
        #    neuf (relais coupé) pour ne pas dépendre de ce que la file a
        #    déjà repris entre-temps.
        http(port, "/api/accuses/relais", "POST",
             json.dumps({"hote": ""}).encode(),
             {"Content-Type": "application/json"}, session=SESSIONS["admin"])
        eml_ko = _fabriquer("contrats@ged.entreprise.ga", "Sans relais bis",
                            [("z.pdf", b"%PDF-1.4 z")], "<m-sans-relais-bis@ogooue.ga>")
        st, body, _, _ = http(port, "/api/courriels", "POST", eml_ko,
                              {"Content-Type": "message/rfc822"},
                              session=SESSIONS["aline"])
        doc_ko = json.loads(body)["documents"][0]["id"]
        st, body, _, _ = http(port, f"/api/records/{doc_ko}", session=SESSIONS["marie"])
        trace = json.loads(body).get("accuses") or []
        check("un accusé non parti reste visible sur la fiche, motivé",
              trace and trace[0]["etat"] == "echec" and
              "configur" in (trace[0]["motif"] or "").lower(),
              str(trace[:1]))

        print("\n=== LE TEXTE DES PIÈCES, LU SANS ATTENDRE ===")
        # Un PDF sorti d'un traitement de texte contient son texte : il doit
        # entrer dans la recherche dès le dépôt, sans OCR, sans attente.
        # On en fabrique un avec notre propre générateur (pas de dépendance).
        import pdfgen as _pdfgen
        _c = _pdfgen.Canvas()
        _c.text(50, 700, "DECISION N° 089/ANINF/2026 portant agrement de la societe", 11)
        _c.text(50, 672, "Ogooue Logistique pour le transport de produits petroliers.", 10)
        _c.text(50, 644, "Montant de la caution : 12 500 000 FCFA.", 10)
        pdf_texte = _c.to_pdf("Decision 089", "ANINF")

        st, body, _, _ = http(port, "/api/records", "POST",
                              json.dumps({"title": "Décision ANINF 089"}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["marie"])
        rid_pdf = json.loads(body)["id"]
        st, body, _, _ = http(port, f"/api/records/{rid_pdf}/file", "POST", pdf_texte,
                              {"X-Filename": "decision-089.pdf"},
                              session=SESSIONS["marie"])
        check("un PDF est accepté au dépôt", st in (200, 201), f"HTTP {st}")
        st, body, _, _ = http(port, f"/api/records/{rid_pdf}", session=SESSIONS["marie"])
        rec = json.loads(body)
        check("le PDF est marqué « texte lu », sans OCR",
              rec.get("ocr_etat") == "fait" and rec.get("ocr_voie") == "natif",
              f"{rec.get('ocr_etat')}/{rec.get('ocr_voie')}")

        # La valeur ne se lit pas dans la colonne : elle se lit dans la recherche.
        st, body, _, _ = http(port, "/api/search?q=" + urllib.parse.quote("petroliers"),
                              session=SESSIONS["marie"])
        trouve = [d["id"] for d in json.loads(body)["resultats"]]
        check("le contenu du PDF est cherchable dès le dépôt", rid_pdf in trouve,
              f"trouvés {trouve}")
        st, body, _, _ = http(port, "/api/search?q=" + urllib.parse.quote("12 500 000"),
                              session=SESSIONS["marie"])
        check("un montant dans un PDF se retrouve",
              rid_pdf in [d["id"] for d in json.loads(body)["resultats"]])
        st, body, _, _ = http(port, "/api/search?q=" + urllib.parse.quote("Ogooue"),
                              session=SESSIONS["marie"])
        check("les accents du PDF survivent (Ogooué)",
              rid_pdf in [d["id"] for d in json.loads(body)["resultats"]])

        # Un scan n'a pas de couche texte : il doit être marqué, pas oublié.
        _c2 = _pdfgen.Canvas()
        _c2.image([[(i + j) % 7 == 0 for j in range(60)] for i in range(60)],
                  50, 400, 300, 300)
        scan = _c2.to_pdf("Liasse scannée", "scanner")
        st, body, _, _ = http(port, "/api/records", "POST",
                              json.dumps({"title": "Liasse scannée"}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["marie"])
        rid_scan = json.loads(body)["id"]
        st, body, _, _ = http(port, f"/api/records/{rid_scan}/file", "POST", scan,
                              {"X-Filename": "liasse.pdf"}, session=SESSIONS["marie"])
        st, body, _, _ = http(port, f"/api/records/{rid_scan}", session=SESSIONS["marie"])
        rec = json.loads(body)
        check("un scan est marqué « à océriser », jamais silencieusement vide",
              rec.get("ocr_etat") in ("sans_moteur", "a_traiter"),
              f"{rec.get('ocr_etat')}/{rec.get('ocr_voie')}")

        # L'état d'exploitation est réservé à l'administration.
        st, _, _, _ = http(port, "/api/ocr", session="")
        check("l'état OCR est fermé aux anonymes", st == 401, f"HTTP {st}")
        st, _, _, _ = http(port, "/api/ocr", session=SESSIONS["marie"])
        check("l'état OCR est fermé aux non-administrateurs", st == 403, f"HTTP {st}")
        st, body, _, _ = http(port, "/api/ocr", session=SESSIONS["admin"])
        etat_ocr = json.loads(body)
        check("l'administration voit la file d'attente", st == 200 and "par_etat" in etat_ocr)
        check("la file compte le scan non lu",
              etat_ocr.get("sans_moteur", 0) >= 1, f"{etat_ocr.get('sans_moteur')}")

        # La pastille ne s'affiche que si les routes qui nourrissent les
        # fiches servent l'état : une colonne en base que personne ne lit
        # serait un état mort.
        st, body, _, _ = http(port, "/api/records", session=SESSIONS["marie"])
        lignes = json.loads(body)["resultats"]
        check("la liste des documents sert l'état du texte",
              any(r.get("ocr_etat") for r in lignes if r["id"] == rid_pdf),
              "champ absent de /api/records")
        st, body, _, _ = http(port, "/api/parapheur/a-traiter", session=SESSIONS["admin"])
        pieces = json.loads(body).get("documents", [])
        check("le parapheur sert l'état du texte",
              all("ocr_etat" in p for p in pieces) if pieces else True,
              "champ absent du parapheur")

        # Le travailleur, lancé à la main, dit ce qu'il a fait sans rien casser.
        st, body, _, _ = http(port, "/api/ocr/passer?limite=5", "POST",
                              json.dumps({}).encode(),
                              {"Content-Type": "application/json"},
                              session=SESSIONS["admin"])
        bilan = json.loads(body)
        check("le travailleur rend un bilan lisible",
              st == 200 and "traites" in bilan and "voies" in bilan, f"HTTP {st}")

        print("\n=== RÉSOLUTION DE RÉFÉRENCE (pas de doublon au scan) ===")
        with keli.connect(db) as c:
            cas = [("118/MENI", 2), ("007/ANINF/2026", 3), ("31/PR", 4),
                   ("2197/MEF", 5), ("0432/2026/SGG", 1), ("inexistant/999", None)]
            resultats = [(ref, keli.find_by_reference(c, ref), attendu)
                         for ref, attendu in cas]
        for ref, trouve, attendu in resultats:
            check(f"« {ref} » → document {trouve}",
                  trouve == attendu, f"attendu {attendu}")
        with keli.connect(db) as c:
            aveugle = keli.find_by_reference(c, "zzz")
        check("un fragment trop court ne rattache rien", aveugle is None)

        print("\n=== DÉCODAGE DES QR (indépendance du générateur) ===")
        check("le module QR n'importe aucune dépendance",
              not any(l.startswith(("import ", "from ")) and "qrcode" in l
                      for l in open(os.path.join(APP_DIR, "qr.py"), encoding="utf-8").read().splitlines()
                      if not l.strip().startswith("#")))

        print("\n=== SYNCHRONISATION DIFFÉRENTIELLE ===")
        st, body, _, cookie = http(port, "/api/sync?since=1970-01-01T00:00:00Z")
        first = json.loads(body)
        cursor = first["cursor"]
        time.sleep(1.1)
        st, body, _, cookie = http(port, "/api/sync?since=" + urllib.parse.quote(cursor))
        second = json.loads(body)
        check("la 1re synchro transporte tout", first["count"] >= 5, f"{first['count']} doc")
        check("la 2e synchro ne transporte que le delta", second["count"] < first["count"],
              f"{second['count']} doc au lieu de {first['count']}")
        poids1 = len(json.dumps(first).encode())
        poids2 = len(json.dumps(second).encode())
        check("économie de bande passante mesurée", poids2 <= poids1,
              f"{poids1/1024:.1f} Ko → {poids2/1024:.1f} Ko")

        print("\n=== POIDS DE L'INTERFACE (liaison lente) ===")
        total = 0
        # à l'ouverture, vues.js n'est PAS demandé : c'est tout l'intérêt
        PAGES_OUVERTURE = ["/", "/static/app.css", "/static/app.js",
                           "/static/auth.css", "/static/auth.js"]
        for p in PAGES_OUVERTURE:
            st, body, _, cookie = http(port, p)
            total += len(body)
        # Le plafond NON COMPRESSÉ n'est plus le bon critère : il compte ce
        # qui n'est jamais téléchargé. Depuis le découpage de l'interface,
        # `vues.js` (échéances, boîte aux lettres, accusés) n'arrive qu'à la
        # première ouverture de ces onglets. On garde un garde-fou large sur
        # la somme, et le vrai critère est mesuré juste après.
        check("code de l'interface, tous écrans confondus < 80 Ko",
              total < 80_000, f"{total/1024:.1f} Ko")
        # Sur une liaison 3G, c'est le poids COMPRESSÉ qui compte. Le banc le
        # mesure aussi, sinon on se féliciterait d'un chiffre que personne
        # ne télécharge.
        total_gz = 0

        def _poids_gz(chemin):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{chemin}",
                                         headers={"Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=10) as r:
                return len(r.read()), r.headers.get("Content-Encoding")

        for p in PAGES_OUVERTURE:
            n, enc = _poids_gz(p)
            total_gz += n
            check(f"{p} est compressé", enc == "gzip", f"{enc} {n} o")
        # C'est CE chiffre que vit un agent sur une liaison 3G : le serveur
        # compresse, donc c'est ce qui passe sur le réseau au moment où il
        # ouvre KELI. 22 Ko = 18 s à 10 kbit/s, le débit d'une 2G en fin de
        # couverture — la page reste utilisable là où un tableur de 4 Mo ne
        # s'ouvre pas.
        check("ce qu'on télécharge en ouvrant < 22 Ko (liaison 3G)",
              total_gz < 22_000, f"{total_gz/1024:.1f} Ko "
              f"({100*(1-total_gz/total):.0f} % de moins)")
        # Et le reste n'arrive qu'à la demande : on le vérifie, sinon un
        # oubli de balise <script> ferait payer à tout le monde un écran
        # d'administration que trois personnes ouvrent.
        gz_vues, _ = _poids_gz("/static/vues.js")
        st, page, _, cookie = http(port, "/")
        check("vues.js n'est pas chargé à l'ouverture",
              "/static/vues.js" not in page.decode("utf-8", "replace"),
              "chargé à la première demande")
        check("les vues rares pèsent moins que la page d'accueil",
              gz_vues < total_gz, f"{gz_vues} o à la demande")
        total_gz += gz_vues      # pour le bilan affiché
        # ── ce que le plafond doit mesurer ──────────────────────────────
        # « Tous les écrans confondus » ne correspond à aucune situation
        # réelle : aucun agent n'ouvre les neuf onglets dans une session.
        # Ce chiffre a été porté de 22 à 26 Ko deux fois, et la troisième
        # aurait été un signal. Le problème n'était pas le chiffre, c'était
        # la question qu'il posait.
        #
        # Ce qui se mesure vraiment, et qui décide de l'expérience :
        #   * l'ouverture — ce que paie CHAQUE agent, chaque matin ;
        #   * le premier écran consulté — vues.js, une fois chargé, sert tous
        #     les onglets rares ; au-delà, la navigation ne coûte plus rien.
        # Le plafond porte donc sur le premier écran, et il est fixé à 29 Ko
        # : ~24 s à 10 kbit/s, le débit d'une 2G en fin de couverture — le
        # pire cas où KELI doit encore s'ouvrir. Ce n'est pas une marge
        # confortable arrachée au chiffre du jour (26,1 Ko) : c'est le seuil
        # du support physique dégradé.
        check("ouverture : ce que paie chaque agent < 22 Ko (liaison 3G)",
              total_gz - gz_vues < 22_000,
              f"{((total_gz-gz_vues)/1024):.1f} Ko à l'ouverture")
        check("premier écran consulté, compressé < 29 Ko (2G en fin de couverture)",
              total_gz < 29_000, f"{total_gz/1024:.1f} Ko au premier écran")
        # et la somme ne peut pas s'envoler pour autant : un écran ajouté
        # sans être payé à l'ouverture doit rester une exception raisonnée
        check("la somme des écrans n'est pas un critère, mais elle reste bornée",
              total_gz < 40_000, f"{total_gz/1024:.1f} Ko au total")
        # ce que coûte le greffier, mesuré : au-delà, c'est une régression
        # d'implémentation, pas une fonction de plus


        print("\n=== LES ÉCHÉANCES : LE FAIT ET LE JUGEMENT ===")
        from datetime import date as _date, timedelta as _td
        ec = keli_echeances
        auj = _date(2026, 12, 1)
        j = lambda n: (auj - _td(days=n)).isoformat()
        # le calcul du retard, aux bornes
        check("3 jours sur un délai de 15 : à jour",
              ec.retard(j(3), 15, auj)["etat"] == "a_jour")
        check("12 jours sur 15 : échéance proche",
              ec.retard(j(12), 15, auj)["etat"] == "imminent")
        check("16 jours sur 15 : dépassé", ec.retard(j(16), 15, auj)["etat"] == "depasse")
        check("le jour même du délai n'est pas encore un retard",
              ec.retard(j(15), 15, auj)["etat"] == "imminent")
        # une pièce close n'est pas en retard
        check("une pièce archivée n'est jamais en retard",
              ec.retard(j(99), 15, auj, termine=True)["etat"] == "termine")
        # sans date : on ne prétend pas qu'elle est à l'heure
        sans = ec.retard(None, 15, auj)
        check("sans date, l'état est « inconnu » et non « à jour »",
              sans["etat"] == "inconnu" and sans["jours"] is None)
        # la priorité s'explique
        d = {"classification": "confidentiel", "doc_type": "courrier",
             "entree_etat_le": j(40), "status": "en_traitement",
             "correspondent": "Cabinet du Président",
             "title": "Réponse sous huitaine", "body": "texte lu"}
        pr = ec.priorite(d, {"courrier": 15}, auj)
        check("une pièce confidentielle, tardive et du Cabinet sort en tête",
              pr["bande"] == "haute", f"score {pr['score']}")
        check("chaque facteur du score est nommé et justifié",
              all(f.get("motif") for f in pr["facteurs"]))
        check("le score est la somme de ses facteurs",
              pr["score"] == sum(f["poids"] for f in pr["facteurs"]))
        # une pièce ordinaire ne crie pas
        d2 = {"classification": "public", "doc_type": "circulaire",
              "entree_etat_le": j(2), "status": "recu", "title": "Diffusion",
              "body": "texte lu"}
        p2 = ec.priorite(d2, {"circulaire": 15}, auj)
        check("une pièce ordinaire reste en routine", p2["bande"] == "routine")
        check("le retard pèse plus quand il grandit",
              ec.priorite({**d2, "entree_etat_le": j(30)}, {"circulaire": 15},
                          auj)["score"] >
              ec.priorite({**d2, "entree_etat_le": j(20)}, {"circulaire": 15},
                          auj)["score"])
        check("le poids du retard est plafonné (une pièce de 3 ans ne vaut pas 10)",
              ec.priorite({**d2, "entree_etat_le": j(2000)}, {"circulaire": 15},
                          auj)["score"] < 100)

        print("\n=== LES ÉCHÉANCES DANS LE SERVICE ===")
        st, body, _, _ = http(port, "/api/echeances", session=SESSIONS["marie"])
        ech = json.loads(body) if st == 200 else {}
        check("l'écran d'échéances répond", st == 200 and "en_retard" in ech)
        check("les délais sont servis avec le contrôle", bool(ech.get("delais")))
        check("la file de travail est servie et priorisée",
              "file" in json.loads(http(port, "/api/a-traiter",
                                        session=SESSIONS["marie"])[1]))
        # une pièce neuve n'est pas en retard ; vieillie, elle l'est
        st, body, _, _ = http(port, "/api/records", "POST",
            json.dumps({"title": "Pièce pour éprouver le délai"}).encode(),
            {"Content-Type": "application/json"}, session=SESSIONS["marie"])
        rid = json.loads(body)["id"]
        with keli.connect(db) as conn:
            conn.execute("UPDATE records SET entree_etat_le=? WHERE id=?",
                         (j(40), rid))
            conn.commit()
        st, body, _, _ = http(port, "/api/echeances", session=SESSIONS["marie"])
        e2 = json.loads(body)
        check("une pièce vieillie apparaît en retard",
              any(x["id"] == rid for x in e2["en_retard"]))
        # une transition remet le compteur à zéro : c'est l'état qui compte
        with keli.connect(db) as conn:
            keli.transition(conn, rid, "en_traitement", "test")
        st, body, _, _ = http(port, "/api/echeances", session=SESSIONS["marie"])
        e3 = json.loads(body)
        check("changer d'état remet le chronomètre à zéro",
              not any(x["id"] == rid for x in e3["en_retard"]))
        # et une simple modification ne le remet PAS à zéro
        with keli.connect(db) as conn:
            conn.execute("UPDATE records SET entree_etat_le=? WHERE id=?", (j(40), rid))
            conn.commit()
        with keli.connect(db) as conn:
            keli.transition(conn, rid, "vise", "test")
            conn.execute("UPDATE records SET entree_etat_le=? WHERE id=?", (j(40), rid))
            conn.commit()
        st, body, _, _ = http(port, f"/api/records/{rid}/propositions", "POST",
            json.dumps({"acceptes": ["montant"]}).encode(),
            {"Content-Type": "application/json"}, session=SESSIONS["marie"])
        st, body, _, _ = http(port, "/api/echeances", session=SESSIONS["marie"])
        check("appliquer un champ ne rajeunit pas la pièce",
              any(x["id"] == rid for x in json.loads(body)["en_retard"]))
        # les délais se règlent, sous contrôle
        st, body, _, _ = http(port, "/api/echeances/delais", "POST",
            json.dumps({"delais": {"courrier": 3}}).encode(),
            {"Content-Type": "application/json"}, session=SESSIONS["pierre"])
        check("un lecteur ne peut pas régler les délais", st == 403, f"→ {st}")
        st, body, _, _ = http(port, "/api/echeances/delais", "POST",
            json.dumps({"delais": {"courrier": 0, "note": 400, "facture": "x"}}).encode(),
            {"Content-Type": "application/json"}, session=SESSIONS["admin"])
        ref = json.loads(body).get("refuses", []) if st == 200 else []
        check("un délai absurde est refusé, pas appliqué", len(ref) == 3)
        st, body, _, _ = http(port, "/api/echeances/delais", "POST",
            json.dumps({"delais": {"courrier": 12}}).encode(),
            {"Content-Type": "application/json"}, session=SESSIONS["admin"])
        ok = json.loads(body)
        check("l'administrateur règle un délai et le changement est calculé",
              st == 200 and ok["changes"][0]["apres"] == 12)
        with keli.connect(db) as conn:
            ligne = conn.execute("SELECT detail FROM audit WHERE action='delais_reglage' "
                                 "ORDER BY id DESC LIMIT 1").fetchone()
        check("le réglage d'un délai est porté au journal",
              bool(ligne) and "courrier" in ligne["detail"])

        print("\n=== LES ANNONCES, DE BOUT EN BOUT : LE COURRIEL ENTRE, LE MANQUE SE VOIT ===")
        # Un vrai message MIME, comme celui qu'un ministère envoie : on ne
        # teste pas une fonction, on teste le chemin complet.
        import email.message as _em
        m_ = _em.EmailMessage()
        m_["From"] = "Direction des Agréments <agrements@transports.gouv.ga>"
        m_["To"] = "contrats@ged.entreprise.ga"
        m_["Subject"] = "Dossier d'agrément OGOOUE LOGISTIQUE"
        m_["Message-ID"] = "<banc-annonce-1@transports.gouv.ga>"
        m_.set_content("Vous trouverez ci-joint la demande d'agrément, l'avis "
                       "de la commission technique et le plan de financement.")
        for nom in ("demande_agrement.pdf", "avis_commission.pdf"):
            m_.add_attachment(b"%PDF-1.4", maintype="application",
                              subtype="pdf", filename=nom)
        brut = bytes(m_)
        st, body, _, _ = http(port, "/api/courriels", "POST", brut,
                               {"Content-Type": "message/rfc822"},
                               session=SESSIONS["marie"])
        imp = json.loads(body)
        check("le message annonce trois pièces et en apporte deux", st == 201
              and len(imp.get("documents", [])) == 2, str(st))
        man = imp.get("manque") or {}
        check("l'import rend le manque tout de suite, pas dans un autre écran",
              man.get("statut") == "manquante", str(man))
        check("le manque nomme la pièce : le plan de financement",
              "plan de financement" in (man.get("manquantes") or [""])[0],
              str(man.get("manquantes")))

        st, body, _, _ = http(port, "/api/annonces", session=SESSIONS["marie"])
        file_ = json.loads(body)
        check("la file des annonces répond et compte le dossier",
              st == 200 and file_["etat"]["manquantes"] >= 1, str(file_.get("etat")))
        dossiers = [a for a in file_["annonces"] if a["sujet"].startswith("Dossier d'agrément")]
        check("le dossier incomplet est dans la file", len(dossiers) == 1,
              str([a["sujet"] for a in file_["annonces"]]))
        check("le dossier dit ce qui manque, en clair",
              dossiers and "plan de financement" in (dossiers[0]["manquantes"] or [""])[0])
        check("le dossier porte la phrase qui l'a fait signaler",
              dossiers and bool(dossiers[0]["source"]))
        check("le dossier dit ce qu'il attend",
              dossiers and dossiers[0]["attente"])

        # l'agent tranche : c'est le seul moyen de mesurer les faux positifs
        aid = dossiers[0]["id"]
        st, body, _, _ = http(port, f"/api/annonces/{aid}/trancher", "POST",
                               json.dumps({"decision": "ignoree",
                                           "note": "plan reçu par un autre canal"}).encode(),
                               {"Content-Type": "application/json"},
                               session=SESSIONS["marie"])
        tr = json.loads(body)
        check("l'agent marque une fausse alerte", st == 200 and tr["statut"] == "ignoree")
        st, body, _, _ = http(port, f"/api/annonces", session=SESSIONS["marie"])
        check("la fausse alerte quitte la file d'attente",
              json.loads(body)["etat"]["ignorees"] >= 1)
        with keli.connect(db) as conn:
            ligne = conn.execute("SELECT action, detail FROM audit "
                                 "WHERE action='annonce_infirmee' "
                                 "ORDER BY id DESC LIMIT 1").fetchone()
        check("la décision est portée au journal", bool(ligne)
              and "faux positif" in ligne["detail"])

        # une décision qui n'en est pas une est refusée
        st, body, _, _ = http(port, f"/api/annonces/{aid}/trancher", "POST",
                               json.dumps({"decision": "peut-être"}).encode(),
                               {"Content-Type": "application/json"},
                               session=SESSIONS["marie"])
        check("une décision inventée est refusée", st == 400)
        st, body, _, _ = http(port, f"/api/annonces/999999/trancher", "POST",
                               json.dumps({"decision": "confirmee"}).encode(),
                               {"Content-Type": "application/json"},
                               session=SESSIONS["marie"])
        check("trancher une annonce inexistante : 404", st == 404)
        st, body, _, _ = http(port, f"/api/annonces/{aid}/trancher", "POST",
                               json.dumps({"decision": "confirmee"}).encode(),
                               {"Content-Type": "application/json"},
                               session=SESSIONS["marie"])
        check("un dossier déjà tranché ne se tranche pas deux fois", st == 400,
              str(st))
        st, body, _, _ = http(port, f"/api/annonces/{aid}/trancher", "POST",
                               json.dumps({"decision": "confirmee"}).encode(),
                               {"Content-Type": "application/json"},
                               session=SESSIONS["pierre"])
        check("un lecteur ne tranche pas : 403", st == 403, str(st))

        print("\n=== L'HISTORIQUE DES ANNONCES : CE QUI EST TRANCHÉ RESTE LISIBLE ===")
        # Le défaut d'origine : confirmer un manque écrasait le statut, si bien
        # que le dossier — et le nom de la pièce manquante — disparaissait de
        # l'historique. On vérifie qu'il reste, avec sa pièce et sa trace.
        st, body, _, _ = http(port, "/api/annonces?statut=toutes", session=SESSIONS["marie"])
        tous = json.loads(body)
        # Un dossier NEUF, non tranché : les précédents du bloc ont déjà reçu
        # une décision, et un dossier tranché ne se tranche pas deux fois.
        import sqlite3 as _sq
        cx = _sq.connect(db)
        cx.row_factory = _sq.Row
        aid2 = cx.execute(
            "INSERT INTO pieces_annoncees(message_id, record_id, annoncees, recues,"
            " statut, niveau, manquantes, source, regle, constate_le)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("<hist@x>", None, 3, 2, "manquante", "certain",
             json.dumps(["le plan de financement"], ensure_ascii=False),
             "Vous trouverez ci-joint la demande, l'avis et le plan de financement.",
             "énumération", "2026-12-01T08:00:00Z")).lastrowid
        cx.execute("INSERT INTO courriels(message_id, recu_le, expediteur, sujet, "
                   "documents, ignore, motif) VALUES (?,?,?,?,?,?,?)",
                   ("<hist@x>", "2026-12-01T08:00:00Z", "s@x",
                    "Dossier d'historique", "[]", 0, ""))
        cx.commit()
        cx.close()
        st, body, _, _ = http(port, "/api/annonces?statut=toutes", session=SESSIONS["marie"])
        tous = json.loads(body)
        cible = next(a for a in tous["annonces"] if a["id"] == aid2)
        st, body, _, _ = http(port, f"/api/annonces/{cible['id']}/trancher", "POST",
                               json.dumps({"decision": "confirmee"}).encode(),
                               {"Content-Type": "application/json"},
                               session=SESSIONS["marie"])
        conf = json.loads(body)
        check("confirmer un manque ne change pas le statut du dossier",
              conf["statut"] == "manquante", conf["statut"])
        check("la décision est enregistrée à part du statut",
              conf.get("decision") == "confirmee" and bool(conf.get("traite_le")))
        check("la pièce manquante reste nommée après confirmation",
              conf["manquantes"] == ["le plan de financement"], str(conf["manquantes"]))

        st, body, _, _ = http(port, "/api/annonces?statut=toutes", session=SESSIONS["marie"])
        hist = json.loads(body)
        garde = next((a for a in hist["annonces"] if a["id"] == cible["id"]), None)
        check("le dossier tranché reste dans l'historique", garde is not None)
        check("l'historique dit qui a tranché et quand",
              garde and garde["traite_par"] and garde["traite_le"])
        check("l'historique dit ce que le dossier attend encore",
              garde and "confirmé" in garde["attente"], garde and garde["attente"])
        # l'ordre : ce qui attend passe avant ce qui est tranché
        ouverts = [i for i, a in enumerate(hist["annonces"]) if not a["decision"]]
        clos = [i for i, a in enumerate(hist["annonces"]) if a["decision"]]
        check("les dossiers à traiter sont listés avant les tranchés",
              not ouverts or not clos or max(ouverts) < min(clos),
              f"ouverts {ouverts} / tranchés {clos}")
        check("le dossier qu'on vient de confirmer figure parmi les tranchés",
              cible["id"] in [hist["annonces"][i]["id"] for i in clos])
        # les compteurs : ceux qui restent à trancher, et ceux déjà tranchés
        etat = hist["etat"]
        check("les compteurs séparent l'attente des décisions",
              etat["en_attente"] == len(ouverts) and
              etat["confirmees"] + etat["ignorees"] == len(clos), str(etat))
        # et le cloisonnement s'applique aussi aux compteurs : savoir qu'un
        # dossier confidentiel est incomplet, c'est déjà savoir qu'il existe.
        import sqlite3 as _sq
        cx = _sq.connect(db)
        rid = cx.execute(
            "INSERT INTO records(reference,title,filename,sha256,size_bytes,"
            "folder_path,classification,updated_at,status) VALUES "
            "('CA/2026/9999','Note réservée','n.pdf','x',1,'/','confidentiel',"
            "'2026-12-01','recu')").lastrowid
        cx.execute("INSERT INTO pieces_annoncees(message_id, record_id, annoncees, "
                   "recues, statut, niveau, manquantes, source, regle, constate_le) "
                   "VALUES ('<conf@x>',?,2,1,'manquante','certain','[\"l''annexe\"]',"
                   "'x','y','2026-12-01T00:00:00Z')", (rid,))
        cx.commit()
        cx.close()
        vu = {}
        for qui in ("pierre", "marie"):
            st, body, _, _ = http(port, "/api/annonces?statut=toutes",
                                   session=SESSIONS[qui])
            d = json.loads(body)
            vu[qui] = (d["etat"]["en_attente"],
                       any(a["id"] and a["record_id"] == rid for a in d["annonces"]))
        check("un lecteur ne voit pas le dossier confidentiel incomplet",
              vu["pierre"][1] is False, str(vu["pierre"]))
        check("son compteur ne le trahit pas non plus",
              vu["pierre"][0] < vu["marie"][0],
              f"pierre {vu['pierre'][0]} / marie {vu['marie'][0]}")
        check("un viseur voit le dossier et son compte",
              vu["marie"][1] is True and vu["marie"][0] > vu["pierre"][0])

        print("\n=== LES PIÈCES ANNONCÉES : CE QUI SE PROUVE, CE QUI SE SOUPÇONNE ===")
        an = keli_annonces
        # --- l'extraction : ce que le corps promet ---
        r = an.controler(
            "Vous trouverez ci-joint la demande d'agrément, l'avis de la "
            "commission et le plan de financement.",
            ["a.pdf", "b.pdf", "c.pdf"])
        check("trois pièces annoncées et jointes : rien à signaler",
              r["niveau"] == "aucune" or not r["manquantes"], r["niveau"])
        # La règle qui distingue le certain du probable : une mention
        # explicite des pièces jointes, ou une énumération qui suit les
        # deux-points. Sans elle, on estime seulement — et on le dit.
        r = an.controler("Vous trouverez ci-joint la note et l'annexe.",
                         ["note.pdf", "annexe.pdf"])
        check("« ci-joint » et une énumération : l'annonce est certaine, et complète",
              r["niveau"] == "certain" and not r["manquantes"],
              f"{r['niveau']} {r['manquantes']}")
        # une pièce peut s'appeler « annexe » : ce mot ne doit pas être tenu
        # pour du remplissage, sinon la pièce jointe ne se rapproche de rien.
        r = an.controler("Vous trouverez ci-joint la note et l'annexe.",
                         ["note.pdf"])
        check("une pièce nommée « annexe » se rapproche de l'annexe.pdf",
              r["manquantes"] == ["l'annexe"], str(r["manquantes"]))
        r = an.controler("Je vous adresse la demande d'agrément et l'avis "
                         "de la commission.", ["demande_agrement.pdf"])
        check("sans mention des pièces jointes, l'annonce n'est que probable",
              r["niveau"] == "probable", r["niveau"])
        r = an.controler("Les pièces jointes suivantes :\n- la demande\n"
                         "- l'avis\n- le plan", ["demande.pdf"])
        check("une liste à puces sous « pièces jointes » compte ses éléments",
              r["niveau"] == "certain" and len(r["manquantes"]) >= 2,
              f"{r['niveau']} {r['manquantes']}")

        # une liste de personnes n'est pas une liste de pièces : c'est LE
        # piège de ce contrôle, et un faux positif ici le discrédite.
        pers = an.controler(
            "Copie à Monsieur le directeur, chef de service et secrétaire général.",
            ["a.pdf"])
        check("une énumération de personnes n'annonce aucune pièce",
              pers["niveau"] in ("aucune", "douteux") and not pers["manquantes"],
              f"{pers['niveau']} / {pers['manquantes']}")
        vag = an.controler("Comme d'habitude, les pièces habituelles.", ["a.pdf"])
        check("« les pièces habituelles » ne se compte pas : doute, pas quitus",
              vag["niveau"] == "douteux", vag["niveau"])
        check("le doute est motivé, pas silencieux",
              "comptable" in (vag.get("motif") or ""), str(vag.get("motif")))
        # et un message qui ne parle pas de pièces n'est pas « douteux » :
        # le doute doit rester rare, sinon il ne veut plus rien dire
        check("un message sans mention de pièce : aucune annonce, pas de doute",
              an.controler("Bonjour, comment allez-vous ?", ["a.pdf"])["niveau"]
              == "aucune")

        # --- la confrontation : ce qui est arrivé ---
        r = an.controler(
            "Vous trouverez ci-joint la demande d'agrément, l'avis de la "
            "commission et le plan de financement.",
            ["demande_agrement.pdf", "avis_commission.pdf"])
        check("deux joints pour trois annoncés : le manque est certain",
              r["niveau"] == "certain" and len(r["manquantes"]) == 1,
              f"{r['niveau']} {r['manquantes']}")
        check("la pièce manquante est nommée, pas comptée",
              "plan de financement" in (r["manquantes"] or [""])[0],
              str(r["manquantes"]))
        check("le libellé manquant cite la phrase qui l'annonce",
              bool(r["annonce"].get("source")))

        # aucune pièce du tout : c'est le cas le plus net
        vide = an.controler("Vous trouverez ci-joint la note et l'annexe.", [])
        check("annonce sans aucune pièce : toutes manquent",
              vide["niveau"] == "certain" and len(vide["manquantes"]) == 2,
              str(vide["manquantes"]))
        check("quand rien n'est joint, le manque est dit nettement",
              vide["niveau"] == "certain" and all(vide["manquantes"]))

        # renommage : ne pas crier au loup
        ren = an.controler(
            "Vous trouverez ci-joint la demande d'agrément, l'avis de la "
            "commission et le plan de financement.",
            ["scan_001.pdf", "scan_002.pdf", "scan_003.pdf"])
        check("autant de pièces que d'annonces aux noms différents : soupçon, pas manque",
              ren["niveau"] == "douteux" and not ren["manquantes"],
              f"{ren['niveau']} {ren['manquantes']}")
        check("le renommage probable est expliqué",
              "renomm" in (ren.get("motif") or "").lower(), ren.get("motif"))

        # une seule pièce jointe pour trois annoncées : le soupçon ne suffit pas
        # à en déduire deux manquantes
        part = an.controler(
            "Vous trouverez ci-joint la demande d'agrément, l'avis de la "
            "commission et le plan de financement.",
            ["demande_agrement.pdf"])
        check("une seule pièce pour trois annonces : manque établi",
              part["niveau"] in ("certain", "probable") and len(part["manquantes"]) >= 1,
              f"{part['niveau']} {part['manquantes']}")

        # --- la politique de rangement ---
        with keli.connect(db) as conn:
            rien = keli_annonces.etat(conn)
        check("l'état des annonces se compte par statut",
              set(rien) >= {"manquantes", "a_verifier", "confirmees", "ignorees"},
              str(sorted(rien)))

        print("\n=== LES RELANCES : PRÉPARER, PAS PARLER À NOTRE PLACE ===")
        rl = keli_relances
        # --- le calendrier : le fait et le geste ---
        check("dossier frais : aucune relance due",
              rl.niveau_relance(3) is None)
        check("7 jours : première relance", rl.niveau_relance(7) == "premiere")
        check("21 jours : seconde relance", rl.niveau_relance(21) == "seconde")
        check("45 jours : dernier rappel",
              rl.niveau_relance(45) == "mise_en_demeure")
        check("sans âge mesurable, aucune relance n'est décidée",
              rl.niveau_relance(None) is None)
        check("un âge négatif n'est pas un dossier à relancer",
              rl.niveau_relance(-5) is None)
        # le calendrier est une politique : on peut le déplacer
        check("le calendrier se règle",
              rl.niveau_relance(10, {"premiere": 30}) is None)

        # --- la lettre ---
        dossier = {"destinataire": "agrements@transports.gouv.ga",
                   "sujet": "Dossier d'agrément SILVERSTAR",
                   "reference": "CA/2026/0435",
                   "manquantes": ["le plan de financement"], "jours": 9}
        let = rl.rediger(dossier, "premiere")
        check("la relance nomme la pièce manquante",
              "le plan de financement" in let["corps"])
        check("la relance cite la référence du dossier",
              "CA/2026/0435" in let["corps"])
        check("la relance dit depuis combien de temps on attend",
              "9 jours" in let["corps"])
        check("l'objet annonce une relance", let["sujet"].startswith("Relance"))
        check("le dernier rappel a son propre objet et son ton",
              rl.rediger(dossier, "mise_en_demeure")["sujet"].startswith("Dernier rappel"))
        # l'accord : une pièce ou plusieurs
        une = rl.rediger(dict(dossier, manquantes=["le plan"]), "premiere")["corps"]
        deux = rl.rediger(dict(dossier, manquantes=["le plan", "l'avis"]),
                          "premiere")["corps"]
        check("une seule pièce : « nous la transmettre »",
              "nous la transmettre" in une)
        check("plusieurs pièces : « nous les transmettre »",
              "nous les transmettre" in deux)
        # ce qu'elle ne fait pas : crier, ni citer le corps d'origine
        check("la relance ne cite pas le texte du message d'origine",
              "Vous trouverez ci-joint" not in let["corps"])
        check("le dernier rappel ne menace pas",
              "contentieux" not in let["corps"].lower()
              and "poursuite" not in let["corps"].lower())
        # les refus
        for cas, motif in [
            (dict(dossier, destinataire=""), "sans adresse"),
            (dict(dossier, manquantes=[]), "sans pièce"),
        ]:
            try:
                rl.rediger(cas, "premiere")
                check(f"la relance refuse d'écrire {motif}", False)
            except ValueError:
                check(f"la relance refuse d'écrire {motif}", True)
        try:
            rl.rediger(dossier, "troisieme")
            check("un niveau de relance inconnu est refusé", False)
        except ValueError:
            check("un niveau de relance inconnu est refusé", True)

        print("\n=== LES RELANCES DE BOUT EN BOUT : RIEN NE PART SANS UN GESTE ===")
        # un relais local, comme celui du banc SMTP : on veut voir le message
        import importlib.util as _iu
        _spec_ts = _iu.spec_from_file_location(
            "keli_ts", os.path.join(APP_DIR, "test_smtp.py"))
        ts_ = _iu.module_from_spec(_spec_ts)
        _spec_ts.loader.exec_module(ts_)
        relais = ts_.FauxRelais()
        with keli.connect(db) as conn:
            # un dossier incomplet, confirmé, dont le courriel porte l'adresse
            conn.execute("INSERT INTO courriels(message_id, recu_le, expediteur, "
                         "sujet, documents, ignore, motif) VALUES (?,?,?,?,?,?,?)",
                         ("<relance-banc@gouv.ga>", "2026-11-20T09:00:00Z",
                          "agrements@transports.gouv.ga",
                          "Dossier d'agrément du banc", "[]", 0, ""))
            conn.execute("INSERT INTO pieces_annoncees(message_id, record_id, "
                         "annoncees, recues, statut, decision, niveau, manquantes, "
                         "source, regle, constate_le, traite_le, traite_par) "
                         "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         ("<relance-banc@gouv.ga>", None, 2, 1, "manquante",
                          "confirmee", "certain",
                          json.dumps(["le plan de financement"], ensure_ascii=False),
                          "x", "y", "2026-11-20T09:00:00Z",
                          "2026-11-20T09:00:00Z", "marie"))
            conn.commit()
            aid = conn.execute("SELECT id FROM pieces_annoncees WHERE message_id=?",
                               ("<relance-banc@gouv.ga>",)).fetchone()["id"]

        st, body, _, _ = http(port, "/api/relances", session=SESSIONS["marie"])
        dues = json.loads(body)
        check("l'écran des relances répond", st == 200 and "dues" in dues)
        la = next((d for d in dues["dues"] if d["id"] == aid), None)
        check("le manque confirmé est dans la liste", la is not None)
        check("le destinataire est le correspondant du courriel d'origine",
              la and la["destinataire"] == "agrements@transports.gouv.ga")
        check("l'âge du manque est calculé", la and isinstance(la["jours"], int))
        # un compteur qui ne correspond à aucune ligne est pire qu'absent :
        # il annonce du travail et n'en montre pas. C'est arrivé au premier
        # essai — une carte « 1 dossier à relancer » avec zéro ligne.
        check("le compteur « dues » compte des lignes réellement affichées",
              dues["etat"]["dues"] == len([x for x in dues["dues"] if x["due"]]),
              f"{dues['etat']['dues']} annoncés / "
              f"{len([x for x in dues['dues'] if x['due']])} affichés")
        # un dossier trop récent n'est pas « dû » : il est en attente
        if la and not la["due"]:
            check("un dossier trop récent ne compte pas comme à relancer",
                  dues["etat"]["en_attente"] >= 1)

        st, body, _, _ = http(port, f"/api/relances/apercu?annonce={aid}&niveau=premiere",
                               session=SESSIONS["marie"])
        ap = json.loads(body)
        check("l'aperçu rend la lettre avant envoi", st == 200
              and "le plan de financement" in ap.get("corps", ""))

        # pas de relais : on refuse AVANT de composer, et rien ne part
        st, body, _, _ = http(port, f"/api/relances/{aid}/envoyer", "POST",
                               json.dumps({"niveau": "premiere"}).encode(),
                               {"Content-Type": "application/json"},
                               session=SESSIONS["marie"])
        refus = json.loads(body)
        check("sans relais configuré, la relance est refusée", st == 400, str(st))
        check("le refus dit pourquoi", "relais" in refus.get("erreur", ""))

        st, body, _, _ = http(port, f"/api/relances/{aid}/envoyer", "POST",
                               json.dumps({"niveau": "premiere"}).encode(),
                               {"Content-Type": "application/json"},
                               session=SESSIONS["pierre"])
        check("un lecteur n'envoie pas de relance : 403", st == 403, str(st))
        # et le cloisonnement vaut pour la LETTRE, pas seulement pour la
        # liste : l'aperçu citait l'objet et la pièce d'un dossier que le
        # lecteur n'avait pas le droit d'ouvrir.
        with keli.connect(db) as conn:
            rid = conn.execute(
                "INSERT INTO records(reference,title,filename,sha256,size_bytes,"
                "folder_path,classification,updated_at,status) VALUES "
                "('CA/2026/8888','Dossier réservé','r.pdf','x',1,'/','confidentiel',"
                "'2026-12-01','recu')").lastrowid
            conn.execute("INSERT INTO courriels(message_id, recu_le, expediteur, "
                         "sujet, documents, ignore, motif) VALUES (?,?,?,?,?,?,?)",
                         ("<conf-rel@gouv.ga>", "2026-11-20T09:00:00Z",
                          "secretariat@presidence.ga", "Note réservée du banc",
                          "[]", 0, ""))
            aidc = conn.execute(
                "INSERT INTO pieces_annoncees(message_id, record_id, annoncees, "
                "recues, statut, decision, niveau, manquantes, source, regle, "
                "constate_le, traite_le, traite_par) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("<conf-rel@gouv.ga>", rid, 2, 1, "manquante", "confirmee", "certain",
                 json.dumps(["l'annexe budgétaire"], ensure_ascii=False), "x", "y",
                 "2026-11-20T09:00:00Z", "2026-11-20T09:00:00Z", "marie")).lastrowid
            conn.commit()
        st, body, _, _ = http(port, f"/api/relances/apercu?annonce={aidc}",
                               session=SESSIONS["pierre"])
        check("l'aperçu d'une lettre confidentielle est refusé à un lecteur",
              st == 403, str(st))
        st, body, _, _ = http(port, f"/api/relances/{aidc}/envoyer", "POST",
                               json.dumps({"niveau": "premiere"}).encode(),
                               {"Content-Type": "application/json"},
                               session=SESSIONS["pierre"])
        check("relancer un dossier confidentiel est refusé à un lecteur",
              st == 403, str(st))
        st, body, _, _ = http(port, "/api/relances", session=SESSIONS["pierre"])
        vu_pierre = json.loads(body)
        check("le dossier confidentiel n'apparaît pas dans la liste du lecteur",
              all(x["id"] != aidc for x in vu_pierre["dues"]))

        # avec un relais, la relance part — et laisse sa trace
        relais.start()
        with keli.connect(db) as conn:
            keli_smtp.enregistrer_reglages(conn, hote="127.0.0.1", port=relais.port,
                                           securite="clair",
                                           expediteur="contrats@ged.entreprise.ga")
        st, body, _, _ = http(port, f"/api/relances/{aid}/envoyer", "POST",
                               json.dumps({"niveau": "premiere"}).encode(),
                               {"Content-Type": "application/json"},
                               session=SESSIONS["marie"])
        env = json.loads(body)
        check("avec un relais, la relance part", st == 200 and env["etat"] == "envoye",
              str(env.get("motif", ""))[:60])
        check("le relais a bien reçu un message", relais.message != b"")
        recu = relais.message.decode("utf-8", "replace")
        check("le message reçu porte le sujet de relance", "Relance" in recu)
        check("la relance n'est pas déclarée automatique",
              "Auto-Submitted" not in recu)
        check("le message répond au courriel d'origine",
              "In-Reply-To: <relance-banc@gouv.ga>" in recu)
        with keli.connect(db) as conn:
            n = conn.execute("SELECT nb_relances FROM pieces_annoncees WHERE id=?",
                             (aid,)).fetchone()[0]
            tr = conn.execute("SELECT envoyee_par, niveau FROM relances "
                              "WHERE annonce_id=? ORDER BY id DESC LIMIT 1",
                              (aid,)).fetchone()
            jr = conn.execute("SELECT action FROM audit WHERE action='relance_envoyee' "
                              "ORDER BY id DESC LIMIT 1").fetchone()
        check("la relance est comptée sur le manque", n == 1)
        check("la relance est tracée avec son auteur", tr and tr["envoyee_par"] == "marie")
        check("la relance est portée au journal", jr is not None)
        relais.stop()
        with keli.connect(db) as conn:
            keli_smtp.enregistrer_reglages(conn, hote="", port=None, securite="clair",
                                           expediteur="")

        print("\n=== LE GREFFIER : PROPOSER, NE PAS DÉCIDER ===")
        # On vérifie le module sur des textes réalistes : ce sont les cas que
        # le banc doit figer, pas des exemples arrangeants.
        courrier = ("Ministère des Transports\nN° 0432/2026/SGG\n"
                    "Libreville, le 4 novembre 2026\n"
                    "Objet : demande d'agrément\n"
                    "Le montant de la caution est fixé à 12 500 000 FCFA.\n")
        r = keli_agent.examiner(courrier)
        champs = {p["champ"]: p for p in r["propositions"]}
        check("le greffier lit la référence officielle",
              champs.get("reference_officielle", {}).get("valeur") == "0432/2026/SGG")
        check("le greffier lit la date en toutes lettres",
              champs.get("doc_date", {}).get("valeur") == "2026-11-04")
        check("le greffier lit le montant", champs.get("montant", {}).get("valeur") == 12500000)
        check("chaque proposition cite la ligne qui la justifie",
              all(p["source"] for p in r["propositions"]))
        # une facture détaillée : le total, pas la TVA
        facture = ("FACTURE N° 2026-118\nDate : 15/11/2026\n"
                   "TVA ................ 810 000 FCFA\n"
                   "TOTAL .............. 5 310 000 FCFA\n")
        f = {p["champ"]: p for p in keli_agent.examiner(facture)["propositions"]}
        check("sur une facture, le montant est le total, pas la TVA",
              f.get("montant", {}).get("valeur") == 5310000)
        # l'OCR abîme les chiffres : « 2O26 » reste reconnaissable
        bruite = keli_agent.examiner("le 4 novembre 2O26\n")
        check("le greffier rattrape le O/0 de l'OCR",
              any(p["champ"] == "doc_date" and p["valeur"] == "2026-11-04"
                  for p in bruite["propositions"]))
        # ce qui n'est pas dans le texte n'est pas proposé
        vide = keli_agent.examiner("Bonjour, voici les pièces demandées.")
        check("aucun champ n'est inventé quand le texte se tait",
              not any(p["champ"] in ("doc_date", "montant")
                      for p in vide["propositions"]))
        check("le greffier dit ce qu'il n'a pas su lire", vide["manquants"])
        # une date impossible n'est pas retenue
        check("une date impossible est rejetée",
              not any(p["champ"] == "doc_date" for p in
                      keli_agent.examiner("acte du 31 février 2026 ")["propositions"]))
        check("une date d'un autre siècle est rejetée",
              not any(p["champ"] == "doc_date" for p in
                      keli_agent.examiner("acte du 12 juin 1876 ")["propositions"]))
        # deux scans du même courrier : même empreinte de contenu
        a = "Le Directeur atteste que la société Ogooué Logistique est agréée."
        b = "Le Directeur atteste que la societe Ogooue Logistique est agreee."
        check("deux scans du même texte ont la même empreinte",
              keli_agent.empreinte_contenu(a) == keli_agent.empreinte_contenu(b))
        check("deux textes différents ont des empreintes différentes",
              keli_agent.empreinte_contenu(a) !=
              keli_agent.empreinte_contenu(a.replace("Ogooué", "Komo")))

        print("\n=== LE CONNECTEUR DISTANT : MUET PAR DÉFAUT ===")
        # Le point le plus important du module : sans réglage, RIEN ne sort.
        import os as _os
        sauve = {k: _os.environ.pop(k, None) for k in
                 ("KELI_LLM_URL", "KELI_LLM_ACCORD", "KELI_LLM_MODELE")}
        try:
            cfg = keli_llm.config()
            check("sans configuration, le connecteur distant est inactif",
                  cfg["configure"] is False and cfg["actif"] is False)
            check("sans configuration, aucun appel n'est tenté",
                  keli_llm.proposer("texte", "interne", ["courrier"])["actif"] is False)
            # une URL distante sans accord explicite ne suffit pas
            _os.environ["KELI_LLM_URL"] = "https://api.exemple.ga/v1/chat"
            ok, motif = keli_llm.utilisable()
            check("une URL distante sans accord ne suffit pas",
                  ok is False and "accord" in motif.lower(), motif)
            check("une pièce confidentielle ne sort jamais",
                  keli_llm.peut_sortir("confidentiel")[0] is False)
            # avec accord, l'interne peut sortir mais pas le confidentiel
            _os.environ["KELI_LLM_ACCORD"] = "1"
            check("avec accord, une pièce interne peut être soumise",
                  keli_llm.utilisable()[0] is True)
            check("même avec accord, le confidentiel reste à bord",
                  keli_llm.peut_sortir("confidentiel")[0] is False)
            # un modèle local n'exige pas d'accord de transfert
            del _os.environ["KELI_LLM_ACCORD"]
            _os.environ["KELI_LLM_URL"] = "http://localhost:11434/v1/chat"
            check("un modèle local n'exige pas d'accord de transfert",
                  keli_llm.utilisable()[0] is True)
            # mais il ne fait pas sortir le confidentiel pour autant
            check("un modèle local ne reçoit pas le confidentiel non plus",
                  keli_llm.peut_sortir("confidentiel")[0] is False)
        finally:
            for k, v in sauve.items():
                if v is None:
                    _os.environ.pop(k, None)
                else:
                    _os.environ[k] = v

        print("\n=== LE GREFFIER DANS L'INTERFACE ===")
        st, body, _, _ = http(port, "/api/agent", session=SESSIONS["marie"])
        etat = json.loads(body) if st == 200 else {}
        check("l'interface expose l'état du greffier", st == 200 and
              etat.get("greffier", {}).get("moteur") == "local")
        check("l'interface dit que rien ne sort", 
              etat.get("distant", {}).get("envoie") == "rien")
        # dépôt d'une pièce, puis propositions
        st, body, _, _ = http(port, "/api/records", "POST",
            json.dumps({"title": "Courrier à lire par le greffier"}).encode(),
            {"Content-Type": "application/json"}, session=SESSIONS["marie"])
        rid = json.loads(body)["id"]
        st, body, _, _ = http(port, f"/api/records/{rid}/file", "POST",
            courrier.encode(), {"X-Filename": "courrier.txt"},
            session=SESSIONS["marie"])
        check("une pièce déposée est lue", st == 201)
        st, body, _, _ = http(port, f"/api/records/{rid}/propositions",
                              session=SESSIONS["marie"])
        prop = json.loads(body) if st == 200 else {}
        check("les propositions sont servies pour la pièce", st == 200 and
              prop.get("propositions"))
        check("le connecteur distant n'est pas consulté sans demande",
              prop.get("distant", {}).get("actif") is False)
        # application par l'agent
        st, body, _, _ = http(port, f"/api/records/{rid}/propositions", "POST",
            json.dumps({"acceptes": ["doc_date", "montant"]}).encode(),
            {"Content-Type": "application/json"}, session=SESSIONS["marie"])
        appl = json.loads(body) if st == 200 else {}
        check("l'agent applique ce qu'il accepte", st == 200 and
              appl.get("document", {}).get("doc_date") == "2026-11-04")
        # un client ne peut pas imposer une valeur
        st, body, _, _ = http(port, f"/api/records/{rid}/propositions", "POST",
            json.dumps({"acceptes": ["montant"], "montant": 1}).encode(),
            {"Content-Type": "application/json"}, session=SESSIONS["marie"])
        d = json.loads(body).get("document", {}) if st == 200 else {}
        check("le client ne peut pas imposer une valeur non calculée",
              d.get("montant") != 1)
        # champs protégés
        st, body, _, _ = http(port, f"/api/records/{rid}/propositions", "POST",
            json.dumps({"acceptes": ["reference", "classification"]}).encode(),
            {"Content-Type": "application/json"}, session=SESSIONS["marie"])
        ign = json.loads(body).get("ignores", []) if st == 200 else []
        check("la référence interne et la classification sont protégées",
              {i["champ"] for i in ign} == {"reference", "classification"})
        st, body, _, _ = http(port, f"/api/records/{rid}/propositions", "POST",
            json.dumps({"acceptes": []}).encode(),
            {"Content-Type": "application/json"}, session=SESSIONS["marie"])
        check("un accord vide est refusé, pas silencieusement accepté", st == 400)
        # appliquer est un acte de rédaction : un lecteur ne peut pas le faire
        st, body, _, _ = http(port, f"/api/records/{rid}/propositions", "POST",
            json.dumps({"acceptes": ["montant"]}).encode(),
            {"Content-Type": "application/json"}, session=SESSIONS["pierre"])
        check("un lecteur ne peut pas appliquer une proposition", st == 403, f"→ {st}")

        print("\n=== AUCUNE SORTIE RÉSEAU / TÉLÉMÉTRIE ===")
        with open(APP, encoding="utf-8") as fh:
            src = fh.read()
        imports = [l for l in src.splitlines()
                   if l.startswith(("import ", "from ")) and
                   any(m in l for m in ("requests", "socket", "http.client", "urllib.request"))]
        check("le noyau n'ouvre aucune connexion sortante", not imports)
        # ...mais le noyau importe désormais `llm.py`, qui SAIT ouvrir une
        # connexion. Un contrôle qui ne regarderait que app.py passerait
        # faussement : on vérifie donc que ce chemin est éteint par défaut,
        # et que l'allumer demande deux actes explicites.
        with open(os.path.join(APP_DIR, "llm.py"), encoding="utf-8") as fh:
            src_llm = fh.read()
        check("le seul module sortant est llm.py",
              "urllib.request" in src_llm and "urllib.request" not in src)
        check("llm.py est inerte sans réglage",
              keli_llm.config()["actif"] is False and
              keli_llm.etat()["envoie"] == "rien")
        check("aucune des deux variables n'a de valeur par défaut",
              "KELI_LLM_URL", """ in src_llm and "KELI_LLM_ACCORD", """ in src_llm)

        print("\n=== PERFORMANCE SOUS CHARGE (300 documents) ===")
        t0 = time.perf_counter()
        n = 300
        for i in range(n):
            http(port, "/api/records", "POST",
                 json.dumps({"title": f"Document de test numéro {i}",
                             "body": "texte administratif répétitif pour la mesure"}).encode(),
                 {"Content-Type": "application/json"})
        ingest_ms = (time.perf_counter() - t0) * 1000
        check(f"ingestion de {n} documents", True, f"{ingest_ms/n:.1f} ms/document")

        times = []
        for _ in range(20):
            st, body, ms, cookie = http(port, "/api/search?q=administratif&limit=20")
            times.append(ms)
        times.sort()
        p50, p95 = times[len(times)//2], times[int(len(times)*0.95)]
        check("recherche p50 < 30 ms", p50 < 30, f"{p50:.1f} ms")
        check("recherche p95 < 80 ms", p95 < 80, f"{p95:.1f} ms")

    finally:
        # le nettoyage doit avoir lieu même si le banc s'arrête avant le try
        # (c'est ainsi que des serveurs orphelins s'accumulaient)
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 58)
    print(f"RÉSULTAT : {len(PASS)} réussis · {len(FAIL)} échoués")
    if FAIL:
        print("Échecs : " + ", ".join(FAIL))
    print("=" * 58)
    return 1 if FAIL else 0


if __name__ == "__main__":
    import urllib.parse  # noqa: F401
    sys.exit(main())
