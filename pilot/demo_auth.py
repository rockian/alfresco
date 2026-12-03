#!/usr/bin/env python3
"""Scénario complet, avec authentification, sur la base de démonstration."""
import json
import os
import sys
import time
import urllib.error
import urllib.request

B = "http://127.0.0.1:8080"
HOT = "/home/user/alfresco/pilot/hotfolder"


def req(path, method="GET", data=None, headers=None, cookie=None):
    h = dict(headers or {})
    if cookie:
        h["Cookie"] = cookie
    r = urllib.request.Request(B + path, method=method, data=data, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, resp.read(), resp.headers.get("Set-Cookie") or ""
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers.get("Set-Cookie") or ""


def connecter(u, m):
    st, body, cookie = req("/api/auth/login", "POST",
                           json.dumps({"username": u, "password": m}).encode(),
                           {"Content-Type": "application/json"})
    assert st == 200, f"{u} : {st} {body[:120]}"
    return cookie.split("keli_session=")[1].split(";")[0]


print("1. Connexion de Marie-Thérèse (viseur, confidentiel)")
marie = connecter("marie", "Keli2026!")
st, body, _ = req("/api/auth/moi", cookie=f"keli_session={marie}")
moi = json.loads(body)["utilisateur"]
print(f"   {moi['full_name']} · {moi['role']} · {moi['classification']}")

print("\n2. Elle vise le document 2 (Note de service n° 118/MENI)")
st, body, _ = req("/api/records/2/visas", "POST",
                  json.dumps({"role": "viseur"}).encode(),
                  {"Content-Type": "application/json"}, f"keli_session={marie}")
print(f"   HTTP {st} — signataire consigné : {json.loads(body)['signer_name']}")

print("\n3. Le bordereau porte un QR ; on simule le retour de la liasse signée")
st, pdf, _ = req("/api/records/2/bordereau.pdf", cookie=f"keli_session={marie}")
print(f"   bordereau : {len(pdf)} octets, QR présent : {b'/Subtype /Image' in pdf}")
# le scan de démonstration porte la référence du document 2
sys.path.insert(0, "/home/user/alfresco/pilot")
import qr as keli_qr
import struct
import zlib

code = keli_qr.QRCode.encode("KELI|Note de service n° 118/MENI|demo")
matrice = code.place_on_canvas(6, quiet=4)
luminance = [[0 if p else 255 for p in ligne] for ligne in matrice]
h, w = len(luminance), len(luminance[0])
brut = b"".join(b"\x00" + bytes(ligne) for ligne in luminance)


def _bloc(t, d):
    c = t + d
    return struct.pack(">I", len(d)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)


png = (b"\x89PNG\r\n\x1a\n"
       + _bloc(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
       + _bloc(b"IDAT", zlib.compress(brut, 9)) + _bloc(b"IEND", b""))
chemin = os.path.join(HOT, "LIASSE_SIGNEE_118.png")
with open(chemin, "wb") as fh:
    fh.write(png)
print(f"   scan déposé : {os.path.basename(chemin)} ({len(png)} octets)")

print("\n4. Le dossier surveillé l'ingère (attente de 12 s au plus)")
avant = json.loads(req("/api/records", cookie=f"keli_session={marie}")[1])["resultats"]
for _ in range(24):
    time.sleep(0.5)
    if not os.path.exists(chemin):
        break
apres = json.loads(req("/api/records", cookie=f"keli_session={marie}")[1])["resultats"]
print(f"   documents avant : {len(avant)} · après : {len(apres)} "
      f"({'aucun doublon' if len(avant) == len(apres) else 'DOUBLON !'})")

print("\n5. Visas du document 2")
st, body, _ = req("/api/records/2/visas", cookie=f"keli_session={marie}")
for v in json.loads(body)["visas"]:
    print(f"   {v['role']:11} {v['signer_name'][:34]:36} {v['type_visa']}")

print("\n6. Journal du document 2")
st, body, _ = req("/api/records/2/audit", cookie=f"keli_session={marie}")
for a in json.loads(body)["piste"]:
    print(f"   {a['action']:22} {a['actor']:10} {(a['detail'] or '')[:40]}")

print("\n7. L'administrateur vérifie la chaîne")
adm = connecter("admin", "ChangezMoi2026!")
st, body, _ = req("/api/audit/verifier", cookie=f"keli_session={adm}")
etat = json.loads(body)
print(f"   valide={etat['valide']} · {etat['entrees']} entrées · tête {etat['tete'][:16]}…")
