# KELI — noyau documentaire souverain (pilote de référence)

Réimplémentation minimale et mesurable des capacités qui font réellement adopter un outil de
GED dans une administration gabonaise, **sans la dette d'exploitation d'Alfresco**.

Le raisonnement complet est dans [`../docs/ADOPTION_GABON.md`](../docs/ADOPTION_GABON.md).

## Démarrage

```bash
python3 pilot/app.py            # http://localhost:8080
python3 pilot/test_pilot.py     # 140 vérifications, ~14 s
python3 pilot/test_imap.py      # 21 vérifications du dialogue IMAP
```

**Se connecter.** Au premier démarrage, un administrateur est créé : `admin` /
`ChangezMoi2026!` (ou la valeur de `KELI_ADMIN_PASSWORD`). Le jeu de démonstration
ajoute un agent par échelon, tous avec le mot de passe `Keli2026!` :

| Compte | Rôle | Habilitation | Ce qu'il peut faire |
|---|---|---|---|
| `pierre` | lecteur | public | consulter les documents publics |
| `aline` | rédacteur | interne | déposer, faire circuler |
| `marie` | viseur | confidentiel | viser, signer, tout consulter |
| `admin` | administrateur | confidentiel | gérer les comptes, vérifier le journal |

Aucune installation. Pas de `pip install`, pas de docker, pas de base à provisionner.
Python 3.9+ et sa bibliothèque standard suffisent (SQLite FTS5 est compilé avec Python).

## Ce que le service fait

| Fonction | Où |
|---|---|
| Dépôt d'un document + métadonnées administratives | `POST /api/records` |
| Pièce jointe, empreinte SHA-256, extraction du texte | `POST /api/records/{id}/file` |
| **Session** : connexion, identité, déconnexion | `POST /api/auth/login` · `GET /api/auth/moi` · `POST /api/auth/logout` |
| **Comptes** (administrateur seul) | `GET` `POST /api/users` |
| **Vérification du journal** | `GET /api/audit/verifier` |
| Recherche française (accents, casse, racines) | `GET /api/search?q=arrivee` |
| Circuit de validation contraint | `POST /api/records/{id}/transitions` |
| Piste d'audit horodatée | `GET /api/records/{id}/audit` |
| Synchronisation différentielle (VSAT / 3G) | `GET /api/sync?since=<curseur>` |
| Tableau de bord | `GET /api/stats` |
| **Parapheur** : visa électronique ou papier | `POST /api/records/{id}/visas` |
| Annexe de visa (PDF avec paraphes) | `GET /api/records/{id}/parapheur.pdf` |
| Bordereau à imprimer (QR de rattachement) | `GET /api/records/{id}/bordereau.pdf` |
| Page de garde du document certifié | `GET /api/records/{id}/garde.pdf` |
| Page publique de vérification (cible du QR) | `GET /verifier/{référence}?c={cachet}` |
| **Lien permanent pour l'ERP** : créer, lister | `POST` `GET /api/records/{id}/liens` |
| Révocation d'un lien (avec motif, tracée) | `POST /api/liens/{id}/revoquer` |
| Page publique du lien, pièce téléchargeable | `GET /lien/{jeton}` · `/lien/{jeton}/fichier` |
| Saisie du code d'un lien protégé (formulaire) | `POST /lien/{jeton}` |
| **WebDAV** : lister, déposer, déplacer | `PROPFIND` `PUT` `GET` `MOVE` `MKCOL` `DELETE` |
| Arborescence + état du dossier surveillé | `GET /api/arborescence` |
| **Rattachement par QR** (scan entrant) | automatique à l'ingestion |
| **Taxonomie** : lire, créer, modifier, désactiver | `GET` `POST /api/types` · `POST /api/types/{code}` |
| **Boîte aux lettres** : état, derniers reçus | `GET /api/courriels` |
| Import d'un message `.eml` | `POST /api/courriels` |
| **Greffier** : propositions pour une pièce (avec preuve et doublons) | `GET /api/records/{id}/propositions` |
| Application des champs acceptés par l'agent | `POST /api/records/{id}/propositions` |
| État du greffier et du connecteur distant | `GET /api/agent` |
| **Échéances** : qui est en retard, et depuis combien de jours | `GET /api/echeances` |
| **File de travail** priorisée, cloisonnée par habilitation | `GET /api/a-traiter` |
| Réglage des délais par type de pièce (administration) | `POST /api/echeances/delais` |

## Propriétés vérifiées

`python3 pilot/test_pilot.py` contrôle, entre autres :

- démarrage à froid en **~65 ms**, **22,5 Mo** de mémoire résidente ;
- recherche médiane **1,9 ms** sur 300 documents, p95 **3,0 ms** ;
- **20,6 Ko compressés à l'ouverture** (connexion comprise), et 4,8 Ko de plus seulement si
  l'agent ouvre les échéances ou la boîte aux lettres — le serveur compresse, c'est ce
  chiffre que vit un agent sur une liaison 3G ;
- synchronisation à vide : **0,1 Ko** transféré ;
- le noyau **n'ouvre aucune connexion sortante** — et le module qui pourrait le faire
  (`llm.py`) est inerte sans deux variables d'environnement, contrôlé nommément ;
- **toute requête anonyme est refusée (401)**, tout dépassement de rôle refusé (403) ;
- le paramètre `hab=` **est ignoré** : l'habilitation vient du compte, pas de l'URL ;
- une modification ou une suppression dans le journal d'audit est **détectée**.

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

## Le texte des pièces, lu sans qu'on attende

**Le problème.** Un scan n'est pas un document : c'est une image. Sans OCR, la
moitié d'un fonds de courrier est **invisible à la recherche** — l'agent qui
tape « Ogooué » ne trouve pas la décision qui l'accorde, conclut qu'elle
n'existe pas, et rappelle le service émetteur. C'est le défaut qui fait
abandonner une GED : elle est pleine, et elle ne trouve rien.

### Ce que le dépôt lit, et ce qu'il confie

| Ce qu'on dépose | Ce qui se passe au dépôt | Ce qui se passe ensuite |
|---|---|---|
| `.txt`, `.csv`, `.md`, `.log` | texte lu (instantané) | — |
| **PDF produit par un logiciel** | **couche texte extraite** (instantané) | — |
| PDF scanné (page image) | aucune couche texte | file d'attente → OCR |
| `.png`, `.jpg`, `.tif` | aucune couche texte | file d'attente → OCR |

Le **PDF texte** est le cas le plus fréquent dans une administration : Word,
LibreOffice et les messageries produisent tous des PDF avec leur texte. Notre
lecteur (`ocr.texte_du_pdf`) décompresse les flux du PDF et en extrait les
chaînes affichées — sans pypdf, sans fitz, sans aucune dépendance. Mesure :
**40 pages en 17 ms**, accents et références préservés.

### Le travailleur

```
python3 pilot/app.py --ocr                 # une passe, puis sortir
python3 pilot/app.py --ocr --ocr-boucle    # rester pour la nuit
```

Le serveur lance le sien dès qu'un moteur est détecté (`KELI_OCR_AUTO=0` pour
l'en empêcher). Il prend les pièces **une par une**, les marque « en cours »
avant de les traiter : deux instances ne se marchent pas dessus, et un arrêt
brutal laisse une trace au lieu d'un document silencieusement perdu. La
concurrence est assurée par un verrou optimiste en SQL (`UPDATE … WHERE
ocr_etat IN (…)`), pas par un cadenas en mémoire.

### Trois principes

1. **Le dépôt ne doit jamais attendre.** L'OCR d'une page prend 1 à 3 s ;
   trente pages, une minute. Un agent sur une liaison 3G n'attend pas ça : le
   lourd va au travailleur, qui travaille la nuit.
2. **Le natif d'abord.** Un PDF qui contient son texte passe à l'OCR pour
   rien : plus lent *et* moins fidèle. On ne fait appel au moteur que si la
   couche texte est vide.
3. **Rien ne casse quand le moteur manque.** Tesseract est un paquet système
   qu'un déploiement peut ne pas avoir. Sans lui, le module lit quand même les
   PDF texte, marque le reste `sans_moteur`, et le dit. Un scan non lu **vaut
   mieux qu'un service en panne** — et bien mieux qu'un corps vide sans que
   personne ne sache pourquoi la recherche ne trouve rien.

### L'état est visible, pas implicite

