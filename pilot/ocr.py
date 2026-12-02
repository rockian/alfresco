#!/usr/bin/env python3
"""OCR différé : le texte des scans entre dans la recherche.

Le problème, tel qu'il se pose dans un bureau d'ordre gabonais : la moitié
des pièces arrive en **scan** — un courrier tamponné, une facture photographiée
au téléphone, une liasse passée au photocopieur. Sans OCR, ces fichiers sont
des images : la recherche ne les trouve pas, et l'agent fouille les dossiers à
la main, ce qui est exactement le travail que la GED devait supprimer.

Trois principes, tirés des échecs documentés du pilote :

1. **Le dépôt ne doit jamais attendre.** L'OCR d'une page A4 prend 1 à 3
   secondes ; trente pages d'une liasse, une minute. Un agent sur une liaison
   3G n'attend pas ça. Le texte est donc extrait par un **travailleur
   séparé**, qui rattrape les pièces en attente pendant la nuit.

2. **Le natif d'abord, l'OCR ensuite.** Un PDF sorti de Word contient déjà son
   texte : le passer à l'OCR est plus lent *et* moins fidèle. On lit donc la
   couche texte du PDF ; on ne fait appel au moteur que si elle est vide —
   c'est le cas d'un scan, dont le PDF n'est qu'une enveloppe d'image.

3. **Rien ne casse quand le moteur manque.** Tesseract est un paquet système
   qu'un déploiement peut ne pas avoir. Le module fonctionne sans lui : il
   extrait la couche texte, marque le reste « à océriser », et le dit. Un scan
   non lu vaut mieux qu'un service en panne.

Ce que ce module ne fait pas : ni redressement de perspective, ni détection de
langue, ni reconnaissance d'écriture manuscrite. L'OCR de Tesseract vaut ce
qu'il vaut sur du texte imprimé ; sur une écriture manuscrite, il ne faut rien
en attendre.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import zlib

# ─────────────────────────────────────────── lecture d'un PDF

def _flux_pdf(raw: bytes) -> list[bytes]:
    """Décompresse les flux d'un PDF (zlib), sans bibliothèque externe.

    On ne prétend pas écrire un lecteur PDF : on récupère les flux
    compressés, qui contiennent le texte et les images. C'est suffisant pour
    savoir si la couche texte existe, et pour en extraire les chaînes.
    """
    flux = []
    for m in re.finditer(rb"stream\r?\n", raw):
        fin = raw.find(b"endstream", m.end())
        if fin < 0:
            continue
        bloc = raw[m.end():fin]
        try:
            flux.append(zlib.decompress(bloc))
        except zlib.error:
            flux.append(bloc)          # flux non compressé : on le garde tel quel
    return flux


# Les chaînes du PDF sont échappées : \( \) \\ et \ddd (octal).
_ECHAPPE = re.compile(rb"\\([nrtbf()\\]|[0-7]{1,3})")
_ECHAPPES = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b",
             b"f": b"\f", b"(": b"(", b")": b")", b"\\": b"\\"}


def _desEchapper(s: bytes) -> bytes:
    def rempl(m):
        g = m.group(1)
        if g in _ECHAPPES:
            return _ECHAPPES[g]
        return bytes([int(g, 8) & 0xFF])
    return _ECHAPPE.sub(rempl, s)


def _texte_d_un_flux(flux: bytes) -> str:
    """Extrait les chaînes affichées par les opérateurs Tj et TJ."""
    morceaux = []
    # (chaîne) Tj   et   [ (a) -250 (b) ] TJ
    for m in re.finditer(rb"\(((?:[^()\\]|\\.)*)\)\s*(?:Tj|TJ|')", flux):
        morceaux.append(_desEchapper(m.group(1)))
    # les tableaux TJ : les fragments sont jointspar le même balayage
    for m in re.finditer(rb"\[(.*?)\]\s*TJ", flux, re.S):
        for f in re.finditer(rb"\(((?:[^()\\]|\\.)*)\)", m.group(1)):
            morceaux.append(_desEchapper(f.group(1)))
    if not morceaux:
        return ""
    try:
        return b" ".join(morceaux).decode("cp1252", errors="replace")
    except Exception:
        return b" ".join(morceaux).decode("latin-1", errors="replace")


def texte_du_pdf(raw: bytes) -> str:
    """Le texte déjà présent dans un PDF. Vide pour un scan (image seule)."""
    if not raw.startswith(b"%PDF"):
        return ""
    morceaux = []
    for flux in _flux_pdf(raw):
        t = _texte_d_un_flux(flux)
        if t.strip():
            morceaux.append(t)
    # un PDF ancien peut avoir du texte non compressé
    if not morceaux:
        t = _texte_d_un_flux(raw)
        if t.strip():
            morceaux.append(t)
    return _nettoyer(" ".join(morceaux))


def _nettoyer(t: str) -> str:
    t = t.replace("\x00", " ")
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


# ─────────────────────────────────────────── le moteur Tesseract

def moteur() -> str | None:
    """Chemin de Tesseract, ou None. On ne suppose pas qu'il est installé.

    `KELI_TESSERACT` permet de pointer un binaire non standard (poste Windows,
    paquet installé ailleurs) ; sinon on cherche dans le PATH.
    """
    force = os.environ.get("KELI_TESSERACT")
    if force:
        return force if os.path.isfile(force) and os.access(force, os.X_OK) else None
    return shutil.which("tesseract")


def langues() -> str:
    """Langues demandées au moteur. `fra+eng` par défaut.

    Le français d'abord : les pièces sont en français, et l'anglais ne sert
    que de secours pour les mots techniques (SAP, agrément, etc. sont
    identiques). Une langue absente du système fait échouer l'appel, d'où le
    repli progressif.
    """
    return os.environ.get("KELI_OCR_LANGUES", "fra+eng")


def ocr_image(donnees: bytes, delai: int = 120) -> str:
    """OCRéise une image (PNG, JPEG, TIFF) et renvoie le texte reconnu.

    L'appel se fait par sous-processus, avec un délai : un moteur qui se
    bloque sur une image corrompue ne doit pas immobiliser le travailleur.
    Aucune exception ne remonte — un document illisible reste un document
    sans texte, il ne doit pas faire échouer la passe entière.
    """
    exe = moteur()
    if not exe or not donnees:
        return ""
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as f:
            f.write(donnees)
            tmp = f.name
        for langues_essai in (langues(), "fra", "eng", ""):
            args = [exe, tmp, "stdout"]
            if langues_essai:
                args += ["-l", langues_essai]
            try:
                r = subprocess.run(args, capture_output=True, timeout=delai,
                                   check=False)
            except (OSError, subprocess.TimeoutExpired):
                return ""
            if r.returncode == 0:
                return _nettoyer(r.stdout.decode("utf-8", errors="replace"))
            # code non nul : langue absente, image non reconnue… on essaie
            # la langue suivante, puis on renonce
        return ""
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


# ─────────────────────────────────────────── décision

EXTENSIONS_IMAGE = (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp")
EXTENSIONS_TEXTE = (".txt", ".csv", ".md", ".log", ".xml", ".json")


def nature(filename: str, raw: bytes) -> str:
    """« texte », « pdf_texte », « image », « pdf_scan » ou « inconnu ».

    C'est la décision que le travailleur prend avant de dépenser du temps :
    inutile d'OCRéiser un PDF qui contient déjà son texte, inutile de lire un
    .docx comme une image.
    """
    bas = (filename or "").lower()
    if raw.startswith(b"%PDF") or bas.endswith(".pdf"):
        return "pdf_texte" if texte_du_pdf(raw) else "pdf_scan"
    if bas.endswith(EXTENSIONS_IMAGE):
        return "image"
    if bas.endswith(EXTENSIONS_TEXTE):
        return "texte"
    # un fichier sans extension mais qui ressemble à du texte
    echantillon = raw[:4000]
    if echantillon and sum(32 <= b < 127 or b in (9, 10, 13) for b in echantillon) > 0.9 * len(echantillon):
        return "texte"
    return "inconnu"


def texte_de(raw: bytes, filename: str) -> tuple[str, str]:
    """Texte exploitable d'un fichier, et la voie empruntée.

    Renvoie (texte, voie). `voie` vaut :
      - « natif »   : texte lu dans le fichier lui-même (aucun OCR) ;
      - « ocr »     : texte reconnu par le moteur ;
      - « a_ocr »   : aucune couche texte, et pas de moteur — à repasser ;
      - « vide »    : rien d'exploitable (image illisible, format binaire).
    """
    n = nature(filename, raw)
    if n == "texte":
        return _nettoyer(raw.decode("utf-8", errors="replace"))[:200_000], "natif"
    if n == "pdf_texte":
        return texte_du_pdf(raw)[:200_000], "natif"
    if n in ("image", "pdf_scan"):
        if not moteur():
            return "", "a_ocr"
        if n == "pdf_scan":
            # Tesseract sait lire un PDF directement (il rend du PDF cherchable) ;
            # pour la recherche, on lui demande la sortie texte.
            texte = _ocr_pdf(raw)
        else:
            texte = ocr_image(raw)
        return (texte[:200_000], "ocr") if texte.strip() else ("", "vide")
    return "", "vide"


def _ocr_pdf(raw: bytes) -> str:
    """OCR d'un PDF scanner, page par page, si le moteur sait le lire.

    Tesseract lit le PDF quand il est compilé avec Leptonica et que le PDF
    contient des images lisibles. On tente l'appel direct ; en cas d'échec on
    renvoie une chaîne vide, sans exception.
    """
    exe = moteur()
    if not exe or not raw.startswith(b"%PDF"):
        return ""
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(raw)
            tmp = f.name
        args = [exe, tmp, "stdout", "--psm", "1"]
        if langues():
            args += ["-l", langues()]
        r = subprocess.run(args, capture_output=True, timeout=180, check=False)
        return _nettoyer(r.stdout.decode("utf-8", errors="replace")) if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


# ─────────────────────────────────────────── la file de travail

# États d'un document dans la file.
A_TRAITER = "a_traiter"     # jamais passé au travailleur
EN_COURS = "en_cours"       # pris par un travailleur (verrou)
FAIT = "fait"               # texte extrait (ou définitivement vide)
ECHEC = "echec"             # le moteur a refusé ; on réessaiera
SANS_MOTEUR = "sans_moteur" # image nue, aucun moteur installé


def _maintenant() -> str:
    import time as _t
    return _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime())


def passer(conn, limite: int = 20, acteur: str = "travailleur-ocr",
           delai: int = 120) -> dict:
    """Traite jusqu'à `limite` documents en attente. Renvoie le bilan.

    Le travailleur prend les documents **un par un**, marque chacun « en
    cours » avant de le traiter : deux instances lancées par erreur ne se
    marchent pas dessus, et un arrêt brutal laisse une trace plutôt qu'un
    document silencieusement perdu.

    Le texte trouvé est écrit dans `records.body`, donc dans l'index de
    recherche — les déclencheurs FTS s'en chargent.
    """
    bilan = {"traites": 0, "lus": 0, "vides": 0, "sans_moteur": 0,
             "echecs": 0, "voies": {}, "detail": []}
    rows = conn.execute(
        """SELECT r.id, r.filename, r.title, b.data
           FROM records r LEFT JOIN blobs b ON b.record_id = r.id
           WHERE r.deleted = 0
             AND (r.ocr_etat IS NULL OR r.ocr_etat IN (?, ?))
             AND r.ocr_essais < 3
             -- un échec se retente après un jour ; le reste est pris
             -- tout de suite (un document frais ne doit pas attendre 24 h)
             AND (r.ocr_etat IS NULL OR r.ocr_etat != ?
                  OR r.ocr_le IS NULL
                  OR r.ocr_le < datetime('now', '-1 day'))
           ORDER BY r.id LIMIT ?""",
        (A_TRAITER, ECHEC, ECHEC, limite)).fetchall()
    for row in rows:
        rid = row["id"]
        # verrou optimiste : on ne prend que ce qui n'a pas bougé
        cur = conn.execute(
            "UPDATE records SET ocr_etat=? WHERE id=? AND (ocr_etat IS NULL OR ocr_etat IN (?,?))",
            (EN_COURS, rid, A_TRAITER, ECHEC))
        conn.commit()
        if cur.rowcount == 0:
            continue
        bilan["traites"] += 1
        if row["data"] is None:
            conn.execute("UPDATE records SET ocr_etat=?, ocr_le=?, ocr_voie='vide' WHERE id=?",
                         (FAIT, _maintenant(), rid))
            conn.commit()
            bilan["vides"] += 1
            continue
        try:
            texte, voie = texte_de(bytes(row["data"]), row["filename"] or "")
        except Exception as exc:          # un binaire bizarre ne doit rien casser
            conn.execute("""UPDATE records SET ocr_etat=?, ocr_le=?, ocr_essais=ocr_essais+1,
                            ocr_voie='erreur' WHERE id=?""",
                         (ECHEC, _maintenant(), rid))
            conn.commit()
            bilan["echecs"] += 1
            bilan["detail"].append({"id": rid, "erreur": str(exc)[:80]})
            continue
        bilan["voies"][voie] = bilan["voies"].get(voie, 0) + 1
        if voie == "a_ocr":
            # image nue sans moteur : on ne marque pas « fait », pour que
            # l'installation du moteur suffise à rattraper tout le stock
            conn.execute("UPDATE records SET ocr_etat=?, ocr_le=?, ocr_voie=? WHERE id=?",
                         (SANS_MOTEUR, _maintenant(), voie, rid))
            conn.commit()
            bilan["sans_moteur"] += 1
            continue
        conn.execute(
            """UPDATE records SET ocr_etat=?, ocr_le=?, ocr_voie=?,
                   body = CASE WHEN length(?) > length(coalesce(body,''))
                               THEN ? ELSE coalesce(body,'') END
               WHERE id=?""",
            (FAIT, _maintenant(), voie, texte, texte, rid))
        conn.commit()
        if texte.strip():
            bilan["lus"] += 1
        else:
            bilan["vides"] += 1
    return bilan


def en_attente(conn) -> dict:
    """Ce qui reste dans la file, par état. Alimente l'écran d'administration."""
    lignes = conn.execute(
        """SELECT coalesce(ocr_etat, ?) AS etat, COUNT(*) AS n
           FROM records WHERE deleted = 0 GROUP BY coalesce(ocr_etat, ?)""",
        (A_TRAITER, A_TRAITER)).fetchall()
    par_etat = {r["etat"]: r["n"] for r in lignes}
    return {
        "par_etat": par_etat,
        "a_traiter": par_etat.get(A_TRAITER, 0) + par_etat.get(ECHEC, 0),
        "sans_moteur": par_etat.get(SANS_MOTEUR, 0),
        "moteur": etat(),
    }


def etat() -> dict:
    """Ce que le travailleur peut faire sur cette installation."""
    exe = moteur()
    return {
        "moteur": exe or "",
        "disponible": bool(exe),
        "langues": langues() if exe else "",
        "pdf_natif": True,       # toujours : c'est notre propre lecture
    }
