#!/usr/bin/env python3
"""
Générateur de codes QR — implémentation complète, sans aucune dépendance.

Sert au « pont physique → numérique » : chaque document sortant porte un QR
qui contient son identifiant. Quand le document signé à la main revient sur
le scanner, l'assistant scanne la liasse, le QR est lu, et le fichier est
automatiquement rattaché au bon document — sans recherche manuelle.

Conforme ISO/IEC 18004. Modes supportés : octet (byte) uniquement, ce qui
suffit pour une URL interne. Versions 1 à 10, niveaux de correction L et M.

API :
    qr = QRCode.encode("https://ged.example.ga/d/42")
    modules = qr.matrix          # liste de listes de booléens (True = noir)
    qr.svg()                     # chaîne SVG autonome
    qr.place_on_canvas(px, quiet) # matrice avec marge blanche
"""

from __future__ import annotations

# ─────────────────────────────────────────── tables de la norme (Table 9)

# version -> niveau -> (nb de mots de correction par bloc, [(blocs, données)])
BLOCKS = {
    1:  {"L": (7,  [(1, 19)]),           "M": (10, [(1, 16)])},
    2:  {"L": (10, [(1, 34)]),           "M": (16, [(1, 28)])},
    3:  {"L": (15, [(1, 55)]),           "M": (26, [(1, 44)])},
    4:  {"L": (20, [(1, 80)]),           "M": (18, [(2, 32)])},
    5:  {"L": (26, [(1, 108)]),          "M": (24, [(2, 43)])},
    6:  {"L": (18, [(2, 68)]),           "M": (16, [(4, 27)])},
    7:  {"L": (20, [(2, 78)]),           "M": (18, [(4, 31)])},
    8:  {"L": (24, [(2, 97)]),           "M": (22, [(2, 38), (2, 39)])},
    9:  {"L": (30, [(2, 116)]),          "M": (22, [(3, 36), (2, 37)])},
    10: {"L": (18, [(2, 68), (2, 69)]),  "M": (26, [(4, 43), (1, 44)])},
}

# positions des motifs d'alignement
ALIGNMENT = {
    1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30],
    6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50],
}

# 2 bits de niveau + 3 bits de masque, puis BCH(15,5), XOR 0x5412
ECC_BITS = {"L": 0b01, "M": 0b00}
FORMAT_MASK = 0x5412
VERSION_POLY = 0x1F25

# ─────────────────────────────────────────── corps de Galois GF(256), poly 0x11D

_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    """Polynôme générateur de Reed-Solomon : (x - a^0)(x - a^1)…(x - a^(deg-1))."""
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        for j, c in enumerate(poly):
            nxt[j] ^= c
            nxt[j + 1] ^= _mul(c, _EXP[i])
        poly = nxt
    return poly


def _rs_encode(data: list[int], degree: int) -> list[int]:
    """Reste de la division polynomiale : les `degree` mots de correction."""
    gen = _rs_generator(degree)
    msg = list(data) + [0] * degree
    for i in range(len(data)):
        coef = msg[i]
        if coef:
            for j, g in enumerate(gen):
                msg[i + j] ^= _mul(g, coef)
    return msg[len(data):]


# ─────────────────────────────────────────── encodage des données

def _data_capacity(version: int, level: str) -> int:
    _, groups = BLOCKS[version][level]
    return sum(n * d for n, d in groups)


def _encode_data(payload: bytes, version: int, level: str) -> list[int]:
    capacity = _data_capacity(version, level)
    bits: list[int] = []

    def put(value: int, length: int):
        for i in range(length - 1, -1, -1):
            bits.append((value >> i) & 1)

    put(0b0100, 4)                                   # mode octet
    put(len(payload), 8 if version <= 9 else 16)     # compteur de caractères
    for byte in payload:
        put(byte, 8)

    # terminateur, alignement octet, remplissage alterné
    remaining = capacity * 8 - len(bits)
    put(0, min(4, remaining))
    while len(bits) % 8:
        bits.append(0)
    pad = [0xEC, 0x11]
    i = 0
    while len(bits) < capacity * 8:
        put(pad[i % 2], 8)
        i += 1

    return [int("".join(str(b) for b in bits[i:i + 8]), 2) for i in range(0, len(bits), 8)]


def _interleave(codewords: list[int], version: int, level: str) -> list[int]:
    """Entrelacement des blocs de données et de correction (norme §7.6)."""
    ec_len, groups = BLOCKS[version][level]
    blocks, ecs, offset = [], [], 0
    for count, size in groups:
        for _ in range(count):
            chunk = codewords[offset:offset + size]
            offset += size
            blocks.append(chunk)
            ecs.append(_rs_encode(chunk, ec_len))

    out: list[int] = []
    for i in range(max(len(b) for b in blocks)):
        for block in blocks:
            if i < len(block):
                out.append(block[i])
    for i in range(ec_len):
        for ec in ecs:
            out.append(ec[i])
    return out


