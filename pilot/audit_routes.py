#!/usr/bin/env python3
"""Contrôle exhaustif : aucune route de données ne doit répondre à un anonyme.

    python3 pilot/audit_routes.py
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py")
s = socket.socket(); s.bind(("127.0.0.1", 0)); PORT = s.getsockname()[1]; s.close()
TMP = tempfile.mkdtemp(prefix="keli-audit-")
DB = os.path.join(TMP, "k.db")

PUBLIQUES = {"/api/health", "/api/auth/login", "/api/auth/logout", "/api/auth/moi",
             "/", "/static/app.js"}

ROUTES = [
    ("GET", "/api/records"), ("GET", "/api/records/1"), ("GET", "/api/records/1/file"),
    ("GET", "/api/records/1/audit"), ("GET", "/api/records/1/visas"),
    ("GET", "/api/records/1/parapheur.pdf"), ("GET", "/api/records/1/bordereau.pdf"),
    ("GET", "/api/records/1/garde.pdf"), ("GET", "/api/search?q=test"),
    ("GET", "/api/arborescence"), ("GET", "/api/parapheur/a-traiter"),
    ("GET", "/api/stats"), ("GET", "/api/sync?since=1970-01-01T00:00:00Z"),
    ("GET", "/api/users"), ("GET", "/api/sessions"), ("GET", "/api/audit/verifier"),
    ("GET", "/api/courriels"), ("GET", "/api/types"),
    ("GET", "/api/records/1/liens"), ("POST", "/api/records/1/liens"),
    ("POST", "/api/liens/1/revoquer"),
    ("POST", "/api/records"), ("POST", "/api/records/1/file"),
    ("POST", "/api/records/1/visas"), ("POST", "/api/records/1/transitions"),
    ("POST", "/api/users"), ("POST", "/api/courriels"),
    ("POST", "/api/types"), ("POST", "/api/types/courrier"),
    # OCR (travailleur) et accusés (relais, interrupteur) : réglages
    # d'exploitation, réservés à l'administration
    ("GET", "/api/ocr"), ("POST", "/api/ocr/passer"),
    ("GET", "/api/accuses"), ("POST", "/api/accuses/reglage"),
    ("POST", "/api/accuses/relais"),
    # le greffier : lire une pièce et appliquer une proposition sont deux
    # actes distincts, et tous deux doivent exiger une identité
    ("GET", "/api/agent"), ("GET", "/api/records/1/propositions"),
    ("POST", "/api/records/1/propositions"),
    # les échéances : lire le contrôle, et régler les délais (admin seul)
    ("GET", "/api/echeances"), ("GET", "/api/a-traiter"),
    ("GET", "/api/annonces"), ("POST", "/api/annonces/1/trancher"),
    ("GET", "/api/relances"), ("GET", "/api/relances/apercu"),
    ("POST", "/api/relances/1/envoyer"),
    ("POST", "/api/echeances/delais"),
    ("DELETE", "/api/records/1"),
    ("PROPFIND", "/dav/"), ("PUT", "/dav/Courrier%20Arriv%C3%A9e/x.txt"),
    ("MKCOL", "/dav/Courrier%20Arriv%C3%A9e/nouveau"),
    ("DELETE", "/dav/Courrier%20Arriv%C3%A9e/x.txt"),
    ("MOVE", "/dav/Courrier%20Arriv%C3%A9e/x.txt"),
]


def appel(methode, chemin, jeton=None):
    entetes = {}
    if jeton:
        entetes["Authorization"] = "Bearer " + jeton
    if methode == "PROPFIND":
        entetes["Depth"] = "0"
    corps = None
    if methode in ("POST", "PUT"):
        corps = b"{}"
        entetes["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{chemin}",
                                 method=methode, data=corps, headers=entetes)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.headers.get("Set-Cookie") or ""
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Set-Cookie") or ""


proc = subprocess.Popen([sys.executable, APP, "--port", str(PORT), "--db", DB, "--quiet"],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
for _ in range(200):
    try:
        if appel("GET", "/api/health")[0] == 200:
            break
    except Exception:
        pass
    time.sleep(0.03)

echecs = 0
print("\n=== ROUTES REFUSÉES À UN ANONYME ===")
for methode, chemin in ROUTES:
    st, _ = appel(methode, chemin)
    ok = st == 401
    echecs += 0 if ok else 1
    print(f"  {'✓' if ok else '✗'} {methode:8} {chemin:42} → {st}")

print("\n=== ROUTES PUBLIQUES (par nécessité) ===")
# Pages publiques par conception. /document/{id} n'en fait pas partie : il
# exige une session (401), ce qui est le comportement voulu.
for chemin, attendus in [("/lien/AAAAAAAAAAAAAAAAAAAAAAAA", (404,)),
                         ("/document/1", (401, 403))]:
    st, _ = appel("GET", chemin)
    print(f"  {'✓' if st in attendus else '✗'} GET      {chemin:46} → {st}")
for chemin in sorted(PUBLIQUES):
    methode = "POST" if chemin.endswith(("login", "logout")) else "GET"
    st, _ = appel(methode, chemin)
    ok = st != 401 or chemin.endswith("moi")  # moi renvoie 401 : c'est le signal d'affichage
    print(f"  {'✓' if ok else '✗'} {methode:8} {chemin:42} → {st}")

print("\n=== L'ADMINISTRATEUR ACCÈDE À TOUT ===")
req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/auth/login",
                             data=json.dumps({"username": "admin",
                                              "password": "ChangezMoi2026!"}).encode(),
                             headers={"Content-Type": "application/json"}, method="POST")
cookie = urllib.request.urlopen(req, timeout=5).headers.get("Set-Cookie", "")
jeton = cookie.split("keli_session=")[1].split(";")[0]
for chemin in ["/api/records", "/api/stats", "/api/users", "/api/audit/verifier",
               "/api/arborescence", "/api/sessions"]:
    st, _ = appel("GET", chemin, jeton)
    ok = st == 200
    echecs += 0 if ok else 1
    print(f"  {'✓' if ok else '✗'} GET      {chemin:42} → {st}")

proc.terminate()
print(f"\n{'ÉCHEC' if echecs else 'TOUTES LES ROUTES SONT GARDÉES'} ({echecs} problème(s))")
sys.exit(1 if echecs else 0)
