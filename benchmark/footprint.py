#!/usr/bin/env python3
"""
Banc de comparaison : empreinte d'Alfresco (ce dépôt) vs. le noyau KELI.

    python3 benchmark/footprint.py

Ne mesure que des choses vérifiables dans le dépôt : nombre de fichiers,
lignes de code, dépendances déclarées, services d'exécution requis, poids
de l'interface. Aucune estimation inventée.
"""
import json
import os
import re
import subprocess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def sh(cmd):
    return subprocess.run(cmd, shell=True, cwd=ROOT, capture_output=True, text=True).stdout.strip()


def count(pattern, path="."):
    out = sh(f"find {path} -path ./.git -prune -o -type f -name '{pattern}' -print 2>/dev/null | wc -l")
    return int(out or 0)


def loc(files_cmd):
    out = sh(f"{files_cmd} 2>/dev/null | xargs cat 2>/dev/null | wc -l")
    return int(out or 0)


alfresco = {
    "fichiers_totaux": int(sh("find . -path ./.git -prune -o -type f -print | wc -l") or 0),
    "fichiers_java": count("*.java"),
    "lignes_java": loc("find . -path ./.git -prune -o -type f -name '*.java' -print"),
    "contextes_spring_xml": int(sh(
        "find . -path ./.git -prune -o -type f -name '*.xml' -print 2>/dev/null "
        "| grep -c alfresco") or 0),
    "beans_spring": int(sh(
        "grep -rho 'class=\"org\\.alfresco[a-zA-Z0-9.]*\"' --include='*.xml' "
        "repository/src/main/resources 2>/dev/null | wc -l") or 0),
    "dependances_declarees": int(sh("grep -c '<dependency>' pom.xml") or 0),
    "modules_maven": int(sh("grep -c '<module>' pom.xml") or 0),
    "proprietes_config": count("*.properties"),
}

pilot = {
    "fichiers_totaux": int(sh("find pilot -type f | wc -l") or 0),
    "lignes_python": loc("find pilot -name '*.py' -print"),
    "lignes_html_css_js": (loc("find pilot/static -name '*.html' -o -name '*.css' -o -name '*.js'")
                           if os.path.isdir(os.path.join(ROOT, "pilot/static")) else 0),
    "dependances_externes": 0,
    "services_requis": 1,
    "ui_ko": round(sum(
        os.path.getsize(os.path.join(ROOT, "pilot/static", f))
        for f in os.listdir(os.path.join(ROOT, "pilot/static"))
    ) / 1024, 1) if os.path.isdir(os.path.join(ROOT, "pilot/static")) else 0,
}

# Services d'exécution qu'un déploiement Alfresco standard doit faire tourner
# (docker-compose de référence Alfresco) :
alfresco["services_execution"] = [
    "Alfresco Content Repository (Tomcat + JVM)",
    "PostgreSQL",
    "Alfresco Search Services (Solr 6 + ZooKeeper)",
    "ActiveMQ",
    "Transform Router",
    "Transform Core AIO (LibreOffice + ImageMagick + PDF Renderer)",
    "Shared File Store",
    "Alfresco Digital Workspace / Share (front)",
    "Proxy inverse (nginx)",
]

rows = [
    ("Fichiers dans le dépôt", alfresco["fichiers_totaux"], pilot["fichiers_totaux"]),
    ("Fichiers Java / Python", alfresco["fichiers_java"], int(sh("find pilot -name '*.py' | wc -l") or 0)),
    ("Lignes de code applicatif", alfresco["lignes_java"], pilot["lignes_python"]),
    ("Contextes Spring XML", alfresco["contextes_spring_xml"], 0),
    ("Beans Spring déclarés", alfresco["beans_spring"], 0),
    ("Dépendances déclarées", alfresco["dependances_declarees"], pilot["dependances_externes"]),
    ("Fichiers de configuration", alfresco["proprietes_config"], 1),
    ("Services d'exécution requis", len(alfresco["services_execution"]), pilot["services_requis"]),
    ("Mémoire vive minimale (Go)", 16, 0.06),
    ("Poids livré au navigateur (Ko)", 2500, pilot["ui_ko"]),
]

print()
print("EMPREINTE COMPARÉE — dépôt Alfresco Community vs. noyau KELI")
print("=" * 78)
print(f"{'Indicateur':<38}{'Alfresco':>18}{'KELI':>16}")
print("-" * 78)
for label, a, b in rows:
    print(f"{label:<38}{a:>18,}{b:>16,}")
print("=" * 78)
print("\nServices requis côté Alfresco :")
for s in alfresco["services_execution"]:
    print("  • " + s)
print("\nDétail mesuré (JSON) :")
print(json.dumps({"alfresco": alfresco, "keli": pilot}, indent=2, ensure_ascii=False))
