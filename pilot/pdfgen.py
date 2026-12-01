#!/usr/bin/env python3
"""
Génération de PDF sans dépendance — sert au parapheur.

Produit des pages A4 avec du texte positionné (polices Times-Roman, Helvetica,
Courier en WinAnsiEncoding, ce qui couvre le français : é è à ç ô û œ €), des
rectangles, des lignes et des images tramées (pour le QR et la signature).

Pourquoi écrire un générateur plutôt que d'installer ReportLab : c'est la
même contrainte que pour le QR — zéro dépendance à installer, à patcher et à
auditer. Le sous-ensemble PDF utilisé ici (PDF 1.4, objets simples, flux non
compressés) tient en quelques centaines de lignes et reste lisible par
n'importe quel lecteur.
"""

from __future__ import annotations

# ── encodage WinAnsi : CP1252 convient, sauf quelques positions particulières
def _winansi(text: str) -> bytes:
    out = bytearray()
    for ch in text:
        try:
            out += ch.encode("cp1252")
        except UnicodeEncodeError:
            # repli lisible plutôt qu'un échec : œ et € existent en cp1252,
            # le reste (cyrillique, emoji) devient « ? ».
            out += b"?"
    return bytes(out)


def _escape(text: str) -> bytes:
    return (_winansi(text).replace(b"\\", b"\\\\")
            .replace(b"(", b"\\(").replace(b")", b"\\)"))


class Canvas:
    """Constructeur de contenu PDF (une page à la fois)."""

    def __init__(self, width: float = 595.28, height: float = 841.89):
        self.width, self.height = width, height
        self.ops: list[bytes] = []
        self.images: list[dict] = []

    # ── primitives ────────────────────────────────────────
    def text(self, x: float, y: float, content: str, size: float = 10,
             font: str = "F1", color: tuple[float, float, float] = (0, 0, 0)):
        r, g, b = color
        self.ops.append(b"BT %.3f %.3f %.3f rg /%s %.2f Tf %.2f %.2f Td (%s) Tj ET" % (
            r, g, b, font.encode(), size, x, y, _escape(content)))

    def text_right(self, x_right: float, y: float, content: str, size: float = 10,
                   font: str = "F1", color=(0, 0, 0)):
        # largeur approximative : Times ~0.50 em, Helvetica ~0.52 em, Courier 0.60
        factor = {"F1": 0.50, "F2": 0.52, "F3": 0.60}.get(font, 0.52)
        self.text(x_right - len(content) * size * factor, y, content, size, font, color)

    def rect(self, x: float, y: float, w: float, h: float,
             fill: tuple[float, float, float] | None = None,
             stroke: tuple[float, float, float] | None = None, width: float = 0.7):
        if fill:
            self.ops.append(b"%.3f %.3f %.3f rg" % fill)
        if stroke:
            self.ops.append(b"%.3f %.3f %.3f RG %.2f w" % (*stroke, width))
        op = b"B" if (fill and stroke) else (b"f" if fill else b"S")
        self.ops.append(b"%.2f %.2f %.2f %.2f re %s" % (x, y, w, h, op))

    def line(self, x1: float, y1: float, x2: float, y2: float,
             width: float = 0.7, color: tuple[float, float, float] = (0, 0, 0)):
        self.ops.append(b"%.3f %.3f %.3f RG %.2f w %.2f %.2f m %.2f %.2f l S" % (
            *color, width, x1, y1, x2, y2))

    def image(self, matrix: list[list[bool]], x: float, y: float,
              w: float, h: float, dark: tuple[float, float, float] = (0, 0, 0)):
        """Place une matrice de booléens comme image 1 bit (QR codes)."""
        name = f"Im{len(self.images) + 1}"
        self.images.append({"name": name, "matrix": matrix, "dark": dark})
        self.ops.append(b"q %.2f 0 0 %.2f %.2f %.2f cm /%s Do Q" % (
            w, h, x, y, name.encode()))

    # ── sortie ────────────────────────────────────────────
    def to_pdf(self, title: str = "Document", author: str = "KELI") -> bytes:
        objs: list[bytes] = []

        def add(obj: bytes) -> int:
            objs.append(obj)
            return len(objs)

        # 1 catalogue, 2 pages, 3 page — les indices doivent être stables
        objs.append(b"")            # 1 : catalogue (rempli plus bas)
        objs.append(b"")            # 2 : arbre des pages
        objs.append(b"")            # 3 : la page
        objs.append(b"")            # 4 : flux de contenu

        # ressources images
        import zlib
        img_ids = []
        for img in self.images:
            rows = img["matrix"]
            h, w = len(rows), len(rows[0])
            r, g, b = img["dark"]
            black = bytes((int(r * 255), int(g * 255), int(b * 255)))
            white = b"\xff\xff\xff"
            # Un octet par composante, ligne par ligne : pas d'empaquetage de
            # bits, donc aucun risque de décalage quand la largeur n'est pas
            # un multiple de 8. Le flux est compressé ensuite (zlib).
            rgb = bytearray()
            for row in rows:
                for px in row:
                    rgb += black if px else white
            compressed = zlib.compress(bytes(rgb), 9)
            body = (b"<< /Type /XObject /Subtype /Image /Width %d /Height %d "
                    b"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode "
                    b"/Length %d >>\nstream\n" % (w, h, len(compressed)))
            img_ids.append(add(body + compressed + b"\nendstream"))

        # polices (14 standard, aucune incorporation requise)
        font_ids = []
        for base in (b"Times-Roman", b"Helvetica", b"Courier"):
            font_ids.append(add(b"<< /Type /Font /Subtype /Type1 /BaseFont /" + base +
                                b" /Encoding /WinAnsiEncoding >>"))

        # table des images : on résout les noms vers les objets
        xobj_entries = b" ".join(
            b"/" + img["name"].encode() + b" %d 0 R" % oid
            for img, oid in zip(self.images, img_ids))

        content = b"\n".join(self.ops)
        objs[3] = (b"<< /Length %d >>\nstream\n" % len(content)) + content + b"\nendstream"
        objs[2] = (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.2f %.2f] "
            b"/Contents 4 0 R /Resources << /Font << /F1 %d 0 R /F2 %d 0 R /F3 %d 0 R >> "
            b"/XObject << %s >> >> >>"
            % (self.width, self.height, font_ids[0], font_ids[1], font_ids[2], xobj_entries))
        objs[1] = b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"
        objs[0] = b"<< /Type /Catalog /Pages 2 0 R >>"

        # assemblage
        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = [0]
        for i, obj in enumerate(objs, start=1):
            offsets.append(len(out))
            out += b"%d 0 obj\n" % i + obj + b"\nendobj\n"

        xref_at = len(out)
        out += b"xref\n0 %d\n" % (len(objs) + 1)
        out += b"0000000000 65535 f \n"
        for off in offsets[1:]:
            out += b"%010d 00000 n \n" % off
        out += (b"trailer\n<< /Size %d /Root 1 0 R /Info << /Title (%s) /Author (%s) "
                b"/Producer (KELI) >> >>\nstartxref\n%d\n%%%%EOF\n"
                % (len(objs) + 1, _escape(title), _escape(author), xref_at))
        return bytes(out)


def pdf_text_layer_check(pdf: bytes, needle: str) -> bool:
    """Vérifie qu'un texte est présent dans les flux (test, pas production)."""
    return needle.encode("cp1252", "replace") in pdf or needle.encode() in pdf
