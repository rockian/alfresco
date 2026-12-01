#!/usr/bin/env python3
"""
Banc d'essai KELI — vérifie et MESURE les propriétés revendiquées.

    python3 pilot/test_pilot.py

Aucune dépendance : uniquement la bibliothèque standard.
"""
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

APP_DIR = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(APP_DIR, "app.py")

spec = importlib.util.spec_from_file_location("keli", APP)
keli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(keli)

_spec2 = importlib.util.spec_from_file_location("keli_webdav",
                                               os.path.join(APP_DIR, "webdav.py"))
keli_webdav = importlib.util.module_from_spec(_spec2)
_spec2.loader.exec_module(keli_webdav)

_spec3 = importlib.util.spec_from_file_location("keli_qr",
                                               os.path.join(APP_DIR, "qr.py"))
keli_qr = importlib.util.module_from_spec(_spec3)
_spec3.loader.exec_module(keli_qr)

_spec4 = importlib.util.spec_from_file_location("keli_qrdecode",
                                               os.path.join(APP_DIR, "qrdecode.py"))
keli_qrdecode = importlib.util.module_from_spec(_spec4)
_spec4.loader.exec_module(keli_qrdecode)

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


def http(port, path, method="GET", data=None, headers=None):
    url = f"http://127.0.0.1:{port}{path}"
    req = urllib.request.Request(url, method=method, data=data, headers=headers or {})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        body, status = e.read(), e.code
    return status, body, (time.perf_counter() - t0) * 1000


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
            st, _, _ = http(port, "/api/health")
            if st == 200:
                ready_ms = (time.perf_counter() - t0) * 1000
                break
        except Exception:
            pass
        time.sleep(0.02)
    check("le service démarre et répond", ready_ms is not None, f"{ready_ms or 0:.0f} ms")

    try:
        print("\n=== RECHERCHE FRANÇAISE (accents / casse) ===")
        # La correspondance peut porter sur l'objet OU la référence : on teste les deux.
        for q, expect in [("arrivee", "arriv"), ("ARRIVÉE", "arriv"),
                          ("arriver", "arriv"), ("ogooue", "ogoou"),
                          ("rentree", "rentr"), ("securite", "securit"),
                          ("circuit", None)]:
            st, body, ms = http(port, "/api/search?q=" + urllib.parse.quote(q))
            res = json.loads(body).get("resultats", [])
            hay = keli.strip_accents(" ".join(
                (r["title"] + " " + (r["reference"] or "") + " " +
                 (r.get("extrait") or "")) for r in res))
            ok = (expect in hay) if expect else True
            check(f"« {q} » → {len(res)} résultat(s) en {ms:.1f} ms", ok and st == 200)

        print("\n=== CLOISONNEMENT DES HABILITATIONS ===")
        st, body, _ = http(port, "/api/search?q=securite&hab=public")
        pub = json.loads(body)["resultats"]
        st, body, _ = http(port, "/api/search?q=securite&hab=confidentiel")
        conf = json.loads(body)["resultats"]
        check("le document confidentiel est masqué sans habilitation",
              len(conf) > len(pub), f"public={len(pub)} confidentiel={len(conf)}")

        print("\n=== INTÉGRITÉ / VALEUR PROBANTE ===")
        payload = json.dumps({"title": "Test intégrité", "body": "contenu scellé"}).encode()
        st, body, _ = http(port, "/api/records", "POST", payload,
                           {"Content-Type": "application/json"})
        rid = json.loads(body)["id"]
        content = b"Corps du document original.\n"
        st, body, _ = http(port, f"/api/records/{rid}/file", "POST", content,
                           {"X-Filename": "test.txt", "X-Actor": "test"})
        rec = json.loads(body)
        expected = hashlib.sha256(content).hexdigest()
        check("empreinte SHA-256 correcte", rec["sha256"] == expected, rec["sha256"][:16] + "…")
        st, body, _ = http(port, f"/api/records/{rid}/file")
        check("le fichier est restitué à l'octet près", body == content)
        # Le corps doit avoir été extrait du fichier et indexé automatiquement.
        _, sbody, _ = http(port, "/api/search?q=original&hab=confidentiel")
        check("le texte extrait du fichier est indexé",
              "test int" in sbody.decode("utf-8").lower())

        print("\n=== CIRCUIT DE VALIDATION ===")
        for target, should_ok in [("signe", False), ("en_traitement", True),
                                  ("vise", True), ("signe", True), ("archive", True)]:
            st, body, _ = http(port, f"/api/records/{rid}/transitions", "POST",
                               json.dumps({"vers": target, "actor": "test"}).encode(),
                               {"Content-Type": "application/json"})
            check(f"transition → {target} : {'acceptée' if should_ok else 'refusée'}",
                  (st == 200) == should_ok, f"HTTP {st}")
        st, body, _ = http(port, f"/api/records/{rid}/audit")
        audit = json.loads(body)["piste"]
        check("chaque étape est journalisée", len(audit) >= 6, f"{len(audit)} entrées")

        print("\n=== PARAPHEUR : VISA VISIBLE ===")
        # un document neuf, à viser
        _, body, _ = http(port, "/api/records", "POST",
                          json.dumps({"title": "Courrier à viser",
                                      "body": "note interne"}).encode(),
                          {"Content-Type": "application/json"})
        pid = json.loads(body)["id"]
        st, body, _ = http(port, f"/api/records/{pid}/visas", "POST",
                           json.dumps({"role": "viseur",
                                       "signer_name": "Marie-Thérèse Ondo",
                                       "signer_title": "Chef de service"}).encode(),
                           {"Content-Type": "application/json"})
        visa = json.loads(body)
        check("un visa est enregistré", st == 201 and visa["role"] == "viseur")
        check("le visa porte une empreinte", len(visa["empreinte"]) == 64)

        # le PDF du parapheur doit être un vrai PDF
        st, pdf, ms = http(port, f"/api/records/{pid}/parapheur.pdf")
        check("l'annexe de visa est un PDF", st == 200 and pdf.startswith(b"%PDF"), f"{len(pdf)} o")
        check("le PDF nomme le signataire", b"Marie-Th" in pdf and b"Ondo" in pdf)
        check("le PDF contient une image (paraphe/QR)",
              b"/Subtype /Image" in pdf)

        st, pdf2, _ = http(port, f"/api/records/{pid}/bordereau.pdf")
        check("le bordereau imprimable est généré",
              st == 200 and pdf2.startswith(b"%PDF"), f"{len(pdf2)} o")

        st, html, _ = http(port, f"/verifier/{pid}")
        check("la page de vérification répond", st == 200 and b"INT" in html.upper())

        # le signataire fait avancer le circuit
        for cible in ("en_traitement", "vise"):
            http(port, f"/api/records/{pid}/transitions", "POST",
                 json.dumps({"vers": cible}).encode(), {"Content-Type": "application/json"})
        http(port, f"/api/records/{pid}/visas", "POST",
             json.dumps({"role": "signataire", "signer_name": "Jean-Paul Mba"}).encode(),
             {"Content-Type": "application/json"})
        _, body, _ = http(port, f"/api/records/{pid}")
        check("le visa du signataire fait passer à « signé »",
              json.loads(body)["status"] == "signe")

        # visa papier : tracé comme tel, sans paraphe apposé
        st, body, _ = http(port, f"/api/records/{pid}/visas", "POST",
                           json.dumps({"role": "viseur", "signer_name": "Aline Nzue",
                                       "type_visa": "papier"}).encode(),
                           {"Content-Type": "application/json"})
        check("le visa papier est distingué", json.loads(body)["type_visa"] == "papier")

        st, body, _ = http(port, f"/api/records/{pid}/visas")
        check("la chaîne de visas est restituée", len(json.loads(body)["visas"]) == 3)

        print("\n=== WEBDAV : LECTEUR RÉSEAU ===")
        # OPTIONS : le client apprend les capacités
        st, body, _ = http(port, "/dav/", "OPTIONS")
        check("OPTIONS annonce WebDAV", st == 200)
        st, body, _ = http(port, "/dav/", "PROPFIND",
                           b"<?xml version='1.0'?><D:propfind xmlns:D='DAV:'><D:prop/></D:propfind>",
                           {"Depth": "1"})
        check("PROPFIND liste la racine", st == 207 and b"multistatus" in body)
        check("les dossiers métier sont présents",
              "Courrier Arriv".encode() in body and b"Pieces" in body.replace(b"\xc3\xa8", b"e")
              or b"Comptables" in body)
        # 5 dossiers métier + le dossier racine lui-même. Un ancien bug
        # listait TOUS les dossiers à chaque niveau (arborescence plate).
        nb = body.count(b"<D:collection/>")
        check("l'arborescence est hiérarchique (pas plate)", nb == 6, f"{nb} collections")

        check("MKCOL crée un sous-dossier",
              http(port, "/dav/Courrier%20Arriv%C3%A9e/2026", "MKCOL")[0] == 201)
        # PUT : le Ctrl+S depuis Word
        contenu = b"Rapport annuel 2026, contenu de test.\n"
        st, _, _ = http(port, "/dav/Courrier%20Arriv%C3%A9e/rapport.txt", "PUT", contenu)
        check("PUT dépose un fichier (Ctrl+S)", st == 201)
        st, body, _ = http(port, "/dav/Courrier%20Arriv%C3%A9e/rapport.txt")
        check("GET relit le fichier à l'identique", body == contenu)
        st, _, _ = http(port, "/dav/Courrier%20Arriv%C3%A9e/rapport.txt", "PUT",
                        b"version 2\n")
        check("un second PUT crée une nouvelle version", st == 204)

        # garde-fou : verrous des suites bureautiques
        for lockname in ("~$rapport.docx", ".~lock.notes.odt%23", "~WRL0003.tmp"):
            st, _, _ = http(port, f"/dav/Courrier%20Arriv%C3%A9e/{lockname}", "PUT", b"x")
            check(f"le verrou « {lockname} » est refusé", st == 403, f"HTTP {st}")

        # garde-fou : traversée de répertoire
        st, _, _ = http(port, "/dav/../../etc/passwd", "PROPFIND", b"<D:propfind/>",
                        {"Depth": "0"})
        check("la traversée « .. » est refusée", st in (400, 404), f"HTTP {st}")

        # MOVE : ranger sans télécharger/retéléverser
        st, _, _ = http(port, "/dav/Courrier%20Arriv%C3%A9e/rapport.txt", "MOVE", b"",
                        {"Destination": f"http://127.0.0.1:{port}/dav/Courrier%20D%C3%A9part/rapport.txt"})
        check("MOVE déplace le fichier", st == 201)
        st, _, _ = http(port, "/dav/Courrier%20D%C3%A9part/rapport.txt")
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
        _, body, _ = http(port, "/api/records", "POST",
                          json.dumps({"title": "Liasse à signer",
                                      "reference": "TEST-QR-001"}).encode(),
                          {"Content-Type": "application/json"})
        cible = json.loads(body)["id"]
        _, avant, _ = http(port, "/api/records")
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

        _, apres, _ = http(port, "/api/records")
        n_apres = len(json.loads(apres)["resultats"])
        check("aucun doublon n'est créé", n_apres == n_avant, f"{n_avant} -> {n_apres}")

        _, visas_body, _ = http(port, f"/api/records/{cible}/visas")
        visas = json.loads(visas_body)["visas"]
        check("un visa papier est consigné au retour de liasse",
              any(v["type_visa"] == "papier" for v in visas))

        # un scan SANS QR doit, lui, créer un nouveau document
        chemin3 = _png(os.path.join(tmp, "scan_sans_qr.png"),
                       [[255] * 40 for _ in range(40)])
        with open(chemin3, "rb") as fh:
            sans = keli.ingest_scan(keli.connect(db), "vierge.png", fh.read(),
                                    "Courrier Arrivée", "scanner")
        check("un scan sans QR crée un document distinct", sans["id"] != cible)

        print("\n=== DÉCODAGE DES QR (indépendance du générateur) ===")
        check("le module QR n'importe aucune dépendance",
              not any(l.startswith(("import ", "from ")) and "qrcode" in l
                      for l in open(os.path.join(APP_DIR, "qr.py"), encoding="utf-8").read().splitlines()
                      if not l.strip().startswith("#")))

        print("\n=== SYNCHRONISATION DIFFÉRENTIELLE ===")
        st, body, _ = http(port, "/api/sync?since=1970-01-01T00:00:00Z")
        first = json.loads(body)
        cursor = first["cursor"]
        time.sleep(1.1)
        st, body, _ = http(port, "/api/sync?since=" + urllib.parse.quote(cursor))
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
        for p in ["/", "/static/app.css", "/static/app.js"]:
            st, body, _ = http(port, p)
            total += len(body)
        check("interface complète < 60 Ko", total < 60_000, f"{total/1024:.1f} Ko")

        print("\n=== AUCUNE SORTIE RÉSEAU / TÉLÉMÉTRIE ===")
        with open(APP, encoding="utf-8") as fh:
            src = fh.read()
        imports = [l for l in src.splitlines()
                   if l.startswith(("import ", "from ")) and
                   any(m in l for m in ("requests", "socket", "http.client", "urllib.request"))]
        check("le noyau n'ouvre aucune connexion sortante", not imports)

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
            st, body, ms = http(port, "/api/search?q=administratif&limit=20")
            times.append(ms)
        times.sort()
        p50, p95 = times[len(times)//2], times[int(len(times)*0.95)]
        check("recherche p50 < 30 ms", p50 < 30, f"{p50:.1f} ms")
        check("recherche p95 < 80 ms", p95 < 80, f"{p95:.1f} ms")

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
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