# ─────────────────────────────────────────── construction de la matrice

class QRCode:
    def __init__(self, version: int, level: str, mask: int, matrix: list[list[bool]]):
        self.version = version
        self.level = level
        self.mask = mask
        self.matrix = matrix

    # ── API publique ──────────────────────────────────────
    @staticmethod
    def encode(text: str, level: str = "M") -> "QRCode":
        payload = text.encode("utf-8")
        if level not in ECC_BITS:
            raise ValueError("niveau de correction : 'L' ou 'M'")
        for version in range(1, 11):
            header_bits = 4 + (8 if version <= 9 else 16)
            if header_bits + len(payload) * 8 <= _data_capacity(version, level) * 8:
                break
        else:
            raise ValueError("charge trop volumineuse (limite : ~150 octets en M v10)")

        codewords = _encode_data(payload, version, level)
        stream = _interleave(codewords, version, level)

        best = None
        for mask in range(8):
            m = _build_matrix(version, level, mask, stream)
            penalty = _penalty(m)
            if best is None or penalty < best[0]:
                best = (penalty, mask, m)
        _, mask, matrix = best
        return QRCode(version, level, mask, matrix)

    @property
    def size(self) -> int:
        return len(self.matrix)

    def place_on_canvas(self, pixel_size: int = 21, quiet: int = 4) -> list[list[bool]]:
        """Matrice agrandie avec marge blanche (les lecteurs l'exigent)."""
        total = (self.size + quiet * 2) * pixel_size
        canvas = [[False] * total for _ in range(total)]
        for y in range(self.size):
            for x in range(self.size):
                if self.matrix[y][x]:
                    y0 = (y + quiet) * pixel_size
                    x0 = (x + quiet) * pixel_size
                    for dy in range(pixel_size):
                        row = canvas[y0 + dy]
                        for dx in range(pixel_size):
                            row[x0 + dx] = True
        return canvas

    def svg(self, module_px: int = 4, quiet: int = 4, dark: str = "#000000") -> str:
        n = self.size + quiet * 2
        parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{n * module_px}" '
            f'height="{n * module_px}" viewBox="0 0 {n} {n}" shape-rendering="crispEdges">',
            f'<rect width="{n}" height="{n}" fill="#ffffff"/>',
            f'<path fill="{dark}" d="',
        ]
        for y in range(self.size):
            for x in range(self.size):
                if self.matrix[y][x]:
                    parts.append(f"M{x + quiet} {y + quiet}h1v1h-1z")
        parts.append('"/></svg>')
        return "".join(parts)


def _build_matrix(version: int, level: str, mask: int, stream: list[int]) -> list[list[bool]]:
    n = 17 + 4 * version
    m = [[False] * n for _ in range(n)]
    reserved = [[False] * n for _ in range(n)]

    def reserve(x0, y0, w, h):
        for y in range(y0, y0 + h):
            for x in range(x0, x0 + w):
                if 0 <= x < n and 0 <= y < n:
                    reserved[y][x] = True

    # 1. motifs de repérage (finder) + séparateurs
    for ox, oy in ((0, 0), (n - 7, 0), (0, n - 7)):
        for y in range(-1, 8):
            for x in range(-1, 8):
                px, py = ox + x, oy + y
                if not (0 <= px < n and 0 <= py < n):
                    continue
                inside = (0 <= x <= 6 and 0 <= y <= 6)
                dark = inside and (x in (0, 6) or y in (0, 6) or (2 <= x <= 4 and 2 <= y <= 4))
                m[py][px] = dark
        reserve(ox - 1, oy - 1, 9, 9)

    # 2. motifs de synchronisation (timing)
    for i in range(8, n - 8):
        val = (i % 2 == 0)
        m[6][i] = val
        m[i][6] = val
        reserved[6][i] = True
        reserved[i][6] = True

    # 3. motifs d'alignement
    pos = ALIGNMENT[version]
    for cy in pos:
        for cx in pos:
            if (cx, cy) in ((6, 6), (6, n - 7), (n - 7, 6)):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    d = max(abs(dx), abs(dy))
                    m[cy + dy][cx + dx] = d != 1
            reserve(cx - 2, cy - 2, 5, 5)

    # 4. module noir fixe + zones réservées du format
    m[n - 8][8] = True
    reserved[n - 8][8] = True
    reserve(0, 8, 9, 1)
    reserve(8, 0, 1, 9)
    reserve(n - 8, 8, 8, 1)   # ligne 8, colonnes n-8 .. n-1
    reserve(8, n - 7, 1, 7)   # colonne 8, lignes n-7 .. n-1

    # 5. information de version (versions >= 7)
    if version >= 7:
        bits = _version_bits(version)
        for i in range(18):
            bit = (bits >> i) & 1 == 1
            a, b = n - 11 + (i % 3), i // 3
            m[b][a] = bit
            m[a][b] = bit
        reserve(n - 11, 0, 3, 6)
        reserve(0, n - 11, 6, 3)

    # 6. placement des données en zigzag
    bit_index = 0
    total_bits = len(stream) * 8
    col = n - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        cols = (col, col - 1)
        for row in (range(n - 1, -1, -1) if upward else range(n)):
            for c in cols:
                if reserved[row][c]:
                    continue
                bit = False
                if bit_index < total_bits:
                    bit = (stream[bit_index >> 3] >> (7 - (bit_index & 7))) & 1 == 1
                bit_index += 1
                m[row][c] = bit ^ _mask_bit(mask, row, c)
        upward = not upward
        col -= 2

    # 7. information de format
    _place_format(m, level, mask, n)
    return m


