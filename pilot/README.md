# KELI — noyau documentaire souverain (pilote de référence)

Réimplémentation minimale et mesurable des capacités qui font réellement adopter un outil de
GED dans une administration gabonaise, **sans la dette d'exploitation d'Alfresco**.

Le raisonnement complet est dans [`../docs/ADOPTION_GABON.md`](../docs/ADOPTION_GABON.md).

## Démarrage

```bash
python3 pilot/app.py            # http://localhost:8080
python3 pilot/test_pilot.py     # 26 vérifications, ~3 s
```

Aucune installation. Pas de `pip install`, pas de docker, pas de base à provisionner.
Python 3.9+ et sa bibliothèque standard suffisent (SQLite FTS5 est compilé avec Python).

## Ce que le service fait

| Fonction | Où |
|---|---|
| Dépôt d'un document + métadonnées administratives | `POST /api/records` |
| Pièce jointe, empreinte SHA-256, extraction du texte | `POST /api/records/{id}/file` |
| Recherche française (accents, casse, racines) | `GET /api/search?q=arrivee&hab=interne` |
| Circuit de validation contraint | `POST /api/records/{id}/transitions` |
| Piste d'audit horodatée | `GET /api/records/{id}/audit` |
| Synchronisation différentielle (VSAT / 3G) | `GET /api/sync?since=<curseur>` |
| Tableau de bord | `GET /api/stats` |
| **Parapheur** : visa électronique ou papier | `POST /api/records/{id}/visas` |
| Annexe de visa (PDF avec paraphes) | `GET /api/records/{id}/parapheur.pdf` |
| Bordereau à imprimer (QR de rattachement) | `GET /api/records/{id}/bordereau.pdf` |
| Page de garde du document certifié | `GET /api/records/{id}/garde.pdf` |
| Page publique de vérification (cible du QR) | `GET /verifier/{id}` |
| **WebDAV** : lister, déposer, déplacer | `PROPFIND` `PUT` `GET` `MOVE` `MKCOL` `DELETE` |
| Arborescence + état du dossier surveillé | `GET /api/arborescence` |
| **Rattachement par QR** (scan entrant) | automatique à l'ingestion |

## Propriétés vérifiées

`python3 pilot/test_pilot.py` contrôle, entre autres :

- démarrage à froid en **~65 ms**, **22,5 Mo** de mémoire résidente ;
- recherche médiane **1,9 ms** sur 300 documents, p95 **3,0 ms** ;
- interface complète **16,3 Ko** ;
- synchronisation à vide : **0,1 Ko** transféré ;
- le noyau **n'ouvre aucune connexion sortante** (contrôle sur les imports du source).

## Le parapheur, en détail

C'est la réponse au blocage n°1 observé sur le terrain : on numérise le stockage sans
numériser la chaîne de validation, donc les agents impriment, font signer, puis scannent
pour reclasser. Double travail, donc abandon.

**Visa électronique.** Cliquer « apposer un visa » produit un PDF qui porte le paraphe
*visible* du valideur : son image de signature s'il en a fourni un PNG, sinon un paraphe
stylisé dérivé de ses initiales (déterministe, donc vérifiable), accompagné de son nom, sa
fonction, l'horodatage et une empreinte. Un directeur qui ne voit pas sa signature sur le
document ne reconnaît pas l'acte : c'est la raison d'être de ce choix.

**Visa papier.** Un document signé à l'encre se déclare avec `type_visa: "papier"`. Il est
tracé distinctement (filet ambre) et reste rattachable au numérique par le QR.

**Le signataire fait avancer le circuit.** Un visa de rôle `signataire` sur un document
« visé » le fait passer à « signé » automatiquement : la signature *est* la transition.

**Pont physique → numérique.** Le bordereau imprimable porte un QR contenant l'identifiant
du document. La liasse est signée à l'encre, puis scannée : le QR permet de rattacher
automatiquement le scan au bon document, sans recherche manuelle ni erreur de classement.

