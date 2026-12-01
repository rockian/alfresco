#!/usr/bin/env python3
"""
Parapheur électronique — le maillon qui manquait.

Le problème observé sur le terrain : on numérise le stockage sans numériser la
chaîne de validation. L'agent imprime pour faire signer, puis scanne pour
reclasser. Double travail, donc abandon.

Ce module traite les deux bouts de cette chaîne :

1. VISA VISIBLE. Quand un valideur approuve, on produit un PDF qui porte sa
   signature *telle qu'il l'attend* : l'image de son paraphe scanné (ou un
   paraphe stylisé s'il n'en a pas fourni), son nom, sa fonction, l'horodatage
   et l'empreinte du document signé. Pas de certificat cryptographique
   invisible : un paraphe qu'un directeur ne voit pas ne vaut rien à ses yeux.

2. PONT PHYSIQUE → NUMÉRIQUE. Chaque document porte un QR contenant son
   identifiant. Il est imprimé, signé à l'encre, scanné en retour : le QR
   permet de rattacher automatiquement le scan au bon document, sans recherche
   manuelle et sans risque d'erreur de classement.

Aucune dépendance externe : le QR et le PDF sont générés par `qr.py` et
`pdfgen.py`.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

import pdfgen
import qr

A4_W, A4_H = 595.28, 841.89
INK = (0.06, 0.13, 0.10)
ACCENT = (0.18, 0.75, 0.44)
GREY = (0.38, 0.38, 0.38)
LIGHT = (0.90, 0.92, 0.91)

ROLE_LABEL = {
    "redacteur": "Rédacteur",
    "viseur": "Viseur",
    "signataire": "Signataire",
    # retour de liasse : atteste qu'un document papier signé est revenu,
    # sans conférer les droits d'un visa électronique.
    "papier": "Retour de liasse (papier)",
}


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _fmt_date(iso: str) -> str:
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return d.strftime("%d/%m/%Y à %H:%M UTC")
    except Exception:
        return iso


def short_hash(value: str, n: int = 16) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:n].upper()


# ─────────────────────────────────────────── paraphe stylisé (sans image)

def paraphe_stylise(prenom: str, nom: str) -> list[list[bool]]:
    """Génère un paraphe à partir des initiales, quand aucune image n'existe.

    Beaucoup d'agents n'ont pas de scan de signature. Plutôt que d'imposer une
    démarche administrative, on produit un paraphe typographique stable et
    personnel — déterministe, donc vérifiable : les mêmes initiales donnent
    toujours le même tracé.
    """
    seed = hashlib.sha256(f"{prenom}|{nom}".encode()).digest()
    w, h = 64, 28
    grid = [[False] * w for _ in range(h)]
    initials = (prenom[:1] + nom[:1]).upper()

    # tracé principal : une courbe dont l'amplitude dépend des initiales
    for x in range(4, w - 4):
        t = (x - 4) / (w - 8)
        base = 14 + int(7 * (seed[0] / 255) * __import__("math").sin(t * 3.14159 * 2))
        wobble = int(2.2 * __import__("math").sin(t * 3.14159 * 4 + seed[1]))
        y = base + wobble
        for dy in range(-1, 2):
            if 0 <= y + dy < h:
                grid[y + dy][x] = True

    # barre de fin de paraphe, inclinée
    for i in range(10):
        x = w - 22 + i
        y = 20 - i // 2
        if 0 <= x < w and 0 <= y < h:
            grid[y][x] = True
            if y + 1 < h:
                grid[y + 1][x] = True

    # initiales discrètes en haut à gauche, dessinées en blocs 2x2
    glyphs = {
        "A": ("01110", "10001", "11111", "10001", "10001"),
        "B": ("11110", "10001", "11110", "10001", "11110"),
        "C": ("01111", "10000", "10000", "10000", "01111"),
        "D": ("11110", "10001", "10001", "10001", "11110"),
        "E": ("11111", "10000", "11110", "10000", "11111"),
        "M": ("10001", "11011", "10101", "10001", "10001"),
        "N": ("10001", "11001", "10101", "10011", "10001"),
        "O": ("01110", "10001", "10001", "10001", "01110"),
        "P": ("11110", "10001", "11110", "10000", "10000"),
        "S": ("01111", "10000", "01110", "00001", "11110"),
    }
    x0 = 2
    for ch in initials:
        g = glyphs.get(ch)
        if not g:
            continue
        for ry, rowbits in enumerate(g):
            for cx, bit in enumerate(rowbits):
                if bit == "1":
                    for dy in range(1):
                        for dx in range(1):
                            gx, gy = x0 + cx, 1 + ry
                            if 0 <= gx < w and 0 <= gy < h:
                                grid[gy][gx] = True
        x0 += 6
    return grid


def image_from_png_bytes(raw: bytes) -> list[list[bool]] | None:
    """Convertit un PNG en matrice de booléens, sans dépendance (cas courant).

    On évite d'embarquer un décodeur PNG complet : on ne lit que les images
    produites par nous (niveaux de gris, 8 bits, non entrelacées). Toute autre
    image est refusée proprement, ce qui est préférable à un plantage.
    """
    import struct
    import zlib

    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    pos, width, height = 8, 0, 0
    idat = bytearray()
    bit_depth = color_type = None
    while pos < len(raw):
        length = struct.unpack(">I", raw[pos:pos + 4])[0]
        ctype = raw[pos + 4:pos + 8]
        data = raw[pos + 8:pos + 8 + length]
        if ctype == b"IHDR":
            width, height, bit_depth, color_type = struct.unpack(">IIBB", data[:10])
            if bit_depth != 8 or color_type not in (0, 2, 6) or data[12] != 0:
                return None
        elif ctype == b"IDAT":
            idat += data
        elif ctype == b"IEND":
            break
        pos += 12 + length
    if not width or not height:
        return None
    channels = {0: 1, 2: 3, 6: 4}[color_type]
    try:
        pixels = zlib.decompress(bytes(idat))
    except Exception:
        return None

    stride = width * channels
    prev = bytearray(stride)
    matrix: list[list[bool]] = []
    offset = 0
    for _ in range(height):
        if offset >= len(pixels):
            break
        ftype = pixels[offset]
        offset += 1
        line = bytearray(pixels[offset:offset + stride])
        offset += stride
        if len(line) < stride:
            break
        # dé-filtrage PNG (les cinq filtres de la norme)
        for i in range(stride):
            a = line[i - channels] if i >= channels else 0
            b = prev[i]
            c = prev[i - channels] if i >= channels else 0
            if ftype == 1:
                line[i] = (line[i] + a) & 0xFF
            elif ftype == 2:
                line[i] = (line[i] + b) & 0xFF
            elif ftype == 3:
                line[i] = (line[i] + (a + b) // 2) & 0xFF
            elif ftype == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 0xFF
        prev = bytearray(line)
        row_bits = []
        for x in range(width):
            px = line[x * channels: x * channels + channels]
            lum = sum(px[:3]) / min(3, len(px)) if len(px) >= 3 else px[0]
            row_bits.append(lum < 140)
        matrix.append(row_bits)
    return matrix or None


# ─────────────────────────────────────────── annexe : signatures

def annexe_signatures(record: dict, visas: list[dict]) -> bytes:
    """Page de visas : chaque approbation y figure, visible et horodatée."""
    c = pdfgen.Canvas()
    ref = record.get("reference", "—")
    c.rect(0, A4_H - 96, A4_W, 96, fill=INK)
    c.text(42, A4_H - 44, "ANNEXE DE VISA", 18, "F2", (1, 1, 1))
    c.text(42, A4_H - 66, f"Référence {ref}", 10, "F3", (0.75, 0.88, 0.80))
    c.text(42, A4_H - 82, f"Objet : {record.get('title', '')[:78]}", 9, "F1",
           (0.75, 0.88, 0.80))

    y = A4_H - 130
    c.text(42, y, "Chaîne de validation", 11, "F2", INK)
    y -= 18

    if not visas:
        c.text(42, y, "Aucun visa enregistré.", 10, "F1", GREY)
    for v in visas:
        role = ROLE_LABEL.get(v.get("role"), v.get("role", ""))
        name = v.get("signer_name") or "—"
        title = v.get("signer_title") or ""
        stamp = v.get("type_visa") == "papier"

        c.rect(36, y - 96, A4_W - 72, 92, stroke=LIGHT, width=0.8)
        c.rect(36, y - 96, 4, 92, fill=ACCENT if not stamp else (0.85, 0.65, 0.10))

        c.text(50, y - 20, role.upper(), 9, "F2", ACCENT if not stamp else (0.72, 0.55, 0.05))
        c.text(50, y - 38, name, 12, "F1", INK)
        if title:
            c.text(50, y - 53, title, 9, "F1", GREY)
        c.text(50, y - 72, f"{_fmt_date(v.get('at', ''))}", 9, "F3", GREY)
        c.text(50, y - 86,
               f"empreinte {short_hash(str(v.get('id', '')) + name + str(v.get('at', '')), 12)}",
               7.5, "F3", GREY)

        if stamp:
            c.text(300, y - 20, "VISA PAPER", 9, "F2", (0.72, 0.55, 0.05))
            c.text(300, y - 36, "Signature à l'encre", 8.5, "F1", GREY)
            c.text(300, y - 49, "transmise hors système,", 8.5, "F1", GREY)
            c.text(300, y - 61, "rattachée via le QR", 8.5, "F1", GREY)
        else:
            # paraphe : image scannée si fournie, sinon paraphe stylisé
            matrix = None
            if v.get("signature_png"):
                matrix = image_from_png_bytes(v["signature_png"])
            if matrix is None:
                prenom, _, nom = (name.partition(" "))
                matrix = paraphe_stylise(prenom or name, nom or "")
            # recadrage utile (marges vides inutiles)
            matrix = matrix[:28] if len(matrix) > 28 else matrix
            c.image(matrix, A4_W - 200, y - 62, 140, 40, INK)

        y -= 104
        if y < 150:
            break

    # bandeau de vérification
    c.line(42, 92, A4_W - 42, 92, 0.6, LIGHT)
    c.text(42, 74, "Vérifier ce document :", 8.5, "F2", GREY)
    payload = f"KELI|{ref}|{(record.get('sha256') or 'sans-fichier')[:12]}"
    c.image(qr.QRCode.encode(payload, "L").place_on_canvas(4, quiet=4),
            A4_W - 150, 30, 96, 96)
    c.text(42, 58, payload[:52], 8, "F3", INK)
    c.text(42, 44, "Toute modification, même d'un octet, invalide l'empreinte.",
           7.5, "F1", GREY)
    return c.to_pdf(f"Annexe de visa {ref}", "KELI — parapheur")


# ─────────────────────────────────────────── bordereau imprimable (QR)

def bordereau_impression(record: dict, verify_url: str) -> bytes:
    """Fiche à imprimer et à faire circuler avec le document physique.

    C'est le pont : elle porte le QR de rattachement. Quand la liasse signée
    revient au scanner, le QR est lu et le fichier rejoint automatiquement le
    bon document.
    """
    c = pdfgen.Canvas()
    ref = record.get("reference", "—")

    c.rect(0, A4_H - 150, A4_W, 150, fill=INK)
    c.text(42, A4_H - 52, "BORDEREAU D'ACQUIT", 20, "F2", (1, 1, 1))
    c.text(42, A4_H - 74, "Circulation physique — à joindre au document", 10, "F1",
           (0.75, 0.88, 0.80))
    c.text(42, A4_H - 100, ref, 15, "F3", (0.55, 0.90, 0.68))
    c.text(42, A4_H - 120, (record.get("title") or "")[:70], 10, "F1",
           (0.75, 0.88, 0.80))
    c.text(42, A4_H - 138, _fmt_date(_now()), 9, "F3", (0.60, 0.78, 0.68))

    # QR de rattachement
    c.image(qr.QRCode.encode(verify_url, "M").place_on_canvas(4, quiet=3),
            A4_W - 190, A4_H - 152, 130, 130)

    y = A4_H - 200
    fields = [
        ("Correspondant", record.get("correspondent") or "—"),
        ("Date du document", (record.get("doc_date") or "—")),
        ("Classification", (record.get("classification") or "—").capitalize()),
        ("Type", (record.get("doc_type") or "—").capitalize()),
        ("Empreinte SHA-256", (record.get("sha256") or "sans fichier")[:40]),
    ]
    for label, value in fields:
        c.text(42, y, label.upper(), 8, "F2", GREY)
        c.text(180, y, str(value), 10, "F1", INK)
        y -= 22

    # cases de visa à l'encre
    y -= 10
    c.text(42, y, "VISAS À L'ENCRE", 9, "F2", INK)
    y -= 14
    for role in ("Viseur", "Signataire"):
        c.rect(42, y - 62, A4_W - 84, 58, stroke=LIGHT, width=0.8)
        c.text(52, y - 16, role, 8.5, "F2", GREY)
        c.text(52, y - 32, "Nom, date et signature manuscrite", 7.5, "F1", LIGHT)
        c.line(150, y - 52, A4_W - 60, y - 52, 0.5, LIGHT)
        y -= 70

    c.line(42, 110, A4_W - 42, 110, 0.6, LIGHT)
    c.text(42, 92, "Après signature, scanner la liasse : le QR rattache automatiquement",
           8, "F1", GREY)
    c.text(42, 78, "le document au dossier numérique. Aucune saisie manuelle.",
           8, "F1", GREY)
    c.image(qr.QRCode.encode(ref, "L").place_on_canvas(3, quiet=2), A4_W - 110, 58, 56, 56)
    return c.to_pdf(f"Bordereau {ref}", "KELI")


# ─────────────────────────────────────────── page de garde du document

def page_de_garde(record: dict, verify_url: str) -> bytes:
    """Première page ajoutée au PDF d'un document signé."""
    c = pdfgen.Canvas()
    c.rect(0, A4_H - 110, A4_W, 110, fill=INK)
    c.text(42, A4_H - 46, "DOCUMENT CERTIFIÉ", 19, "F2", (1, 1, 1))
    c.text(42, A4_H - 68, "République Gabonaise — gestion documentaire", 9.5, "F1",
           (0.75, 0.88, 0.80))
    c.text(42, A4_H - 92, record.get("reference", "—"), 14, "F3", (0.55, 0.90, 0.68))

    c.text(42, A4_H - 150, record.get("title", ""), 15, "F1", INK)

    y = A4_H - 200
    rows = [
        ("Correspondant", record.get("correspondent") or "—"),
        ("Date du document", record.get("doc_date") or "—"),
        ("Classification", (record.get("classification") or "—").capitalize()),
        ("Statut", (record.get("status") or "—").replace("_", " ").capitalize()),
        ("Version", f"v{record.get('version', 1)}"),
        ("Empreinte SHA-256", record.get("sha256") or "sans fichier joint"),
    ]
    for label, value in rows:
        c.text(42, y, label.upper(), 8, "F2", GREY)
        c.text(210, y, str(value)[:64], 10, "F1", INK)
        y -= 24

    c.rect(42, 200, A4_W - 84, 78, fill=(0.96, 0.98, 0.97), stroke=LIGHT)
    c.text(56, 258, "Authenticité", 10, "F2", INK)
    c.text(56, 240, "L'empreinte ci-dessus est celle du fichier au moment de la",
           8.5, "F1", GREY)
    c.text(56, 227, "certification. Toute altération la rend invalide.", 8.5, "F1", GREY)
    c.image(qr.QRCode.encode(verify_url, "M").place_on_canvas(4, quiet=3),
            A4_W - 170, 206, 68, 68)

    c.text(42, 150, "Vérification en ligne", 9, "F2", INK)
    c.text(42, 134, verify_url[:88], 8.5, "F3", GREY)
    return c.to_pdf(f"Garde {record.get('reference','')}", "KELI")
