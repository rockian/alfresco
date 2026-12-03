#!/usr/bin/env python3
"""
Décodeur de codes QR — sans aucune dépendance.

Ferme la boucle physique → numérique : le bordereau porte un QR, la liasse est
signée à l'encre et scannée, le QR est relu et le scan rejoint automatiquement
le document d'origine.

Trois étages, testables séparément :

1. `png_to_luminance`   — lecture du PNG et binarisation (Otsu).
2. `locate_and_sample`  — détection des trois motifs de repérage, puis
                          échantillonnage de la grille de modules.
3. `decode_matrix`      — décodage pur : information de format (BCH), masque,
                          lecture en zigzag, désentrelacement, correction
                          Reed-Solomon, interprétation du mode.

La correction d'erreurs n'est pas un luxe : un scan comporte toujours du bruit,
un coin corné, une trame de photocopieuse. Sans Reed-Solomon, un décodeur ne
fonctionne que sur des images synthétiques.
"""

from __future__ import annotations

import struct
import zlib

# ─────────────────────────────────────────── GF(256), polynôme 0x11D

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


def gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def gf_div(a: int, b: int) -> int:
    if b == 0:
        raise ZeroDivisionError
    if a == 0:
        return 0
    return _EXP[(_LOG[a] - _LOG[b]) % 255]


def gf_inv(a: int) -> int:
    if a == 0:
        raise ZeroDivisionError
    return _EXP[255 - _LOG[a]]


def _poly_eval(poly: list[int], x: int) -> int:
    """Évalue un polynôme de coefficients EN ORDRE CROISSANT au point x.

    Schéma de Horner sur les coefficients du plus haut degré vers le plus bas.
    Lire `reversed(poly)` comme un ordre décroissant est l'erreur classique :
    elle rend non nuls les syndromes d'un mot de code valide, et tout le
    décodeur Reed-Solomon échoue ensuite pour de mauvaises raisons.
    """
    acc = 0
    for coef in poly:
        acc = gf_mul(acc, x) ^ coef
    return acc


def _poly_mul(a: list[int], b: list[int]) -> list[int]:
    out = [0] * (len(a) + len(b) - 1)
    for i, ca in enumerate(a):
        if ca == 0:
            continue
        for j, cb in enumerate(b):
            if cb:
                out[i + j] ^= gf_mul(ca, cb)
    return out


# ─────────────────────────────────────────── tables de blocs (comme qr.py)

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

ALIGNMENT = {
    1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30],
    6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50],
}

ECC_BITS = {"L": 0b01, "M": 0b00, "Q": 0b11, "H": 0b10}
BITS_ECC = {v: k for k, v in ECC_BITS.items()}
FORMAT_MASK = 0x5412


# ─────────────────────────────────────────── information de format (BCH)

def _format_candidates() -> dict[int, tuple[str, int]]:
    """Les 32 combinaisons légales de (niveau, masque) → mot de 15 bits."""
    table = {}
    for level, bits in ECC_BITS.items():
        for mask in range(8):
            data = (bits << 3) | mask
            rem = data << 10
            gen = 0b10100110111
            for i in range(4, -1, -1):
                if rem & (1 << (i + 10)):
                    rem ^= gen << i
            word = ((data << 10) | rem) ^ FORMAT_MASK
            table[word] = (level, mask)
    return table


_FORMATS = _format_candidates()


def _hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def decode_format(bits: int) -> tuple[str, int] | None:
    """Retrouve (niveau, masque) par distance de Hamming minimale.

    Le format est protégé par un BCH(15,5) capable de corriger 3 erreurs.
    Comparer aux 32 mots légaux est plus simple qu'un décodeur BCH et
    strictement équivalent.
    """
    best, best_d = None, 99
    for word, info in _FORMATS.items():
        d = _hamming(bits, word)
        if d < best_d:
            best, best_d = info, d
    if best_d <= 3:
        return best
    return None


# ─────────────────────────────────────────── Reed-Solomon (décodage)