Chaque fiche porte une pastille : `⌕ texte lu` (vert), `⌕ à océriser` (ambre),
`⌕ lecture à repasser` (rouge), `— sans texte` (gris, pour un plan ou une
photo : ce n'est pas une faute). L'administration dispose de `GET /api/ocr`
(file et moteur) et `POST /api/ocr/passer` (une passe à la demande) — tous deux
**refusés hors du rôle administrateur** : c'est un état d'exploitation, pas une
donnée de service.

### Ce que ça change, en clair

| Épreuve | Avant | Après |
|---|---|---|
| « petroliers » dans un PDF déposé | 0 résultat | **trouvé** |
| « 12 500 000 » (un montant) | 0 résultat | **trouvé** |
| « Ogooué » avec accent | 0 résultat | **trouvé** |
| Un PDF de 40 pages | ignoré | **83 589 caractères en 17 ms** |
| Un scan sans moteur | corps vide, sans explication | **marqué `sans_moteur`, listé** |

### Installation du moteur

```bash
apt install tesseract-ocr tesseract-ocr-fra   # Debian / Ubuntu
# ou, sur un poste Windows : KELI_TESSERACT=C:\Program Files\Tesseract-OCR\tesseract.exe
```

`KELI_OCR_LANGUES` règle les langues (`fra+eng` par défaut). Le module essaie
`fra+eng`, puis `fra`, puis `eng`, puis sans langue : une langue absente du
système ne fait pas échouer la passe.

## Trois champs, et la taxonomie que l'administration choisit

**Le problème.** Un formulaire à huit champs obligatoires est la première cause
d'abandon : l'agent doit deviner un type, une classification, une date, un
correspondant avant d'avoir enregistré quoi que ce soit. Le pilote demandait tout cela.

**Ce qui est demandé** : le type de pièce, l'objet, la pièce jointe. Rien d'autre.
Les autres renseignements existent, repliés sous « Renseignements complémentaires » —
ils ne bloquent jamais.

Et ce qui n'est plus demandé est **déduit** :

| Ce qui était demandé | Ce qui le remplace |
|---|---|
| la référence | `CA/2026/0001` — préfixe du type, séquence annuelle |
| le dossier de classement | déduit du type (facture → Pièces Comptables) |
| la date | date d'enregistrement |
| la classification | `interne` par défaut, modifiable |

### La taxonomie appartient à l'administration

Les types ne sont pas figés dans le code : ils vivent dans la table `types_document`
et se règlent à l'écran **Taxonomie** (réservé au rôle administrateur).

| Code | Libellé | Préfixe | Dossier |
|---|---|---|---|
| `courrier` | Courrier | CA | Courrier Arrivée |
| `courrier_dep` | Courrier départ | CD | Courrier Départ |
| `note` | Note de service | NS | Courrier Départ |
| `circulaire` | Circulaire | CIRC | Courrier Départ |
| `decision` | Décision | DEC | Courrier Départ |
| `facture` | Facture | FAC | Pièces Comptables |
| `marche` | Marché public | MP | Marchés & Contrats |
| `contrat` | Contrat | CTR | Marchés & Contrats |
| `personnel` | Pièce du personnel | RH | Ressources Humaines |
| `rapport` | Rapport | RAP | Courrier Arrivée |
| `recu` | Reçu de versement | VR | Pièces Comptables |

L'administrateur peut **créer** un type (`convention` → préfixe `CONV`), **changer** un
préfixe, **désactiver** un type. Désactiver ne supprime aucun document : le type cesse
d'être proposé, les pièces déjà classées le restent.

```bash
curl -b jar -X POST localhost:8080/api/types \
  -H 'Content-Type: application/json' \
  -d '{"code":"convention","libelle":"Convention de partenariat","prefixe":"CONV"}'
```

### La référence suit le registre, pas l'ordinateur

`KELI-2026-000007` est une référence de logiciel. `CA/2026/0007` est une référence de
bureau d'ordre : c'est ce qu'un agent inscrit dans un registre, ce qu'un destinataire cite
au téléphone, et ce qu'un contrôleur rapproche d'une pièce comptable. La séquence repart à
1 chaque année, comme un registre papier.

Deux propriétés vérifiées :

- **Aucun numéro délivré deux fois**, y compris sous concurrence : 40 dépôts simultanés
  produisent 40 références distinctes et continues (la base arbitre par un `UPDATE`
  conditionnel, pas par une lecture préalable).
- **Reprise sur une base existante** : les références « à la main » comme
  `0432/2026/SGG` ou `CA/2026/0007` sont reconnues, et la séquence repart au-delà du plus
  grand numéro trouvé. Sans cette reprise, le registre aurait redémarré à 1 et délivré
  deux fois le même numéro — l'erreur la plus coûteuse dans un bureau d'ordre, parce
  qu'elle est invisible. Le motif `NUMÉRO/ANNÉE` n'est appliqué qu'au courrier : sans cela,
  une facture aurait hérité du numéro du courrier.

## Authentification et traçabilité des acteurs

**Le problème réglé.** Dans la démonstration précédente, n'importe qui pouvait viser un
document au nom de Jean-Paul Mba : l'identité voyageait dans un champ du formulaire
(`signer_name`) et dans un en-tête (`X-Actor`). C'était commode pour la démo, et faux dans
les faits — un journal qui consigne ce que le client veut bien déclarer ne prouve rien.

### Ce qui a changé

| Avant | Maintenant |
|---|---|
| `X-Actor: agent.web` | l'acteur est le compte dont la **session** est ouverte |
| `signer_name` libre dans le formulaire | le nom porté au PDF et au journal est celui du **compte** |
| `?hab=confidentiel` dans l'URL | l'habilitation vient du **compte**, le paramètre est ignoré |
| droits vérifiés dans l'interface | droits vérifiés **dans le serveur**, à chaque route |
| journal inscriptible | journal **enchaîné par empreintes**, modification détectable |

### Deux clés distinctes

Un grade et une habilitation ne sont pas la même chose. Le **rôle** dit ce qu'on peut
faire : `lecteur` < `rédacteur` < `viseur` < `administrateur`. L'**habilitation** dit ce
qu'on peut voir : `public` < `interne` < `confidentiel`. Un agent courrier peut déposer
tous les jours sans jamais lire une note classifiée.

Le cloisonnement s'applique **dans la requête SQL** (`WHERE classification IN (…)`) et sur
chaque accès direct (`GET /api/records/{id}`, `/file`, `/visas`, `/audit` et les trois PDF
du parapheur). Un document confidentiel reste invisible et inatteignable par URL directe
pour un compte public — c'est contrôlé par deux tests distincts.

### Le journal d'audit

Chaque ligne d'audit porte `prev_hash` et `hash = SHA-256(prev_hash ‖ record ‖ action ‖
acteur ‖ horodatage ‖ détail)`. Modifier une ligne, en insérer ou en supprimer une rompt la
chaîne **à partir de cette ligne** : `GET /api/audit/verifier` renvoie alors
`{"valide": false, "rupture_a": <id>, "detail": "…"}` au lieu de `{"valide": true, …}`.

Ce n'est pas une signature cryptographique : un opérateur qui aurait à la fois le code et
un accès complet à la base peut recalculer toute la chaîne. C'est une **preuve de
non-altération accidentelle ou opportuniste**, pas une preuve d'horodatage qualifiée. Pour
aller plus loin, il faut ancrer périodiquement la tête de chaîne hors de la machine
(ANINF, ou un simple courriel mensuel scellé) — c'est une ligne de code, pas un projet.

### Reprendre une base existante

Une base antérieure à l'enchaînement possède des entrées d'audit sans empreinte. La
tentation est de recalculer la chaîne sur ces lignes — mais cela **réécrirait le passé**,
exactement ce qu'un journal ne doit pas permettre.

KELI procède autrement : les entrées existantes gardent leur contenu et leur horodatage, et
une empreinte globale de leur état est consignée comme **sceau d'héritage**
(`heritage_scelle`), point de départ de la chaîne. Modifier ou supprimer plus tard une ligne
d'avant le sceau fait diverger l'empreinte recalculée : l'altération est détectée, et la
cause affichée le dit explicitement.

Au premier démarrage sur `pilot/data/keli.db` (19 entrées antérieures) :

```
[keli] journal antérieur scellé : 19 entrées, empreinte 6f8ec38b236a…
```

La migration ne duplique aucun document et ne perd aucune entrée. Quatre contrôles du banc
couvrent ce scénario : sceau posé, journal conforme, modification détectée, suppression
détectée.

### Sessions

Mots de passe hachés en **scrypt** (`n=2¹⁴`, sel aléatoire, ~35 ms par calcul — assez lent
pour rendre le dictionnaire coûteux, assez rapide pour une connexion). Sessions opaques de
8 h (`KELI_SESSION_TTL`), stockées **hachées en base** : voler la base ne permet pas de
rejouer une session. Le jeton circule dans un cookie **`HttpOnly`** et n'apparaît **jamais**
dans le corps d'une réponse — un script injecté ne peut pas le lire.

L'échec de connexion passe par une vérification factice quand le compte n'existe pas :
mesuré à **28,1 ms** contre **27,9 ms** selon que le compte existe ou non, la page ne sert
pas d'oracle d'énumération des comptes.

#### La boucle de connexion, et pourquoi `Strict` n'était pas la bonne réponse

Un défaut signalé en usage, et qui mérite d'être raconté parce qu'il ne se voit pas dans
les tests serveur : **la connexion réussissait puis l'écran de connexion revenait**. Le
journal était formel :

```
POST /api/auth/login   200   (audit : « connexion admin », IP 10.12.0.56)
GET  /api/auth/moi     401   (aucune identité)
```

Le serveur acceptait le mot de passe et écrivait la session en base. La requête suivante
arrivait anonyme. Ce n'était donc pas l'authentification : c'est le **navigateur qui
n'envoyait pas le cookie**.

Cause : un cookie `SameSite=Strict` (ni `Lax`, d'ailleurs) **n'est jamais transmis quand la
page s'affiche dans un cadre d'une autre origine**. Un aperçu intégré, un kiosque embarqué,
ou une GED tierce qui affiche KELI dans une de ses fenêtres tombent tous dans ce cas. Seul
`SameSite=None; Secure` est transmis dans un cadre.

Le défaut est maintenant réglé à deux niveaux, parce que l'un sans l'autre laisse un trou :

| Contexte | Cookie posé | Pourquoi |
|---|---|---|
| HTTPS (détecté par `X-Forwarded-Proto` ou annoncé par l'interface) | `SameSite=None; Secure` | seul transmis dans un cadre |
| HTTP en clair | `SameSite=Strict` | `None` exige `Secure` ; le cadre ne peut pas marcher de toute façon, donc rien à perdre |

`KELI_COOKIE_SAMESITE` (`strict` \| `lax` \| `none`) force la main pour un proxy qui ne
dirait pas son schéma.

**Ce que `None` coûte, et ce qui le compense.** Un cookie `None` part sur une requête
déclenchée par un autre site : la surface CSRF s'élargit. Deux garde-fous :
l'interface n'envoie que du **JSON**, ce qu'un formulaire distant ne sait pas produire ;
et `_origine_autorisee` refuse tout changement d'état dont `Origin`/`Referer` désigne un
autre site (en tenant compte de `X-Forwarded-Host`, sans quoi un proxy qui réécrit `Host`
ferait refuser tous les POST légitimes).

Et si le navigateur **bloque les cookies tiers** — Safari et Firefox le font par défaut —
aucun attribut ne peut sauver la session. Dans ce cas l'interface **le dit** au lieu de
boucler :

> *Le mot de passe est bon, mais ce navigateur n'a pas gardé la session : il bloque
> probablement les cookies de ce site… Ouvrez KELI dans son propre onglet.*

Une boucle de connexion qui ne s'explique pas est plus grave qu'un refus : l'agent croit
s'être trompé de mot de passe et finit par le noter sur un papier.

```bash
curl -c jar -X POST localhost:8080/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"marie","password":"Keli2026!"}'
curl -b jar localhost:8080/api/records
curl -b jar -X POST localhost:8080/api/audit/verifier   # journal conforme ?
```

### Le lecteur réseau suit la même règle

WebDAV accepte l'authentification **Basic** (que Windows et macOS savent mémoriser) ou le
jeton de session. Le compte à l'origine d'un `PUT` est celui qui apparaît dans l'audit :
`marie` et non `webdav`. Un mot de passe faux reçoit 401, une requête anonyme aussi.

Le compte `scanner` est un compte à part entière, avec son propre mot de passe tiré au
hasard et jamais affiché : les dépôts du dossier surveillé restent attribués à l'automate,
donc distinguables de ceux d'un agent.

Les droits suivent le même barème que le reste : un `lecteur` parcourt les dossiers mais ne
supprime ni ne déplace rien (403) ; un `rédacteur` peut déposer et réorganiser.

### La faille qui subsiste, et qu'il faut nommer

Le **retour de liasse papier** reste déclaratif. Quand un scan portant le QR d'un document
arrive, KELI le rattache et consigne le retour — mais personne ne vérifie *qui* a signé la
feuille. Cette preuve reste humaine, comme sur papier. La chaîne d'audit dit qu'une liasse
est revenue à telle heure ; elle ne dit pas que la signature est authentique. C'est
exactement le périmètre honnête d'un système : le numérique prouve la circulation, pas
l'identité derrière une encre.

## Boîte aux lettres entrante

**Le problème.** Dix-huit mois après une mise en service, une GED se vide : plus
personne n'y dépose, parce que déposer demande d'ouvrir l'outil. Le courrier, lui, arrive
déjà par messagerie. On ne demande donc pas aux agents d'exporter puis d'importer : on
branche la GED sur une boîte.

```bash
KELI_IMAP_HOTE=imap.ged.entreprise.ga \
KELI_IMAP_UTILISATEUR=contrats@ged.entreprise.ga \
KELI_IMAP_MOTDEPASSE=… \
python3 pilot/app.py
```

La relève se fait toutes les 60 s (`KELI_IMAP_INTERVALLE`), sur les messages non lus
seulement, en `BODY.PEEK` — un message n'est marqué lu **qu'après** traitement réussi.
Une base momentanément indisponible ne fait donc jamais perdre un courriel : il sera
relevé à la passe suivante.

### Le classement hérite de l'adresse

C'est la « métadonnée héritée du dossier », appliquée au courrier. Personne ne saisit
rien : l'adresse destinataire porte déjà le classement.

| Adresse | Type | Rangé dans |
|---|---|---|
| `contrats@…` | courrier | Contrats |
| `comptabilite@…` | facture | Pièces Comptables |
| `personnel@…` | courrier | Dossiers du Personnel |
| `courrier@…` | courrier | Courrier Arrivée |

Le destinataire est lu **dans le message** (`To:`), pas dans une variable
d'environnement : renvoyer un dossier à `comptabilite@` le range correctement, même si le
travailleur relève une autre boîte.

### Ce qui entre, ce qui reste dehors

| Cas | Décision |
|---|---|
| pièce jointe PDF, Office, image, archive | entre, une version par pièce |
| exécutable (`.exe`, `.js`, `.msi`, `.hta`…) | refusé, motif consigné |
| pièce > 40 Mo | refusée, motif consigné |
| message sans pièce | écarté, mais **tracé** (un bureau d'ordre doit pouvoir dire « reçu, sans suite ») |
| nom de pièce `../../etc/passwd` | neutralisé en `passwd` |
| message déjà relevé (même `Message-ID`) | ignoré — aucune relève rejouée ne crée de doublon |

### L'accusé de réception

L'expéditeur reçoit immédiatement les références attribuées :

```
Objet : Dossier d'agrément 2027
Référence : KELI-2026-000006
Référence : KELI-2026-000007
```

C'est le bordereau du bureau d'ordre, et cela supprime les appels « avez-vous bien reçu
mon dossier ? ». L'accusé est en texte brut, sans HTML, sans pixel de suivi.

**Il part pour de vrai.** Voir « L'accusé part : le relais, et les garde-fous » plus bas.

### Sans serveur IMAP : l'import `.eml`

L'onglet **Boîte aux lettres** accepte un message exporté depuis n'importe quel logiciel
de courrier. Mêmes règles, même classement, même idempotence :

```bash
curl -b jar -X POST localhost:8080/api/courriels \
  -H 'Content-Type: message/rfc822' --data-binary @dossier.eml