**Génération sans dépendance.** `qr.py` encode les QR selon ISO/IEC 18004 (validé à
l'identique contre une implémentation de référence sur 24 cas, et décodé par OpenCV) ;
`pdfgen.py` produit des PDF 1.4 avec texte positionné, WinAnsiEncoding pour le français
(é è à ç ô œ) et images tramées. Rien à installer, rien à patcher.

## WebDAV + dossier surveillé

Si l'agent doit ouvrir un navigateur, se connecter et chercher un dossier, la GED reste un
silo. Ces deux briques suppriment le navigateur du quotidien.

**Lecteur réseau.** Le service expose WebDAV 1 et 2 sous `/dav/`. Le dossier apparaît
dans l'Explorateur Windows (`net use Z: http://serveur:8080/dav`), dans le Finder ou sous
Linux. L'agent ouvre Word, enregistre avec Ctrl+S dans `Z:` — le fichier est dans la GED,
versionné et empreinté. Un second enregistrement du même nom crée une nouvelle version au
lieu d'un doublon.

**Dossier surveillé.** La photocopieuse dépose « Scan vers dossier partagé ». Le veilleur
ingère automatiquement et range dans « Courrier Arrivée ». Les fichiers traités sont
déplacés dans `_traite/`, les échecs dans `_echec/` avec le motif — un scanner ne doit
jamais perdre un document en silence.

**Deux garde-fous que l'on oublie systématiquement :**

1. *Les verrous des suites bureautiques.* `~$rapport.docx`, `.~lock.fichier.odt#`,
   `~WRL0003.tmp` ne doivent jamais être ingérés. Sans ce filtre, chaque ouverture de
   document crée une version fantôme et la GED se remplit de bruit. Ces fichiers sont
   refusés en HTTP 403.
2. *Les fichiers en cours d'écriture.* On attend que taille et date de modification soient
   stables, **et** un âge minimal. Sans le second point, un gros fichier écrit lentement
   mais régulièrement passerait pour stable entre deux lectures rapprochées, et on
   archiverait un fichier tronqué.

**Sécurité.** Les chemins sont assainis (refus de `..`, des caractères nuls, du double
décodage). La suppression d'un dossier non vide est refusée. L'authentification HTTP Basic
est activable par `KELI_DAV_USER` / `KELI_DAV_PASSWORD` ; sans ces variables, l'accès est
ouvert — c'est un choix de déploiement explicite, à ne pas laisser tel quel en production.

## Lecture automatique du QR au scan entrant

C'est le maillon qui ferme la boucle physique → numérique. Cycle complet :

1. le bordereau est imprimé avec son QR (`KELI|<référence>|<empreinte>`) ;
2. la liasse circule, se fait signer à l'encre ;
3. l'assistant la scanne et la dépose (dossier surveillé ou WebDAV) ;
4. **KELI lit le QR**, retrouve le document, y attache le scan comme nouvelle
   version, et consigne automatiquement un visa « papier ».

Le résultat n'est pas un doublon de plus dans la GED : c'est le **retour de la
liasse signée**, tracé comme tel.

### Le décodeur, en trois étages

`qrdecode.py` décode un QR dans une image scannée, sans aucune dépendance :

1. **PNG → luminance → binarisation d'Otsu.** Un seuil fixe échoue sur les
   scans : une photocopie pâle et un scan net n'ont pas la même répartition.
2. **Détection des trois repères** par la signature 1:1:3:1:1, confirmée
   horizontalement puis verticalement. Les faux positifs (texte dense) sont
   écartés par cohérence géométrique : modules d'échelle voisine, triangle
   isocèle rectangle, côtés comparables.
3. **Échantillonnage et décodage.** Grille reconstruite à partir des trois
   centres, information de format décodée par distance de Hamming (BCH),
   lecture en zigzag, désentrelacement, puis **correction Reed-Solomon**
   (Berlekamp-Massey, Chien, Forney).

La correction d'erreurs n'est pas un ornement : un scan comporte toujours du
bruit, un coin corné, une trame de photocopieuse. Sans elle, un décodeur ne
fonctionne que sur des images synthétiques.

### Mesures

| Épreuve | Résultat |
|---|---|
| Décodage de nos propres QR (4 tailles, 2 niveaux, 5 charges) | **40/40** |
| Bruit additif ±20 et ±40 niveaux de gris | **12/12** |
| Taches aléatoires simulant une photocopie | **5/6** |
| Correction Reed-Solomon (1, 2 et 3 erreurs) | **6/6** à chaque palier |
| Détection des repères sur image 370×370 | 3 centres, module exact |

## Choix de conception, assumés

- **Un seul processus.** Pas de Tomcat, pas de Solr, pas d'ActiveMQ. C'est ce qui rend
  l'exploitation possible par une équipe de deux personnes.
- **SQLite plutôt que PostgreSQL.** Une seule base, un seul fichier à sauvegarder, aucune
  désynchronisation possible entre base, index et magasin de fichiers. Le mode WAL suffit
  largement pour des centaines de milliers de documents et quelques dizaines d'utilisateurs
  simultanés ; au-delà, PostgreSQL reste une option (`db.py` est isolé pour cela).
- **Racinisation française maison (10 lignes).** Remplace l'analyseur linguistique de Solr.
  « arrivee », « arrivé », « arrivée », « arriver » convergent tous vers `arriv`.
- **Habilitations appliquées dans la requête SQL**, pas dans l'interface. Une cloisonnement
  côté client n'est pas un cloisonnement.
- **Extraction de texte synchrone seulement si triviale.** L'OCR de scans doit être un
  travailleur nocturne : un agent derrière une liaison lente ne doit jamais attendre une
  conversion.

## Ce que le pilote ne fait pas

Gestion de versions fine, coffre de signatures qualifiées, OCR de qualité, records management
certifié DoD 5015.2, fédération avec des systèmes tiers. Voir la section 5.3 du document
principal pour la liste complète et les raisons.

## Passer en production

Trois choses manquent avant un déploiement réel :

1. **Authentification** — brancher sur l'annuaire de l'organisation (LDAP/SSO) ; le pilote
   utilise un acteur déclaratif (`X-Actor`).
2. **Chiffrement au repos** — SQLCipher ou chiffrement du volume, selon la sensibilité.
3. **Travailleur OCR** — processus séparé, planifié la nuit, avec file d'attente persistante.

Aucune de ces trois briques ne remet en cause l'architecture à un seul processus.