def rs_syndromes(codewords: list[int], ec_len: int) -> list[int]:
    return [_poly_eval(codewords, _EXP[i]) for i in range(ec_len)]


def berlekamp_massey(syndromes: list[int]) -> list[int]:
    """Polynôme localisateur d'erreurs, coefficients en ordre croissant."""
    C = [1]
    B = [1]
    L = 0
    m = 1
    b = 1
    for n in range(len(syndromes)):
        d = syndromes[n]
        for i in range(1, L + 1):
            if i < len(C):
                d ^= gf_mul(C[i], syndromes[n - i])
        if d == 0:
            m += 1
        else:
            coef = gf_div(d, b)
            T = C[:]
            shift = [0] * m + B
            if len(shift) > len(C):
                C = C + [0] * (len(shift) - len(C))
            for i, val in enumerate(shift):
                C[i] ^= gf_mul(coef, val)
            if 2 * L <= n:
                L = n + 1 - L
                B = T
                b = d
                m = 1
            else:
                m += 1
    return C[:L + 1]


def rs_correct(codewords: list[int], ec_len: int) -> list[int] | None:
    """Corrige jusqu'à ec_len//2 erreurs. Renvoie None si irrécupérable."""
    synd = rs_syndromes(codewords, ec_len)
    if not any(synd):
        return codewords
    err_loc = berlekamp_massey(synd)
    n_err = len(err_loc) - 1
    if n_err == 0 or n_err > ec_len // 2:
        return None
    # Recherche de Chien. La j-ième erreur (en partant de la fin) est
    # localisée par X_j = α^(n-1-pos). On teste donc les puissances croissantes
    # α^j et on en déduit la position par pos = n-1-j. Tester α^-i ne trouve
    # aucune racine : l'exposant doit être positif par construction.
    positions = []
    n = len(codewords)
    for j in range(n):
        x = _EXP[j % 255]
        if _poly_eval(err_loc, x) == 0:
            positions.append(n - 1 - j)
    if len(positions) != n_err:
        return None
    # magnitudes de Forney
    err_eval = _poly_mul(synd[::-1], err_loc)  # simplifié : résolution linéaire
    # On résout le système linéaire plutôt que d'appliquer Forney, ce qui est
    # plus court à écrire et suffisant pour de petites valeurs de n_err.
    out = list(codewords)
    try:
        mags = _solve_magnitudes(synd, positions, n)
    except ArithmeticError:
        return None
    for pos, mag in zip(positions, mags):
        out[pos] ^= mag
    # vérification : les syndromes doivent s'annuler
    if any(rs_syndromes(out, ec_len)):
        return None
    return out


def _solve_magnitudes(syndromes: list[int], positions: list[int],
                      n: int) -> list[int]:
    """Résout S_j = Σ_k e_k · X_k^j  (X_k = α^(n-1-pos_k)), j = 0..t-1."""
    t = len(positions)
    xs = [_EXP[(n - 1 - p) % 255] for p in positions]
    # matrice de Vandermonde t×t sur GF(256)
    a = [[_EXP[(j * _LOG[x]) % 255] for x in xs] for j in range(t)]
    b = [syndromes[j] for j in range(t)]
    return _gauss_solve(a, b)


def _gauss_solve(a: list[list[int]], b: list[int]) -> list[int]:
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        pivot = None
        for r in range(col, n):
            if m[r][col]:
                pivot = r
                break
        if pivot is None:
            raise ArithmeticError("matrice singulière")
        m[col], m[pivot] = m[pivot], m[col]
        inv = gf_inv(m[col][col])
        m[col] = [gf_mul(v, inv) for v in m[col]]
        for r in range(n):
            if r != col and m[r][col]:
                f = m[r][col]
                m[r] = [a1 ^ gf_mul(f, a2) for a1, a2 in zip(m[r], m[col])]
    return [m[i][n] for i in range(n)]


# ─────────────────────────────────────────── lecture de la matrice