def _mask_bit(mask: int, row: int, col: int) -> bool:
    if mask == 0: return (row + col) % 2 == 0
    if mask == 1: return row % 2 == 0
    if mask == 2: return col % 3 == 0
    if mask == 3: return (row + col) % 3 == 0
    if mask == 4: return (row // 2 + col // 3) % 2 == 0
    if mask == 5: return (row * col) % 2 + (row * col) % 3 == 0
    if mask == 6: return ((row * col) % 2 + (row * col) % 3) % 2 == 0
    return ((row + col) % 2 + (row * col) % 3) % 2 == 0


def _format_bits(level: str, mask: int) -> int:
    """BCH(15,5), générateur 0b10100110111, puis XOR 0x5412 (norme §7.9)."""
    data = (ECC_BITS[level] << 3) | mask
    rem = data << 10
    gen = 0b10100110111
    for i in range(4, -1, -1):
        if rem & (1 << (i + 10)):
            rem ^= gen << i
    return ((data << 10) | rem) ^ FORMAT_MASK


def _version_bits(version: int) -> int:
    """BCH(18,6), générateur 0b1111100100101 (norme §7.10)."""
    rem = version << 12
    gen = VERSION_POLY
    for i in range(5, -1, -1):
        if rem & (1 << (i + 12)):
            rem ^= gen << i
    return (version << 12) | rem


def _place_format(m: list[list[bool]], level: str, mask: int, n: int) -> None:
    """Place les deux copies de l'information de format (norme §7.9.1).

    Attention à la sémantique, source classique d'erreur : le bit i ne va pas
    au même endroit dans les deux copies. Copie verticale : bits 0-5 sur la
    colonne 8 en haut, 6-7 décalés d'une ligne, 8-14 en bas. Copie
    horizontale : bits 0-7 à droite sur la ligne 8, 8-14 en haut à gauche.
    """
    bits = _format_bits(level, mask)

    for i in range(15):
        bit = (bits >> i) & 1 == 1
        # copie verticale (colonne 8)
        if i < 6:
            m[i][8] = bit
        elif i < 8:
            m[i + 1][8] = bit
        else:
            m[n - 15 + i][8] = bit
        # copie horizontale (ligne 8)
        if i < 8:
            m[8][n - 1 - i] = bit
        elif i < 9:
            m[8][15 - i] = bit
        else:
            m[8][14 - i] = bit

    m[n - 8][8] = True   # module toujours sombre


def _penalty(m: list[list[bool]]) -> int:
    """Score de pénalité (norme §7.8.3) : on retient le masque le plus lisible."""
    n = len(m)
    score = 0

    # règle 1 : séries de 5 modules ou plus
    for line in list(m) + [[m[y][x] for y in range(n)] for x in range(n)]:
        run, prev = 1, line[0]
        for v in line[1:]:
            if v == prev:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run, prev = 1, v
        if run >= 5:
            score += 3 + (run - 5)

    # règle 2 : blocs 2x2 de même couleur
    for y in range(n - 1):
        for x in range(n - 1):
            if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                score += 3

    # règle 3 : motif 1:1:3:1:1 ressemblant à un repère
    pat_a = [True, False, True, True, True, False, True, False, False, False, False]
    pat_b = [False, False, False, False, True, False, True, True, True, False, True]
    for line in list(m) + [[m[y][x] for y in range(n)] for x in range(n)]:
        for i in range(n - 10):
            seg = line[i:i + 11]
            if seg == pat_a or seg == pat_b:
                score += 40

    # règle 4 : déséquilibre clair/sombre
    dark = sum(sum(1 for v in row if v) for row in m)
    ratio = dark * 100 // (n * n)
    score += 10 * (abs(ratio - 50) // 5)
    return score


if __name__ == "__main__":
    qr = QRCode.encode("https://ged.example.ga/d/42")
    print(f"version {qr.version}, niveau {qr.level}, masque {qr.mask}, {qr.size}x{qr.size}")
    for row in qr.matrix:
        print("".join("██" if v else "  " for v in row))
