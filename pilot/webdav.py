#!/usr/bin/env python3
"""
WebDAV minimal + dossier surveillé — remplacer « un onglet de plus » par un
lecteur réseau.

Le constat de terrain : si l'agent doit ouvrir un navigateur, se connecter et
chercher un dossier, l'outil devient un silo. La GED doit apparaître là où le
travail se fait — un lecteur Z: dans l'Explorateur Windows, un dossier dans le
Finder, un « scan vers dossier partagé » sur la photocopieuse.

Ce module implémente la part de WebDAV réellement utile à cet usage :

  PROPFIND  lister un dossier / lire les propriétés
  GET       télécharger
  PUT       déposer  ← la fonction décisive : Ctrl+S depuis Word
  MKCOL     créer un dossier
  DELETE    supprimer
  MOVE      renommer / ranger
  HEAD      existence

et un **dossier surveillé** (hot folder) : tout fichier déposé sur le disque
par un scanner est ingéré automatiquement.

DEUX GARDE-FOUS INDISPENSABLES, que l'on oublie systématiquement :

1. Les fichiers verrouillés Office (`~WRL0003.tmp`, `.~lock.odt#`) ne doivent
   PAS être ingérés — sinon chaque ouverture de document crée une version
   fantôme et la GED se remplit de bruit.

2. Un fichier encore en cours d'écriture ne doit pas être ingéré. On attend
   que sa taille et sa date de modification soient stables (âge + stabilité).
   Sans cela, on archive des fichiers tronqués.

Aucune dépendance : `xml.dom.minidom` pour les requêtes XML, `hashlib` pour
les empreintes.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
import xml.dom.minidom
from datetime import datetime, timezone

# Fichiers à ignorer : verrous et temporaires des suites bureautiques.
IGNORE_PATTERNS = [
    re.compile(r"^~\$"),             # Word / Excel : ~$document.docx
    re.compile(r"^\.~lock\."),       # LibreOffice : .~lock.fichier.odt#
    re.compile(r"^~\$?WRL\d+\.tmp$"),  # Word : ~WRL0003.tmp
    re.compile(r"\.tmp$", re.I),
    re.compile(r"^\._"),             # métadonnées macOS
    re.compile(r"^\.DS_Store$"),
    re.compile(r"^Thumbs\.db$", re.I),
    re.compile(r"\.part$|\.crdownload$|\.download$", re.I),  # téléchargements partiels
    re.compile(r"^\."),              # fichiers cachés en général
]


def should_ignore(filename: str) -> bool:
    """Vrai si le fichier est un verrou, un temporaire ou une métadonnée."""
    name = os.path.basename(filename)
    return any(p.search(name) for p in IGNORE_PATTERNS)


def is_stable(path: str, min_age: float = 1.0, checks: int = 2,
              interval: float = 0.25) -> bool:
    """Le fichier a-t-il fini d'être écrit ?

    On exige deux lectures identiques (taille + date) espacées, ET un âge
    minimal. Sans le second point, un gros fichier dont l'écriture est lente
    mais régulière passerait pour stable entre deux lectures rapprochées.
    """
    try:
        st1 = os.stat(path)
    except FileNotFoundError:
        return False
    if time.time() - st1.st_mtime < min_age:
        return False
    for _ in range(checks - 1):
        time.sleep(interval)
        try:
            st2 = os.stat(path)
        except FileNotFoundError:
            return False
        if (st2.st_size, st2.st_mtime) != (st1.st_size, st1.st_mtime):
            return False
        st1 = st2
    return True


# ─────────────────────────────────────────────────── noms & chemins

def safe_url_path(path: str) -> list[str]:
    """Décode et assainit un chemin WebDAV en segments sûrs.

    Refuse toute tentative de remontée (`..`) : sans ce filtre, un client
    peut lire ou écrire hors de l'arborescence prévue.
    """
    path = path.split("?", 1)[0]
    parts = []
    for raw in path.strip("/").split("/"):
        if not raw:
            continue
        seg = _pct_decode(raw)
        if seg in (".", "..") or "\x00" in seg or "/" in seg:
            raise ValueError("chemin invalide")
        parts.append(seg)
    return parts


def _pct_decode(text: str) -> str:
    out = bytearray()
    i = 0
    while i < len(text):
        if text[i] == "%" and i + 2 < len(text) + 1:
            try:
                out.append(int(text[i + 1:i + 3], 16))
                i += 3
                continue
            except ValueError:
                pass
        out += text[i].encode("utf-8")
        i += 1
    return out.decode("utf-8", "replace")


def xml_escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def http_date(ts: float | None = None) -> str:
    ts = time.time() if ts is None else ts
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")


def mime_type(filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    return {
        ".pdf": "application/pdf", ".doc": "application/msword",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xls": "application/vnd.ms-excel",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".odt": "application/vnd.oasis.opendocument.text",
        ".txt": "text/plain; charset=utf-8",
        ".csv": "text/csv; charset=utf-8",
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".tif": "image/tiff", ".tiff": "image/tiff",
        ".zip": "application/zip", ".eml": "message/rfc822",
    }.get(ext, "application/octet-stream")


# ─────────────────────────────────────────────────── requête PROPFIND

_DEPTH_RE = re.compile(r"<[^>]*:?depth>\s*([^<\s]+)\s*<", re.I)


def parse_propfind(body: bytes, default_depth: str = "1") -> tuple[str, list[str]]:
    """Renvoie (profondeur, noms de propriétés demandées).

    On ne construit PAS de DOM complet : on ne cherche que ce qui nous sert.
    Un client peut envoyer plusieurs kilo-octets de XML, inutile de le charger.
    """
    text = (body or b"").decode("utf-8", "replace")
    depth = default_depth
    m = re.search(r'<D?:depth>([^<]+)</D?:depth>', text, re.I)
    if m:
        depth = m.group(1).strip().lower()
    props = re.findall(r"<([A-Za-z]+):([A-Za-z][\w-]*)\s*/>", text)
    wanted = [f"{ns}:{name}" for ns, name in props
              if (ns, name) not in (("D", "prop"), ("d", "prop"))]
    return depth, wanted


# ─────────────────────────────────────────────────── réponse

DAV_NS = "DAV:"


def multistatus_xml(entries: list[dict]) -> bytes:
    """Construit une réponse 207 Multi-Status.

    Chaque entrée : {href, is_dir, size, mtime, content_type, display_name}
    """
    buf = ['<?xml version="1.0" encoding="utf-8"?>',
           '<D:multistatus xmlns:D="DAV:">']
    for e in entries:
        buf.append("<D:response>")
        buf.append(f"<D:href>{xml_escape(e['href'])}</D:href>")
        buf.append("<D:propstat><D:prop>")
        if e.get("display_name") is not None:
            buf.append(f"<D:displayname>{xml_escape(e['display_name'])}</D:displayname>")
        if e["is_dir"]:
            buf.append("<D:resourcetype><D:collection/></D:resourcetype>")
        else:
            buf.append("<D:resourcetype/>")
            buf.append(f"<D:getcontentlength>{e.get('size', 0)}</D:getcontentlength>")
            buf.append(f"<D:getcontenttype>{xml_escape(e.get('content_type', 'application/octet-stream'))}"
                       "</D:getcontenttype>")
            buf.append("<D:getetag>\"%s\"</D:getetag>" % xml_escape(e.get("etag", "")))
        buf.append(f"<D:getlastmodified>{http_date(e.get('mtime'))}</D:getlastmodified>")
        buf.append("<D:supportedlock><D:lockentry><D:lockscope><D:exclusive/></D:lockscope>"
                   "<D:locktype><D:write/></D:locktype></D:lockentry></D:supportedlock>")
        buf.append("</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat>")
        buf.append("</D:response>")
    buf.append("</D:multistatus>")
    return "".join(buf).encode("utf-8")


# ─────────────────────────────────────────────────── dossier surveillé

class HotFolder(threading.Thread):
    """Surveille un dossier et ingère les fichiers qui s'y déposent.

    Chaque fichier ingéré est déplacé vers un sous-dossier `_traite/` afin de
    ne jamais être traité deux fois, et de garder une trace de ce qui est
    arrivé. Les erreurs vont dans `_echec/` avec un fichier `.erreur` à côté :
    un scanner ne doit jamais « perdre » silencieusement un document.
    """

    def __init__(self, path: str, ingest_fn, interval: float = 2.0,
                 min_age: float = 2.0, on_event=None):
        super().__init__(daemon=True)
        self.path = path
        self.ingest = ingest_fn          # fn(filename, data, source) -> dict
        self.interval = interval
        self.min_age = min_age
        self.on_event = on_event
        self._stop = threading.Event()
        self.processed = 0
        self.failed = 0
        self.skipped = 0
        self.last_error: str | None = None
        self._seen: dict[str, float] = {}

    def stop(self):
        self._stop.set()

    def run(self):
        os.makedirs(self.path, exist_ok=True)
        os.makedirs(os.path.join(self.path, "_traite"), exist_ok=True)
        os.makedirs(os.path.join(self.path, "_echec"), exist_ok=True)
        while not self._stop.is_set():
            try:
                self._scan_once()
            except Exception as exc:      # le veilleur ne doit jamais mourir
                self.last_error = str(exc)
            self._stop.wait(self.interval)

    def _scan_once(self):
        for name in sorted(os.listdir(self.path)):
            if name in ("_traite", "_echec"):
                continue
            full = os.path.join(self.path, name)
            if not os.path.isfile(full):
                continue
            if should_ignore(name):
                continue
            if not is_stable(full, min_age=self.min_age):
                continue
            try:
                with open(full, "rb") as fh:
                    data = fh.read()
                if not data:
                    continue
                result = self.ingest(name, data, "hotfolder")
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                os.replace(full, os.path.join(self.path, "_traite", f"{stamp}_{name}"))
                self.processed += 1
                if self.on_event:
                    self.on_event("ingere", name, result)
            except Exception as exc:
                self.failed += 1
                self.last_error = f"{name}: {exc}"
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                try:
                    os.replace(full, os.path.join(self.path, "_echec", f"{stamp}_{name}"))
                    with open(os.path.join(self.path, "_echec", f"{stamp}_{name}.erreur"),
                              "w", encoding="utf-8") as fh:
                        fh.write(str(exc))
                except OSError:
                    pass
                if self.on_event:
                    self.on_event("echec", name, {"erreur": str(exc)})

    def status(self) -> dict:
        return {
            "actif": not self._stop.is_set(),
            "chemin": self.path,
            "traites": self.processed,
            "echecs": self.failed,
            "derniere_erreur": self.last_error,
        }


# ─────────────────────────────────────────────────── verrous Office

class LockGuard:
    """Empêche l'ingestion des fichiers verrouillés par une suite bureautique.

    Complète `should_ignore` : un fichier `.docx` ouvert dans Word n'est pas
    un temporaire, mais il est accompagné d'un `~$...docx`. En pratique on
    s'appuie surtout sur la stabilité de taille/date ; cette classe garde la
    trace des noms vus avec un verrou pour pouvoir les écarter explicitement.
    """

    def __init__(self):
        self._locked: dict[str, float] = {}
        self._mu = threading.Lock()

    def note(self, filename: str):
        with self._mu:
            self._locked[filename] = time.time()

    def is_locked(self, filename: str, ttl: float = 300.0) -> bool:
        with self._mu:
            ts = self._locked.get(filename)
            if ts is None:
                return False
            if time.time() - ts > ttl:
                del self._locked[filename]
                return False
            return True