def _mask_bit(mask: int, row: int, col: int) -> bool:
    if mask == 0: return (row + col) % 2 == 0
    if mask == 1: return row % 2 == 0
    if mask == 2: return col % 3 == 0
    if mask == 3: return (row + col) % 3 == 0
    if mask == 4: return (row // 2 + col // 3) % 2 == 0
    if mask == 5: return (row * col) % 2 + (row * col) % 3 == 0
    if mask == 6: return ((row * col) % 2 + (row * col) % 3) % 2 == 0
    return ((row + col) % 2 + (row * col) % 3) % 2 == 0


def _reserved_map(version: int) -> list[list[bool]]:
    """Cartographie les modules occupés par des fonctions fixes."""
    n = 17 + 4 * version
    r = [[False] * n for _ in range(n)]

    def mark(x0, y0, w, h):
        for y in range(y0, y0 + h):
            for x in range(x0, x0 + w):
                if 0 <= x < n and 0 <= y < n:
                    r[y][x] = True

    mark(0, 0, 9, 9)                  # repère + séparateur + format HG
    mark(n - 8, 0, 8, 9)              # repère haut-droit
    mark(0, n - 8, 9, 8)              # repère bas-gauche
    mark(6, 0, 1, n)                  # synchronisation verticale
    mark(0, 6, n, 1)                  # synchronisation horizontale
    for cy in ALIGNMENT[version]:
        for cx in ALIGNMENT[version]:
            if (cx, cy) in ((6, 6), (6, n - 7), (n - 7, 6)):
                continue
            mark(cx - 2, cy - 2, 5, 5)
    if version >= 7:
        mark(n - 11, 0, 3, 6)
        mark(0, n - 11, 6, 3)
    return r


def _read_format(matrix: list[list[bool]]) -> int:
    """Reconstitue les 15 bits de format depuis la copie autour du repère HG."""
    n = len(matrix)
    bits = 0
    for i in range(15):
        if i < 6:
            v = matrix[i][8]
        elif i < 8:
            v = matrix[i + 1][8]
        else:
            v = matrix[n - 15 + i][8]
        if v:
            bits |= 1 << i
    return bits


def _read_codewords(matrix: list[list[bool]], version: int,
                    mask: int) -> list[int]:
    """Parcourt en zigzag et retire le masque."""
    n = len(matrix)
    reserved = _reserved_map(version)
    bits: list[int] = []
    col = n - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        for row in (range(n - 1, -1, -1) if upward else range(n)):
            for c in (col, col - 1):
                if reserved[row][c]:
                    continue
                v = matrix[row][c] ^ _mask_bit(mask, row, c)
                bits.append(1 if v else 0)
        upward = not upward
        col -= 2
    # regroupe par octets
    nbytes = len(bits) // 8
    return [int("".join(str(b) for b in bits[i * 8:(i + 1) * 8]), 2)
            for i in range(nbytes)]


def _deinterleave(codewords: list[int], version: int, level: str):
    """Sépare les blocs et renvoie (données concaténées, ok)."""
    if level not in BLOCKS[version]:
        return None
    ec_len, groups = BLOCKS[version][level]
    sizes = []
    for count, size in groups:
        sizes.extend([size] * count)
    n_blocks = len(sizes)
    total_data = sum(sizes)
    if len(codewords) < total_data + ec_len * n_blocks:
        return None
    blocks = [[] for _ in range(n_blocks)]
    idx = 0
    max_data = max(sizes)
    for i in range(max_data):
        for b, size in enumerate(sizes):
            if i < size:
                blocks[b].append(codewords[idx])
                idx += 1
    ecs = [[] for _ in range(n_blocks)]
    for i in range(ec_len):
        for b in range(n_blocks):
            ecs[b].append(codewords[idx])
            idx += 1

    out: list[int] = []
    for b, size in enumerate(sizes):
        corrected = rs_correct(blocks[b] + ecs[b], ec_len)
        if corrected is None:
            return None
        out.extend(corrected[:size])
    return out


def _parse_payload(data: list[int]) -> str | None:
    """Interprète les mots de données : mode octet uniquement (notre cas)."""
    bits: list[int] = []
    for byte in data:
        for k in range(7, -1, -1):
            bits.append((byte >> k) & 1)
    if len(bits) < 4:
        return None
    mode = int("".join(str(b) for b in bits[:4]), 2)
    pos = 4
    if mode == 0b0100:                       # octet
        if len(bits) < pos + 8:
            return None
        length = int("".join(str(b) for b in bits[pos:pos + 8]), 2)
        pos += 8
    elif mode == 0:                          # terminateur : vide
        return ""
    else:
        return None                          # autres modes non générés par nous
    if len(bits) < pos + length * 8:
        return None
    payload = bytearray()
    for i in range(length):
        chunk = bits[pos + i * 8: pos + (i + 1) * 8]
        payload.append(int("".join(str(b) for b in chunk), 2))
    return payload.decode("utf-8", "replace")


def decode_matrix(matrix: list[list[bool]]) -> str | None:
    """Décode une matrice de modules carrée (sans marge blanche)."""
    n = len(matrix)
    if n < 21 or (n - 17) % 4:
        return None
    version = (n - 17) // 4
    if version not in BLOCKS:
        return None
    fmt = decode_format(_read_format(matrix))
    if fmt is None:
        return None
    level, mask = fmt
    if level not in BLOCKS[version]:
        # Niveau Q ou H : nous ne générons jamais ces codes, et nos tables de
        # blocs ne les couvrent pas. Mieux vaut renoncer proprement que lever.
        return None
    codewords = _read_codewords(matrix, version, mask)
    data = _deinterleave(codewords, version, level)
    if data is None:
        return None
    return _parse_payload(data)


# ─────────────────────────────────────────── image : PNG → luminance

def png_to_luminance(raw: bytes) -> list[list[int]] | None:
    """Décode un PNG 8 bits (niveaux de gris, RGB, RGBA) en luminance 0-255."""
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    pos = 8
    width = height = 0
    idat = bytearray()
    bit_depth = color_type = interlace = None
    palette = None
    while pos < len(raw):
        if pos + 8 > len(raw):
            break
        length = struct.unpack(">I", raw[pos:pos + 4])[0]
        ctype = raw[pos + 4:pos + 8]
        data = raw[pos + 8:pos + 8 + length]
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _c, _f, interlace = struct.unpack(
                ">IIBBBBB", data[:13])
            if bit_depth != 8 or interlace != 0:
                return None
            if color_type not in (0, 2, 3, 6):
                return None
        elif ctype == b"PLTE":
            palette = data
        elif ctype == b"IDAT":
            idat += data
        elif ctype == b"IEND":
            break
        pos += 12 + length
    if not width or not height:
        return None
    channels = {0: 1, 2: 3, 3: 1, 6: 4}[color_type]
    try:
        pixels = zlib.decompress(bytes(idat))
    except Exception:
        return None
    stride = width * channels if color_type != 3 else width
    prev = bytearray(stride)
    out: list[list[int]] = []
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
        for i in range(stride):
            a = line[i - channels] if (i >= channels and color_type != 3) else 0
            b = prev[i]
            c = prev[i - channels] if (i >= channels and color_type != 3) else 0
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
        row: list[int] = []
        if color_type == 0:
            row = list(line)
        elif color_type == 3:
            for v in line:
                if palette and v * 3 + 2 < len(palette):
                    r, g, bl = palette[v * 3], palette[v * 3 + 1], palette[v * 3 + 2]
                    row.append((r * 299 + g * 587 + bl * 114) // 1000)
                else:
                    row.append(v)
        else:
            for x in range(width):
                px = line[x * channels: x * channels + channels]
                row.append((px[0] * 299 + px[1] * 587 + px[2] * 114) // 1000)
        out.append(row)
    return out or None


def otsu_threshold(lum: list[list[int]]) -> int:
    """Seuil de binarisation automatique (méthode d'Otsu).

    Un seuil fixe échoue sur les scans : une photocopie pâle et un scan net
    n'ont pas la même répartition de niveaux de gris.

    Attention au dépassement : `w_b * w_f * (m_b - m_f)**2` peut atteindre
    10^11 en virgule flottante et fausser la comparaison. On normalise les
    poids avant le calcul.
    """
    hist = [0] * 256
    for row in lum:
        for v in row:
            hist[v] += 1
    total = sum(hist)
    if not total:
        return 128
    sum_all = sum(i * hist[i] for i in range(256))
    sum_b = 0
    w_b = 0
    best, best_var = 128, -1.0
    for t in range(256):
        w_b += hist[t]
        if w_b == 0:
            continue
        w_f = total - w_b
        if w_f == 0:
            break
        sum_b += t * hist[t]
        m_b = sum_b / w_b
        m_f = (sum_all - sum_b) / w_f
        p_b = w_b / total
        p_f = w_f / total
        var = p_b * p_f * (m_b - m_f) ** 2
        if var > best_var:
            best_var, best = var, t
    # Otsu renvoie le dernier niveau CLASSE COMME SOMBRE. Avec une image
    # purement bimodale (0 et 255), ce niveau vaut 0 : tout serait alors
    # classé « clair » (v < 0 est toujours faux). Le seuil de séparation est
    # le suivant.
    return min(best + 1, 255)


def binarize(lum: list[list[int]], threshold: int | None = None) -> list[list[bool]]:
    t = otsu_threshold(lum) if threshold is None else threshold
    return [[v < t for v in row] for row in lum]


# ─────────────────────────────────────────── détection dans une image

def _run_lengths(bits: list[bool]) -> list[int]:
    """Longueurs des séquences alternées, en partant du premier module."""
    if not bits:
        return []
    runs = [1]
    for i in range(1, len(bits)):
        if bits[i] == bits[i - 1]:
            runs[-1] += 1
        else:
            runs.append(1)
    return runs


def _finder_ratio_ok(run: list[int]) -> bool:
    """Le motif 1:1:3:1:1 est-il respecté (avec tolérance de scan) ?

    `run` contient cinq longueurs alternées SOMBRE/CLAIR/…/SOMBRE, la
    troisième (le carré central du motif de repérage) valant trois modules.
    """
    if len(run) != 5:
        return False
    total = sum(run)
    if total < 7:
        return False
    module = total / 7.0
    if module < 1:
        return False
    for i, length in enumerate(run):
        expected = 3 if i == 2 else 1
        tol = module * (1.2 if expected == 3 else 0.9)
        if abs(length - module * expected) > tol:
            return False
    return True


FINDER_RATIO = [1, 1, 3, 1, 1]


def _candidate_centers(bits: list[list[bool]]) -> list[tuple[float, float, float]]:
    """Détecte les motifs 1:1:3:1:1 sur les lignes, puis confirme verticalement.

    Approche classique (ZXing) : cinq séquences alternées aux bonnes
    proportions sur une ligne donnent un centre horizontal ; on vérifie la
    même proportion sur la colonne correspondante pour obtenir le centre
    vertical et l'échelle du module.

    Le centre du motif est au milieu du carré central, c'est-à-dire après
    « 1 module + 1 module + 1,5 module » = 3,5 modules depuis le début de la
    séquence.
    """
    height = len(bits)
    width = len(bits[0]) if height else 0
    found: list[tuple[float, float, float]] = []
    for y in range(height):
        row = bits[y]
        runs = _run_lengths(row)
        if len(runs) < 5:
            continue
        # on ne teste que les fenêtres commençant par un module sombre
        idx = 0
        for i in range(len(runs) - 4):
            # parité : le premier module de la ligne peut être sombre ou clair
            # la fenêtre doit commencer sur un module SOMBRE (le bord du repère)
            if not row[sum(runs[:i])]:
                continue
            seg = runs[i:i + 5]
            if not _finder_ratio_ok(seg):
                continue
            start = sum(runs[:i])
            module = sum(seg) / 7.0
            center_x = start + module * 3.5
            col_idx = int(round(center_x))
            if not (0 <= col_idx < width):
                continue
            col = [bits[r][col_idx] for r in range(height)]
            col_runs = _run_lengths(col)
            # On parcourt la colonne et on retient la fenêtre de cinq
            # séquences dont les bornes encadrent réellement y. Comparer à une
            # somme glissante depuis 0 sans tenir compte de la parité décale
            # tout et fait échouer la confirmation sur toutes les lignes.
            acc = 0
            for j in range(len(col_runs) - 4):
                block = sum(col_runs[j:j + 5])
                if acc <= y < acc + block and _finder_ratio_ok(col_runs[j:j + 5]):
                    center_y = acc + (block / 7.0) * 3.5
                    found.append((center_x, center_y, block / 7.0))
                    break
                acc += col_runs[j]
    return found


def _cluster(points: list[tuple[float, float, float]],
             tol: float = None) -> list[tuple[float, float, float]]:
    """Regroupe les centres proches (un repère produjt des dizaines de détections)."""
    clusters: list[list[tuple[float, float, float]]] = []
    for pt in points:
        placed = False
        for c in clusters:
            cx = sum(p[0] for p in c) / len(c)
            cy = sum(p[1] for p in c) / len(c)
            r = sum(p[2] for p in c) / len(c)
            if (abs(pt[0] - cx) < max(r * 2, 8) and abs(pt[1] - cy) < max(r * 2, 8)):
                c.append(pt)
                placed = True
                break
        if not placed:
            clusters.append([pt])
    out = []
    for c in clusters:
        if len(c) < 3:
            continue
        out.append((sum(p[0] for p in c) / len(c),
                    sum(p[1] for p in c) / len(c),
                    sum(p[2] for p in c) / len(c)))
    return out


def _order_corners(corners: list[tuple[float, float]]):
    """Identifie (haut-gauche, haut-droit, bas-gauche) parmi trois points.

    Le sommet de l'angle droit est le coin haut-gauche. On le trouve en
    cherchant le point dont les deux distances aux autres sont égales (le
    triangle formé par trois repères de QR est isocèle rectangle).

    Ensuite, l'orientation est déterminée par le signe du produit vectoriel :
    dans un repère écran (y vers le BAS), (tr - tl) × (bl - tl) doit être
    POSITIF. Se tromper de signe échange haut-droit et bas-gauche, ce qui
    fait tourner la grille échantillonnée de 90° — le format devient alors
    illisible et l'on croit à un bug d'échantillonnage.
    """
    import math
    best = None
    for i in range(3):
        a, b, c = corners[i], corners[(i + 1) % 3], corners[(i + 2) % 3]
        d1 = math.hypot(a[0] - b[0], a[1] - b[1])
        d2 = math.hypot(a[0] - c[0], a[1] - c[1])
        if best is None or abs(d1 - d2) < best[0]:
            best = (abs(d1 - d2), a, b, c)
    _, tl, p1, p2 = best
    # produit vectoriel en repère écran (y vers le bas)
    cross = (p1[0] - tl[0]) * (p2[1] - tl[1]) - (p1[1] - tl[1]) * (p2[0] - tl[0])
    if cross > 0:
        tr, bl = p1, p2
    else:
        tr, bl = p2, p1
    return tl, tr, bl


def _filter_three(centers: list[tuple[float, float, float]]):
    """Retient le triplet de repères le plus crédible.

    Les faux positifs sont fréquents (un texte dense produit des séquences
    1:1:3:1:1). On exige : trois modules d'échelle voisine, un triangle
    approximativement rectangle isocèle, et des côtés dans un rapport
    raisonnable. C'est ce filtrage, et non la taille estimée, qui rend
    l'échantillonnage exact.
    """
    import itertools
    import math
    best = None
    for trio in itertools.combinations(centers, 3):
        modules = [c[2] for c in trio]
        m_moy = sum(modules) / 3
        if m_moy < 0.8:
            continue
        # échelles cohérentes
        if max(abs(m - m_moy) for m in modules) > m_moy * 0.35:
            continue
        tl, tr, bl = _order_corners([(c[0], c[1]) for c in trio])
        v1 = (tr[0] - tl[0], tr[1] - tl[1])
        v2 = (bl[0] - tl[0], bl[1] - tl[1])
        l1 = math.hypot(*v1)
        l2 = math.hypot(*v2)
        if l1 < 10 or l2 < 10:
            continue
        # côtés comparables
        if not (0.6 < l1 / l2 < 1.7):
            continue
        # angle droit approximatif
        cos = (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2)
        if abs(cos) > 0.25:
            continue
        # nombre de modules cohérent sur les deux côtés
        n1 = l1 / m_moy
        n2 = l2 / m_moy
        if abs(n1 - n2) > 3:
            continue
        # score : petits écarts d'échelle, d'angle et de longueur
        score = (max(abs(m - m_moy) for m in modules) / m_moy
                 + abs(cos) + abs(n1 - n2) / max(n1, 1))
        if best is None or score < best[0]:
            best = (score, tl, tr, bl, m_moy)
    return best


def _unproject(tl, tr, bl, size: int):
    """Échantillonne la grille à partir des TROIS CENTRES de repère.

    Géométrie : dans une matrice de `size` modules, le centre du repère
    haut-gauche est en (3.5, 3.5) modules, celui du haut-droit en
    (size-3.5, 3.5), celui du bas-gauche en (3.5, size-3.5). On en déduit
    directement les deux vecteurs de base de la grille, sans avoir à estimer
    un décalage de bord — source d'erreurs d'un demi-module.
    """
    ax = ((tr[0] - tl[0]) / (size - 7.0), (tr[1] - tl[1]) / (size - 7.0))
    ay = ((bl[0] - tl[0]) / (size - 7.0), (bl[1] - tl[1]) / (size - 7.0))
    ox = tl[0] - 3.5 * ax[0] - 3.5 * ay[0]
    oy = tl[1] - 3.5 * ax[1] - 3.5 * ay[1]
    return ox, oy, ax, ay


def _sample_grid(bits, origin, ax, ay, size: int) -> list[list[bool]]:
    height, width = len(bits), len(bits[0])
    ox, oy = origin
    grid = []
    for r in range(size):
        row = []
        for c in range(size):
            x = ox + ax[0] * (c + 0.5) + ay[0] * (r + 0.5)
            y = oy + ax[1] * (c + 0.5) + ay[1] * (r + 0.5)
            xi, yi = int(round(x)), int(round(y))
            row.append(bits[yi][xi] if (0 <= yi < height and 0 <= xi < width) else False)
        grid.append(row)
    return grid


def decode_image(lum: list[list[int]], threshold: int | None = None) -> str | None:
    """Chaîne complète : luminance → binarisation → détection → décodage."""
    bits = binarize(lum, threshold)
    centers = _cluster(_candidate_centers(bits))
    if len(centers) < 3:
        return None
    best = _filter_three(centers)
    if best is None:
        return None
    _, tl, tr, bl, module = best
    largeur = ((tr[0] - tl[0]) ** 2 + (tr[1] - tl[1]) ** 2) ** 0.5
    hauteur = ((bl[0] - tl[0]) ** 2 + (bl[1] - tl[1]) ** 2) ** 0.5

    # On essaie les tailles légales voisines : l'échelle vaut (size-7) modules
    # entre deux centres, mais l'arrondi peut basculer d'une version.
    candidats = set()
    n_mod = (largeur / module + hauteur / module) / 2 + 7
    for delta in (-4, 0, 4):
        k = max(0, round((n_mod + delta - 21) / 4))
        candidats.add(21 + 4 * k)
    # et les tailles déduites directement de chaque côté
    for cote in (largeur, hauteur):
        k = max(0, round((cote / module + 7 - 21) / 4))
        candidats.add(21 + 4 * k)

    for size in sorted(candidats):
        if size not in {17 + 4 * v for v in BLOCKS}:
            continue
        ox, oy, ax, ay = _unproject(tl, tr, bl, size)
        grid = _sample_grid(bits, (ox, oy), ax, ay, size)
        res = decode_matrix(grid)
        if res is not None:
            return res
    return None


def decode_png(raw: bytes) -> str | None:
    lum = png_to_luminance(raw)
    if lum is None:
        return None
    return decode_image(lum)