```

C'est le moyen de vérifier le canal sans provisionner de boîte — et le plan de repli d'une
administration dont le serveur de messagerie n'expose pas IMAP.

### Ce que le canal ne fait pas

**Il ne relève pas les messages déjà lus.** Si un agent ouvre un message dans son
logiciel de courrier avant la relève, il sort du périmètre (`UNSEEN`) : KELI ne le verra
jamais. C'est un choix de prudence (ne pas ressaisir tout un historique de boîte) mais il
faut le dire : la règle d'organisation devient « on n'ouvre pas la boîte partagée », ou
bien on relève tout l'historique une fois à l'installation.

**Il n'ouvre pas de session SMTP dans le fil de la relève.** L'accusé part après la remise,
mais un relais lent ne retarde pas l'entrée de la pièce : le document est enregistré d'abord,
l'accusé ensuite. Un incident de messagerie ne perd donc jamais un dossier.

**Il ne lit pas le corps HTML comme un navigateur.** On en extrait le texte indexable,
rien de plus. Pas de rendu, donc pas de risque.

**La compatibilité avec Dovecot, Exchange ou Zimbra n'est pas prouvée** par les
tests — `pilot/test_imap.py` vérifie le dialogue émis contre un serveur simulé (21
contrôles). Avant mise en service, une relève réelle sur une boîte de test reste
indispensable.

## Où en est ce dossier ? Le circuit, dessiné

Une étiquette « Visé » ne dit pas grand-chose à qui reprend un dossier : visé,
et puis ? Combien d'étapes restent, qui bloque, que se passe-t-il si je clique ?
Chaque fiche porte donc le circuit en entier, cinq pastilles toujours dans le
même ordre :

```text
✓ Reçu   →   ✓ En traitement   →   ● Visé   →   4 Signé   →   5 Archivé
en attente de « signe »
```

- **gris** — reste à faire, numéroté : on voit combien il en reste ;
- **vert plein** — fait ;
- **vert cerclé et cerclé d'un halo** — l'étape en cours, celle sur laquelle un
  geste est attendu ;
- **rouge** — rejeté, et dans ce cas le fil s'arrête à une seule croix : répéter
  ✗ sur les quatre étapes restantes ferait croire à quatre échecs là où il n'y a
  qu'une décision.

Sous le fil, une phrase dit ce qu'on attend, en clair : *en attente de
« signe »*, *circuit terminé*. Le fil est aussi présent dans le parapheur : la
pièce qu'un agent doit viser montre où elle en est.

L'état vient du serveur (`etape_chaine()`), jamais du client : l'interface ne
recalcule pas une règle de gestion et ne peut pas afficher une progression que
le circuit refuserait. Un document rejeté sort de la chaîne au lieu d'y être
affiché comme une étape.

Aperçu des cinq états : `docs/apercu-chaine.html`.

Sur téléphone, les flèches disparaissent et les pastilles rétrécissent : cinq
étapes ne tiennent pas sur 360 px autrement. Le sens de lecture reste, parce
qu'il est donné par l'ordre, pas par la flèche.

## Le lien qu'on colle dans l'écriture comptable

Un comptable qui saisit une facture dans Sage ou SAP a un champ « pièce
jointe ». Il n'y déposera jamais un fichier : le champ attend une adresse.
C'est là que la GED doit répondre — par une URL qu'on colle une fois et qui
reste valable, sans plugin ni code.

L'écran Documents porte pour cela un bouton **« 🔗 Lien pour l'ERP »** sur
chaque fiche, visible des seuls viseurs. Un clic affiche l'adresse, un bouton
**Copier**, et la mention de ce qu'il faut en faire.

```text
Note de service n° 118/MENI — https://ged.example.ga/lien/bP8DV_Bxz8NyiCbaABowgYp9
```

La forme « référence — adresse » se colle telle quelle dans un champ
« libellé » d'écriture : le comptable relit la référence à côté de l'URL, et
la pièce justificative reste identifiée même si le champ est tronqué à
l'affichage.

### Ce que garantit l'adresse

**Elle survit au renommage et au reclassement.** Elle ne porte ni nom de
fichier, ni dossier : seulement un jeton opaque. Déplacer la pièce d'un
dossier à l'autre, corriger son intitulé, changer sa version — le lien de
l'écriture comptable, lui, ne bouge pas. C'est la différence avec une URL
Alfresco `nodeRef`, qui reste juste elle aussi mais suppose un serveur
Alfresco authentifié et un identifiant que personne ne recopie à la main.

**Elle est révocable.** C'est la raison pour laquelle le jeton est tiré au
hasard et stocké **haché** (SHA-256, préfixe `lien:`), et non signé. Un jeton
signé ne peut pas être retiré : compromis un jour, il reste valable jusqu'à
son expiration. Ici, la révocation est immédiate — la page devient « Lien
désactivé », le téléchargement répond 410 — et elle porte un motif, consigné
dans l'audit du document.

**Elle n'expire pas par défaut.** Une écriture comptable se conserve dix ans.
Un lien à durée de vie courte obligerait à rouvrir le dossier en 2031 pour
remplacer une URL morte dans l'ERP de 2026 — c'est-à-dire à faire exactement
le travail que la GED prétend supprimer. `DUREE_DEFAUT` vaut donc `None` ;
`DUREE_MAX` (10 ans) borne ce qu'un appelant peut demander, pas ce qui est
accordé.

**Elle n'ouvre que ce qu'elle doit ouvrir.** Deux formes, décidées par la
classification du document :

| Document | Lien délivré | Ce qu'il faut pour lire la pièce |
|---|---|---|
| `public` | ouvert | l'adresse seule — c'est ce qui convient à une circulaire |
| `interne`, `confidentiel` | protégé par un code | l'adresse **et** un code de 12 caractères |

Le lien ouvert est réservé aux documents publics parce qu'une adresse collée
dans un courriel est, de fait, une publication. Mais c'est une facture, un
courrier nominatif, un marché qu'on colle dans une écriture comptable — jamais
une circulaire. Refuser le lien à ces pièces privait d'usage le geste même
pour lequel il avait été demandé.

### Le lien protégé

Un document non public reçoit une adresse **et** un code :

```text
KELI-2026-000009 — https://ged.example.ga/lien/w3kSuD0HcTQUWlefbWWPo8y1 · code 2R5J-5E95-CC62
```

Le code fait douze caractères en trois groupes de quatre. Son alphabet exclut
`0`, `O`, `1`, `I` et `L` : un code se dicte au téléphone, et `0`/`O` s'y
confondent. Il n'est affiché qu'une fois, au moment de la création, et stocké
en **scrypt** — comme un mot de passe, parce que c'est un secret de la même
nature : douze caractères tirés au hasard, mais un espace assez petit pour
qu'une empreinte SHA-256 simple se casse hors ligne.

Pourquoi un code, alors que l'adresse est déjà longue et aléatoire ? Parce que
l'adresse circule : elle finit dans les sauvegardes du serveur, dans les
journaux du proxy, dans les exports du logiciel comptable, dans une
restauration de base. Un jeton seul rendrait la pièce lisible à quiconque met
la main sur l'un de ces fichiers. Le code, lui, ne circule pas avec l'adresse :
il se transmet par un autre canal — de vive voix, par courriel séparé.

**Il se saisit une fois.** Un cookie `HttpOnly` limité au chemin du lien
retient le code trente jours. Assez pour saisir une série d'écritures, trop peu
pour le poste partagé d'un service — et le cookie ne vaut que pour ce lien-là.

**Dix essais ratés le verrouillent, définitivement.** Même le bon code ne le
rouvre plus : il faut en émettre un autre. C'est brutal, et c'est voulu : sans
plafond, un code de douze caractères reste attaquable par un script patient.

### Le journal des consultations

Un compteur ne dit pas d'où l'on a ouvert une pièce comptable. Chaque
consultation — date, adresse abrégée, mode (`public`, `code`) — est consignée
dans la table `lien_consultations` et consultable depuis la fiche, par le
lien « Voir les consultations ».

L'adresse est tronquée à la consignation : `196.201.12.47` devient
`196.201.12.0`, et une boucle locale s'écrit « poste local ». Le journal doit
permettre de distinguer « consultation depuis le bureau » de « consultation
depuis l'étranger », pas d'identifier un poste — une adresse IP complète est
une donnée personnelle au sens de la loi 025-2023 (art. 27).

### La page que voit le destinataire

Sans session, sans compte, sur un téléphone : la référence, l'intitulé, la
pièce et sa taille, l'état d'intégrité **CONFORME** ou **ALTÉRÉ** (l'empreinte
est recalculée à chaque consultation), la chaîne de validation avec les noms
et les dates, et un bouton de téléchargement. Un aperçu est versionné dans
`docs/apercu-lien-erp.html`.

Elle n'expose **ni le correspondant, ni le corps du document, ni aucun nom
d'agent** : un contrôle le vérifie. Le nom du signataire, lui, est affiché :
c'est la donnée d'un acte, pas une donnée personnelle de la personne qui le
consulte.

Tout ce qui est inséré dans cette page est échappé (`e()`), page de
vérification comprise. Un titre saisi par un rédacteur finit chez le comptable
sans authentification : sans échappement, un titre bien choisi exécuterait du
script dans son navigateur. Le banc dépose un titre piégé et vérifie qu'il
ressort inerte.

### Le trou que ce travail a fermé

La page de vérification imprimée sur les bordereaux était atteignable par
`/verifier/1`, `/verifier/2`, `/verifier/3`… Trente requêtes suffisaient à
recenser un service entier, avec pour chacun la référence, l'intitulé, les
visas et le bouton de téléchargement. L'adresse porte désormais la référence
et un **cachet** de huit caractères (`HMAC-SHA256` tronqué, clé tirée une fois
par base et conservée dans la table `secrets` — donc sauvegardée avec les
fichiers) :

```text
https://ged.example.ga/verifier/0432%2F2026%2FSGG?c=ig7g5w73
```

Sans cachet, avec un cachet faux, ou avec le cachet d'une autre référence :
404. L'identifiant seul n'ouvre plus rien.

La clé est dans la base, non dans le code : restaurer une sauvegarde suffit à
préserver les liens et les bordereaux déjà distribués. Si la clé est perdue,
les anciens cachets cessent d'être vérifiables — mais rien n'est divulgué.

### L'adresse reste courte

Le cachet porte sur une **référence courte** : `reference_courte()` extrait
le numéro officiel de l'intitulé (`Courrier arrivé n° 0432/2026/SGG` →
`0432/2026/SGG`), que `find_by_reference()` retrouve ensuite. Sans cela,
l'adresse d'un courrier enregistré sous son objet mesurait 74 caractères et
finissait tronquée dans le PDF, donc invérifiable.

### Ce que le lien ne fait pas

**Il ne donne pas accès au dossier**, seulement à la pièce : pas de parcours
de l'arborescence depuis un lien ouvert.

**Il ne remplace pas une pièce jointe pour un document interne.** Si la pièce
est confidentielle, la voie est `/document/{id}` — une session, pas une
adresse publique. Un lien permanent sur un document confidentiel serait une
prise de risque, pas un service.

**Il ne sert pas à partager temporairement.** Pas d'expiration, donc pas de
« lien qui se ferme tout seul » : pour cela, c'est le circuit de validation
qui compte, pas l'adresse. La révocation manuelle est le seul retrait, et
c'est suffisant puisque chaque consultation est consignée dans l'audit.

## L'accusé part : le relais, et les garde-fous

**Le problème.** Un accusé de réception qui ne part pas est pire que pas d'accusé du tout :
l'expéditeur croit son dossier en circuit, ne relance pas, et s'étonne trois semaines plus
tard qu'il soit resté dans une file. Le prototype composait le message et ne l'envoyait pas.
`pilot/smtp_out.py` ferme la boucle, `pilot/test_smtp.py` le prouve contre un relais simulé.

### Ce qui part, et quand

| Situation | Accusé |
|---|---|
| pièce reçue et enregistrée | **part** avec les références, dans la minute |
| message reçu **sans pièce** | **part** aussi : « rien à enregistrer », sans inventer de référence |
| message rejoué (même Message-ID) | **ne repart pas** — un message, un accusé |
| expéditeur `no-reply@`, `postmaster@`, `bounce` | **retenu**, motif consigné |
| message marqué `Auto-Submitted` / `Precedence: bulk` | **retenu** (c'est un répondeur ou une liste) |
| interrupteur d'administration coupé | **retenu**, motif consigné |
| relais injoignable, mot de passe refusé | **échec** puis **reprise automatique** (5 min → 1 h → 6 h → 24 h) |
| adresse invalide, domaine réservé | **échec définitif**, pas de reprise inutile |

### Les garde-fous, et pourquoi ils ne sont pas optionnels

Un répondeur d'absence répond à l'accusé ; l'accusé répond au répondeur. La boucle tourne
jusqu'à ce que le domaine soit en liste noire — et c'est l'administration entière qui perd
sa messagerie, pas seulement la GED. Trois règles l'évitent :

1. **On ne répond pas à une machine.** `no-reply@`, `postmaster@`, `mailer-daemon@`,
   `bounce*@`, les domaines de liste : refus, motif consigné.
2. **On respecte les en-têtes de robot.** `Auto-Submitted` (RFC 3834), `Precedence: bulk`,
   `X-Autoreply` : un message qui se déclare automatique ne reçoit rien.
3. **On ne s'écrit pas à soi-même**, et on déclare nos propres accusés
   `Auto-Submitted: auto-replied` — sinon un autre serveur nous répondrait.

### Le réglage : sans redémarrage

```
KELI_SMTP_HOTE=smtp.exemple.ga     # ou, mieux, l'écran d'administration
KELI_SMTP_PORT=587
KELI_SMTP_SECURITE=starttls        # ou tls (465), auto
KELI_SMTP_UTILISATEUR=...
KELI_SMTP_MOTDEPASSE=...
KELI_SMTP_EXPEDITEUR=contrats@ged.entreprise.ga
```

Le relais se règle aussi **depuis l'onglet Boîte aux lettres**, réservé à l'administration :
il est enregistré en base et s'applique à l'accusé suivant, sans redémarrer le service. Un
mot de passe laissé vide dans le formulaire ne l'efface pas.

### La sécurité n'est pas négociable

`starttls` est demandé dès que le serveur l'annonce ; s'il ne le fait pas, **l'envoi échoue**
plutôt que de continuer en clair. Un port 465 bascule en TLS direct. Un certificat refusé
est un échec, pas un avertissement. `KELI_SMTP_SECURITE=clair` existe pour un relais de test
sur la boucle locale, et pour lui seul.

### La file de reprise : un échec n'est pas une impasse

Un relais tombe, un mot de passe change, une liaison 4G saute pendant l'envoi. Sans file, ces
accusés seraient perdus — et c'est précisément le moment où l'expéditeur appelle.

Le travailleur (`_boucle_reprise`) balaie la file chaque minute. Les délais sont **croissants** :

| Tentative | Délai après l'échec |
|---|---|
| 1 | 5 minutes |
| 2 | 1 heure |
| 3 | 6 heures |
| 4 | 24 heures |
| au-delà | abandonné, consigné (`accuse_abandonne`) |

Croissants parce qu'un relais en panne ne se répare pas en martelant : c'est ainsi qu'on se fait
classer en indésirable. Quatre tentatives parce qu'un incident d'un quart d'heure ne doit pas
coûter un accusé.

**Tout n'est pas repris.** Une adresse invalide, un domaine réservé, un relais qui n'annonce pas
STARTTLS : ce qui ne peut pas guérir n'est pas retenté. Une requête vers un destinataire qui
n'existe pas, répétée cinq fois, abîme la réputation du domaine pour rien.

**Le réglage du relais débloque la file.** L'administrateur qui configure son relais ne doit pas
attendre 24 heures : les accusés en attente passent à « dû maintenant » et partent à la passe
suivante. C'est le cas d'usage principal — on installe, on n'a pas encore de relais, les accusés
s'accumulent, on le règle, tout part.

**À la main aussi.** `POST /api/accuses/reprendre` (tout) et
`POST /api/accuses/{message-id}/renvoyer` (un seul), réservés à l'administration. Le second est
le geste de l'agent qui vient de corriger une adresse.

### Ce que l'écran dit à l'agent

Chaque fiche porte la trace : « accusé envoyé · direction@ogooue.ga · 2 déc. 14:27 », ou
« accusé non parti » avec le motif. L'agent qui reçoit l'appel « je n'ai rien reçu » répond
sans ouvrir un journal. Et il ne renvoie pas le message « pour être sûr » — ce qui créerait
le doublon que l'idempotence évite.

## Le greffier : l'agent qui remplit les champs à la place de l'agent

Un bureau d'ordre reçoit un courrier, le lit, et retape dans la GED ce qu'il vient de lire :
le numéro officiel, la date, le correspondant, le montant. Trois minutes par pièce, deux
cents pièces par mois — une journée par mois passée à recopier ce qui est déjà écrit sur le
document, avec les fautes de frappe qui rendent la recherche inopérante.

Le greffier lit le texte que l'OCR a extrait et **propose**. Il ne décide jamais.

### Ce qu'il propose, et ce qu'il ne propose pas

| Champ | D'où il vient | Confiance type |
|---|---|---|
| Type de pièce | mots du document (« facture », « circulaire », « demande ») | 50–90 % |
| Référence officielle | `n° 0432/2026/SGG`, `2026-118`, `89/ANINF/2026` | 85 % |
| Date | « Libreville, le 4 novembre 2026 », `04/11/2026`, `2026-11-04` | 75–90 % |
| Montant | le montant **désigné comme total**, pas la TVA ni la caution | 55–85 % |
| Correspondant | en-tête de l'émetteur, ou expéditeur du courriel | 40–95 % |

Ce qu'il ne propose pas est aussi important : **aucun champ n'est inventé**. Si le texte ne
contient pas de montant, il n'y a pas de montant. Un champ vide se remplit plus vite qu'une
erreur ne se corrige.

Chaque proposition porte **la ligne du document qui la justifie**, montrée à côté de la
valeur. C'est le point central : sans preuve affichée, « accepter » serait un pari, et un
pari se perd un jour de fatigue. Le pourcentage dit la confiance dans la **règle**, pas une
probabilité — 55 % sur le correspondant signifie « l'en-tête est probable, vérifiez ».

### Le doublon qu'un SHA-256 laisse passer

Le dépôt calcule déjà un SHA-256 par fichier : il attrape le fichier déposé deux fois. Il ne
dit rien de deux **scans du même courrier**, faits par deux scanners différents — le même
document, deux empreintes, deux fiches, deux circuits de validation. Le greffier compare donc
le **texte** (sans accents, sans casse, sans espaces), et signale un « doublon probable » sans
décider. L'empreinte est calculée une fois par pièce, au moment de l'extraction, et indexée :
400 pièces se comparent en 0,2 ms.

### L'acte d'acceptation

`GET /api/records/{id}/propositions` calcule et sert les propositions.
`POST /api/records/{id}/propositions` applique **ce que l'agent a coché** — rien d'autre.
Trois garde-fous, dans cet ordre :

1. **Le serveur recalcule.** Les propositions sont recalculées à partir du texte, pas reprises
   du corps de la requête : un client ne peut pas imposer une valeur. On s'en est assuré au
   banc en tentant d'envoyer `{"montant": 999999}` — c'est 12 500 000, calculé, qui est
   appliqué.
2. **Les champs protégés le restent.** `reference` (notre numérotation), `title`,
   `classification`, `status` ne sont pas applicables : le greffier écrit des champs
   descriptifs, il ne reclasse pas une pièce.
3. **L'acte est tracé.** Chaque application écrit une entrée `assist` au journal, avec le nom
   de l'agent qui a accepté et, pour chaque champ, *avant → après (règle)*. On peut répondre,
   six mois plus tard, à « qui a saisi cette date, et sur quelle base ».

### Le connecteur distant : coupé, et il faut le vouloir deux fois

`llm.py` existe pour ce qu'une expression régulière ne sait pas faire : lire une lettre
manuscrite transcrite, qualifier une demande formulée à la main, résumer. **Il est
désactivé** et le restera sans un acte d'administration explicite.

Activer ce connecteur envoie **le texte intégral des pièces** — données personnelles
comprises — à un tiers. C'est une décision d'administration, pas un réglage de confort :

* la loi gabonaise **025-2023** encadre les transferts de données hors du territoire ;
* une pièce « confidentiel » qui sort du serveur y a été envoyée sans que l'agent qui l'a
  déposée le sache ;
* le tiers peut changer ses conditions, son modèle, son pays d'hébergement.

Quatre règles, écrites dans le code plutôt que dans un manuel :

1. **Rien ne sort sans deux actes.** Pas d'URL par défaut, pas de fournisseur implicite :
   `KELI_LLM_URL` **et** `KELI_LLM_ACCORD=1`. L'une sans l'autre ne fait rien.
2. **Les pièces confidentielles ne sortent jamais**, même avec l'accord. Le tri se fait dans
   `peut_sortir()`, pas chez l'appelant : un appelant qui oublierait la règle ne peut pas la
   contourner par erreur.
3. **Afficher une fiche n'envoie rien.** Le modèle distant n'est consulté que si la requête
   le demande (`?distant=1`). Sans cette condition, ouvrir un dossier aurait suffi à
   transmettre son texte — à l'insu de l'agent qui le consultait.
4. **Ce qui n'est pas cité est écarté.** Un champ factuel sans citation retrouvée dans le
   texte est supprimé de la réponse, pas rétrogradé : une date inventée à 35 % de confiance
   reste une date que quelqu'un cliquera un jour de fatigue. Au banc, le faux modèle qui
   invente « 15 janvier 2027 » ne voit pas sa date arriver jusqu'à l'écran.

Un modèle **local** (ollama, vLLM sur la même machine) ne fait sortir aucune donnée : il
n'exige pas l'accord de transfert. Il reste coupé par défaut, parce qu'il faut l'installer —
et il ne reçoit pas les pièces confidentielles pour autant.

### Le banc le vérifie

Le contrôle « aucune sortie réseau » ne regardait que `app.py`. Comme le noyau importe
désormais `llm.py`, qui sait ouvrir une connexion, ce contrôle serait passé **faussement**.
Il a été complété : `llm.py` est le seul module sortant, il est inerte sans réglage, et
aucune des deux variables n'a de valeur par défaut. Cinq contrôles couvrent le connecteur
(muet, accord requis, confidentiel retenu, local sans accord, local sans confidentiel).

## Les échéances : ce qui est en retard, et sur quoi commencer

Un bureau d'ordre ne perd pas ses courriers : il les laisse attendre. Une demande d'agrément
arrive, elle est enregistrée, elle entre dans un circuit — et trois semaines plus tard personne
ne sait plus qu'elle attend une réponse depuis trois semaines. Ce n'est pas une défaillance du
logiciel, c'est une absence de mesure : la fiche dit « en traitement », elle ne dit pas
« depuis 47 jours ».

Deux choses, et elles n'ont pas la même nature :

| | Nature | Ce qu'on peut en faire |
|---|---|---|
| **Le contrôle** | un fait | le délai est dépassé, la date le prouve. On ne le discute pas, on le traite |
| **La priorité** | un jugement | des facteurs pesés. Un chef de service qui n'est pas d'accord corrige un facteur |

Le module les rend séparément, et c'est délibéré. Un tableau qui mélange les deux produit un
score que personne ne peut contester ni corriger — donc que personne n'utilise.

### Ce qui mesure le retard, et ce qui le fausse

`updated_at` change à **chaque** modification : une pièce bloquée depuis trois mois paraît
fraîche dès que quelqu'un lui applique un champ. Le retard se mesure donc sur
`entree_etat_le` — l'entrée dans l'**état courant**, pas dans la fiche. Une pièce qui a
attendu trois semaines à l'enregistrement puis est passée en instruction n'a pas un mois de
retard : elle a quinze jours à son étape.

Deux contrôles du banc vérifient cette distinction : une transition remet le chronomètre à
zéro, une application de champ **ne le remet pas**.

Trois états, jamais confondus :

- **dépassé** — le délai est franchi (le jour même du délai, ce n'est pas encore un retard) ;
- **échéance proche** — les cinq derniers jours. C'est le seul moment où l'on peut encore
  agir, et c'est ce qu'un tableau qui ne parle que de retards ne montre jamais ;
- **inconnu** — pas de date mesurable. On le dit. Un silence ne doit jamais passer pour une
  bonne nouvelle.

### La priorité s'explique, elle ne s'impose pas

Le score est la **somme de ses facteurs**, tous affichés :

| Facteur | Poids | Ce qu'il traduit |
|---|---|---|
| classification | 8 à 40 | une pièce confidentielle circule moins, donc plus mal |
| retard | 0 à 40 | ce qu'il y a de trop, pas l'ancienneté totale |
| échéance proche | 10 | ce qui bascule aujourd'hui demande un geste |
| expéditeur | 12 à 25 | cabinet, ministère, cour des comptes : délai imposé par la hiérarchie |
| enjeu | 8 à 20 | mise en demeure, contentieux, recours, « sous huitaine » |

Le retard est **plafonné** à 40 : une pièce oubliée trois ans ne doit pas écraser tout le
reste du tableau. Et un dépassement d'un jour vaut zéro point — c'est un arbitrage, pas un
bug, donc l'écran le dit : *« trop peu pour changer l'ordre de la file »*.

Le tri applique le retard **une seule fois** (il est déjà dans le score). Le compter aussi
comme clé secondaire l'aurait appliqué deux fois et aurait écrasé les autres jugements :
une pièce confidentielle à 15 jours de retard passait derrière une pièce interne à 26. Bug
trouvé en écrivant le tri, corrigé, et le raisonnement est dans le code.

### Les délais appartiennent à l'administration

Ce ne sont pas des constantes du logiciel. Ils sont réglés par type de pièce, dans l'écran,
par l'administrateur seul, et **chaque changement est tracé** :

```
admin · delais_reglage · courrier 15→10 j — 2 pièce(s) en retard après réglage
```

Raccourcir un délai fait apparaître d'un coup une dizaine de pièces « en retard ». Ce n'est
pas un effet de bord, c'est la conséquence voulue d'une décision — à condition de pouvoir
dire qui l'a prise et quand. Les valeurs refusées (0 jour, 400 jours, non-entier) sont
renvoyées avec leur motif, jamais appliquées en silence.

### Mesures

| Opération | 2 000 pièces |
|---|---|
| `controle()` — qui est en retard | **8 ms** |
| `a_traiter()` — la file priorisée | **17 ms** |

### Deux défauts corrigés en chemin

**Le tri comptait le retard deux fois.** Trouvé en relisant, pas par le banc — il n'y avait
pas encore de test sur l'ordre. Le banc en a maintenant.

**La démonstration ne montrait jamais l'état « échéance proche ».** Les âges des pièces de
démonstration (0, 3, 12, 22, 41 j) tombaient tous hors de la fenêtre des cinq derniers
jours. Une démo qui n'affiche que deux de ses trois états laisse croire que le troisième
n'existe pas. Corrigé : 0, 3, 13, 22, 41.

## Les pièces annoncées, jamais arrivées

« Vous trouverez ci-joint la demande d'agrément, l'avis de la commission et le plan de
financement. » Trois pièces annoncées, deux jointes. Personne ne s'en aperçoit : le dossier
est enregistré, il avance, et l'instruction bloque deux semaines plus tard sur une pièce
qu'il faudra redemander — en ayant entre-temps perdu le fil de qui l'avait promise.

C'est le contrôle que le module d'échéances ne pouvait pas rendre : il mesure le temps passé,
pas ce qui manque dès le premier jour.

### Trois niveaux, et le refus de conclure

Le contrôle lit le corps du message, compte ce qu'il annonce, compare à ce qu'il porte. Le
résultat n'est jamais « il manque quelque chose » : il est l'un des trois.

| Niveau | Quand | Ce qui est écrit |
|---|---|---|
| **certain** | le message cite les pièces jointes et énumère des pièces nommées | la pièce manquante est nommée, la phrase est citée |
| **probable** | une formule d'envoi (« je vous adresse… ») énumère, sans mention des pièces jointes | le dossier est signalé, sans affirmer |
| **douteux** | autant de pièces que d'annonces mais des noms qui ne se correspondent pas — ou une mention vague | « renommage probable », « rien à compter » |

Un dossier **certain** apparaît comme *pièce manquante*. Un dossier **probable** ou
**douteux** apparaît comme *à vérifier*. Un dossier où tout est là n'apparaît pas : une table
qui contient tous les messages ne se lit plus, et une alerte permanente n'est plus une alerte.

### Le piège : compter des personnes

« Copie à Monsieur le directeur, chef de service et secrétaire général. » est une énumération
parfaite — de destinataires, pas de pièces. Le contrôle ne se déclenche que sur une mention
qui parle de pièces jointes ou un verbe d'envoi ; une énumération de fonctions ne l'allume
pas. C'est le cas que le banc fige en premier, parce qu'un faux positif ici discrédite tout
le reste.

Même raison pour le renommage : un cabinet qui envoie `scan_001.pdf`, `scan_002.pdf`,
`scan_003.pdf` pour trois pièces annoncées n'en a oublié aucune. Le contrôle compte trois
annonces, trois pièces, et constate que **les noms ne se correspondent pas** — il dit
« douteux », il ne dit pas « manque ». La comparaison porte sur les mots utiles des deux
côtés (seuil 0,5) ; le nombre de pièces n'est qu'un filet de sécurité.

### Le contrôle ne bloque jamais l'ingestion

Un courriel refusé à l'entrée ne se contrôle plus, et l'agent qui voit son courrier bloqué
apprend à contourner l'outil — par un autre canal, où plus rien n'est contrôlé. La pièce
entre, le manque se signale **à côté**. La contrepartie est assumée : le contrôle avertit, il
ne protège pas.

Le signalement arrive au moment de l'import (l'agent peut encore réclamer la pièce), reste
dans la file de l'onglet « Boîte aux lettres », et se tranche :

- **Confirmer le manque** — le bureau d'ordre constate l'absence. C'est un fait administratif,
  il fonde la relance.
- **Fausse alerte** — la machine s'est trompée. C'est la seule mesure de la qualité du
  contrôle, et le seul moyen de le corriger.

Les deux décisions sont tracées au journal (`annonce_manquante`, `annonce_confirmee`,
`annonce_infirmee`). Un contrôle dont on ne compte pas les erreurs ne s'améliore jamais.

### L'historique : ce qui a été tranché reste lisible

Un dossier tranché ne disparaît pas. Il **descend** dans la même liste, sous les dossiers qui
attendent encore, et il garde tout :

```
Dossier d'agrément SILVERSTAR LOGISTIC SARL
Manque confirmé le 2026-12-03 par marie
le plan de financement
```

Trois décisions de conception se cachent derrière ces quatre lignes.

**Le statut et la décision ne sont pas la même chose.** Un manque confirmé reste un dossier
`manquante` : la pièce n'est toujours pas arrivée. Seule la décision change (`confirmee`), et
c'est elle qui sort le dossier de la file d'attente. Les confondre faisait exactement ce que
l'historique devait empêcher — confirmer un manque effaçait le nom de la pièce qui manquait.

**Une décision ne se reprend pas ici.** Un dossier déjà tranché renvoie `400` avec le nom de
qui l'a tranché. Revenir sur une décision est un acte d'audit, pas un double clic : l'écran
retire les boutons, le serveur le refuse, et le journal garde la trace.

**L'ordre est calculé par le serveur** (`decision IS NULL` d'abord, puis du plus récent au
plus ancien). L'écran reçoit 20 lignes déjà triées : il n'a pas à décider quels dossiers
méritent d'être vus quand l'historique devient long.

Une ligne de conduite, enfin : les **compteurs sont cloisonnés comme les listes**. Savoir
qu'un dossier confidentiel est incomplet, c'est déjà savoir qu'il existe. Un lecteur ne voit
ni le dossier, ni le compte qui le trahirait.

### Mesures

| Opération | 2 000 annonces en base |
|---|---|
| `controler()` — un courriel à l'entrée | **0,1 ms** |
| `etat()` — les compteurs de la carte | **0,5 ms** (1,8 ms cloisonné) |
| `liste_annonces(100)` — la file triée | **1,0 ms** |

Le coût est négligeable devant l'ingestion elle-même (3,2 ms/document). Le contrôle lit le
corps du message, jamais l'objet : un objet « pièces jointes » sans pièce est un piège
courant, et un objet ne prouve rien.

Un chiffre qu'il faut lire correctement : au **premier** appel, `controler()` met 1,2 ms
parce que Python compile les expressions régulières du module. Les appels suivants tombent à
0,1 ms. Citer le premier chiffre comme un coût par courriel aurait été un abus de langage —
d'où la ligne ci-dessus, qui donne le régime établi, et celle-ci qui dit l'amorçage.

### Défauts corrigés en chemin

**Le cas le plus grave était muet.** Un message qui annonce trois pièces et n'en porte
**aucune** emprunte la branche « reçu, sans suite » — celle qui n'enregistre aucun document.
Le contrôle n'y était pas branché : le dossier le plus incomplet était le seul à ne rien
signaler. Trouvé en testant le chemin complet, pas la fonction.

**Le verdict « douteux » était jeté.** Le renommage probable arrivait bien au module, mais
la fonction d'enregistrement ne rangeait que les certitudes et les soupçons nommés : le doute
disparaissait. Un contrôle qui ne rend que ses certitudes cache sa couverture.

**« Annexe » était tenu pour un mot vide.** Une pièce peut s'appeler « l'annexe » — c'est même
un nom courant. Le mot figurait dans la liste des mots de remplissage, si bien que
« l'annexe » ne se rapprochait d'aucun fichier : la pièce jointe `annexe.pdf` était déclarée
manquante. Trouvé par un contrôle du banc qui envoyait précisément une annexe.

### Trois défauts corrigés en ajoutant l'historique

**Confirmer un manque effaçait le manque.** Le statut servait à la fois d'état du dossier et
de décision : le passer à `confirmee` faisait sortir le dossier de la file — et l'historique
n'avait plus le nom de la pièce à réclamer. La colonne `decision` sépare les deux, et la
migration récupère les décisions déjà prises depuis l'ancien statut.

**Le tri remontait les dossiers tranchés en tête.** Il testait `statut IN ('manquante',
'a_verifier')`, or un manque confirmé garde ce statut : il restait premier. Le tri porte
maintenant sur `decision IS NULL`.

**L'API rendait `manquantes` sous deux formes.** Liste dans la file, chaîne JSON dans la
réponse de la décision. Trouvé par un contrôle qui comparait la pièce après confirmation —
c'est le genre d'incohérence qu'un client finit toujours par rencontrer.

## Les relances : ce qui reste dû, et qui parle au nom du service

Le contrôle des annonces constate un manque. Il écrivait, noir sur blanc : *« il ne relance
personne : il signale, l'agent décide. »* Ce module est la suite — et il commence par une
distinction que les tableaux de bord confondent :

| | Qui doit quelque chose | Ce qu'on fait |
|---|---|---|
| **une pièce annoncée et absente** | le correspondant | on lui écrit, à lui |
| **un dossier qui n'a pas bougé** | le service | on ne s'écrit pas à soi-même : on signale |

Les confondre produirait le pire des deux : un courriel poli au ministère pour lui reprocher
notre propre retard. Le module ne rend donc jamais « à relancer » : il rend **à qui**, **quoi**,
**depuis quand**, et sur quel canal.

### Il prépare, l'agent envoie

`relances.py` **n'envoie rien**. Il compose la lettre, la justifie, la chiffre. L'envoi est un
acte distinct, décidé par un agent, tracé à son nom. Ce n'est pas une pudeur : une relance
part au nom du service et engage sa parole. Un logiciel qui écrit tout seul à un ministère
finit par écrire à tort — et plus personne ne lit ses lettres. On peut donc auditer ce module
ligne à ligne sans qu'aucun envoi n'y soit possible.

L'écran suit la même ligne : on clique « Lire la lettre », la lettre s'affiche, puis — et
seulement alors — « Envoyer la relance ».

### Ce que la lettre dit, et ce qu'elle refuse de dire

Elle nomme la pièce manquante, cite la référence du dossier, et dit depuis combien de jours
on attend. Elle ne résume pas le dossier, ne cite pas le corps du message d'origine (il peut
contenir du confidentiel), et **ne menace pas** : un « dernier rappel » administratif reste
une lettre polie quand le service n'a pas de base légale pour autre chose, et le pilote n'en
a pas.

L'accord du pronom est un détail qui compte : une pièce se transmet, deux se transmettent.
Une relance administrative qui accorde mal fait douter du reste — c'est un contrôle du banc.

### Trois refus avant l'envoi, et leurs raisons

- **le manque doit avoir été confirmé** — relancer sur un dossier « à vérifier », c'est
  réclamer une pièce qu'on n'a pas constatée absente ;
- **il faut une adresse** — on n'invente pas de destinataire, et on n'écrit pas « à qui de
  droit » ;
- **il faut un relais configuré** — refuser *avant* de composer évite une trace d'échec qui
  n'apprend rien.

Un quatrième, moins visible : **le cloisonnement vaut pour la lettre**. La liste des relances
était filtrée par habilitation, l'aperçu ne l'était pas — un lecteur pouvait lire l'objet et la
pièce manquante d'un dossier confidentiel, et le relancer. Trouvé en relisant la route, pas
par le banc ; trois contrôles le figent maintenant.

### L'en-tête qui mentait

Une relance héritait de `Auto-Submitted: auto-replied`, l'en-tête des accusés. C'est faux — une
relance est écrite et signée par un agent — et dangereux : certains serveurs filtrent justement
ces messages-là, si bien que c'est la relance sérieuse qui finissait en indésirable. Les
relances portent `X-KELI-Relance` et **pas** `Auto-Submitted` ; un contrôle le vérifie sur le
message réellement reçu par un faux relais.

### Deux défauts trouvés en branchant l'écran

**L'accusé n'était pas le seul à pouvoir doubler.** `chargerVues` injectait `vues.js` sans
mémoire de l'appel en cours : deux onglets ouverts avant la fin du chargement posaient les
écouteurs **deux fois**, et un clic sur « Envoyer » aurait envoyé deux relances. Latent
depuis le découpage de l'interface ; corrigé par une file d'attente.

**Un compteur qui ne correspond à aucune ligne.** L'état annonçait « 1 dossier à relancer » et
l'écran n'affichait rien : le dossier existait, mais son délai n'était pas écoulé. `dues`
compte désormais ce qui est réellement dû, `en_attente` ce qui patiente — et un dossier trop
récent s'affiche avec son délai, sans bouton.

### Le plafond de poids a changé de question

Le banc mesurait « tous les écrans confondus, < 26 Ko ». Aucun agent n'ouvre les neuf onglets
dans une session : ce chiffre ne correspondait à aucune situation réelle. Il avait été porté
deux fois (22 → 26 Ko), et la troisième fois aurait été un signal — d'où la décision de
changer la question plutôt que le chiffre.

Ce qui se mesure désormais, et qui décide de l'expérience :

| Mesure | Aujourd'hui | Plafond | Pourquoi |
|---|---|---|---|
| **Ouverture** — ce que paie chaque agent | **19,6 Ko** | < 22 Ko | 18 s à 10 kbit/s |
| **Premier écran consulté** — `vues.js` une fois | **26,7 Ko** | < 29 Ko | ~24 s en 2G en fin de couverture |
| Somme des écrans | 26,7 Ko | < 40 Ko | garde-fou, pas un critère |

Le plafond du premier écran n'a pas été choisi pour laisser passer le chiffre du jour : c'est le
seuil du support physique dégradé. Et pour y arriver, les cinq fonctions d'onglets secondaires
(tableau, parapheur, lecteur réseau, taxonomie) ont quitté `app.js` pour `vues.js` — elles y
étaient restées par oubli, exactement l'erreur que le découpage précédent avait corrigée. Effet
mesuré sur ce que paie réellement l'agent : **21,1 → 19,6 Ko à l'ouverture**.

### Mesures

| Opération | Résultat |
|---|---|
| `rediger()` — composer la lettre | **0,003 ms** |
| `niveau_relance()` — décider si c'est dû | 0,0002 ms par appel |
| `pieces_dues()` — la file, cas courant (aucun manque confirmé) | **0,1 ms** |
| `pieces_dues()` — la file, 1 519 dossiers confirmés sur 2 000 | **8,8 ms** |

Le dernier chiffre mérite d'être lu : il mesure un cas qui n'arrive pas — une base où trois
quarts des annonces auraient été confirmées par un agent. Il dit ce que coûte la file quand
elle grossit, et il reste sous les 10 ms. Le cas courant est le premier.

### Ce que le contrôle ne sait pas faire

Il ne comprend pas le français : il reconnaît des formes. « La demande, signée par le
directeur, et l'avis » se découpe en deux au lieu d'une — c'est la raison d'être des niveaux
de certitude, pas un défaut à corriger par plus de règles. Il ne lit pas les pièces jointes
pour vérifier qu'elles contiennent ce que leur nom promet. Et il ne relance personne : il
signale, l'agent décide.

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
- **Extraction de texte synchrone seulement si triviale, le reste au travailleur.**
  La couche texte d'un PDF est lue au dépôt (instantanée) ; l'OCR des scans part à la
  file et se fait la nuit. Un agent derrière une liaison lente n'attend jamais une
  conversion — voir « Le texte des pièces, lu sans qu'on attende ».

## Ce que le pilote ne fait pas

Gestion de versions fine, coffre de signatures qualifiées, OCR de **documents manuscrits**
(Tesseract ne sait pas lire une écriture), records management certifié DoD 5015.2,
fédération avec des systèmes tiers. Côté courrier : signature DKIM (elle relève du relais),
relève des messages déjà lus, rendu HTML. Voir la section 5.3 du document principal pour la
liste complète et les raisons.

Côté greffier, une limite qu'il faut nommer : il **ne comprend pas** — il ne qualifie pas
une demande, ne résume pas une lettre, ne devine pas une intention, et c'est justement ce
qui le rend vérifiable.

Côté contrôle, tout est livré : le retard, la priorité des échéances, les pièces annoncées
et jamais arrivées, et les relances qui en découlent. Ce qui reste hors du pilote est dit
plus haut — un annuaire, l'ancrage de la chaîne hors de la machine, le chiffrement au repos.

## Passer en production

Quatre choses manquent avant un déploiement réel :

1. **Annuaire** — remplacer le mot de passe local par LDAP/SSO, et **changer le mot de
   passe d'amorçage** (`KELI_ADMIN_PASSWORD`) ainsi que celui des comptes de démonstration.
   Le mécanisme de session est déjà en place ; seule la vérification du mot de passe change
   de source.
2. **Ancrage de la tête de chaîne** hors de la machine — sans quoi la détection d'altération
   protège contre l'accident et la fraude banale, pas contre un administrateur déterminé.
3. **Chiffrement au repos** — SQLCipher ou chiffrement du volume, selon la sensibilité.
4. **Travailleur OCR** — processus séparé, planifié la nuit, avec file d'attente persistante.
5. **Relais SMTP** pour les accusés : il se règle dans l'écran, mais il faut les
   enregistrements **SPF et DKIM** du domaine — sans quoi les accusés finissent en
   indésirables et l'expéditeur croit son dossier perdu.

Aucune de ces briques ne remet en cause l'architecture à un seul processus.
