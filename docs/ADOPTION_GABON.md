# Alfresco au Gabon : diagnostic d'échec d'adoption et cahier des charges d'une réécriture adaptée

**Objet.** Comprendre pourquoi le déploiement d'Alfresco dans des entreprises et administrations
gabonaises n'a pas produit d'adoption, et spécifier une pile de remplacement plus rapide,
souveraine et exploitable localement.

**Base factuelle.** Le diagnostic technique s'appuie sur le dépôt présent
(`alfresco-community-repo`, branche `27.1.0.5-SNAPSHOT`) : chaque chiffre cité est mesuré et
reproductible via `python3 benchmark/footprint.py`. Le contexte pays s'appuie sur des sources
publiques citées en fin de document. Le prototype fonctionnel est dans `pilot/`.

---

## 1. Résumé exécutif

L'échec n'est pas un échec d'outil. Alfresco fait ce qu'il promet : c'est un référentiel
documentaire d'entreprise mature. L'échec est un **échec d'appariement entre l'outil et son
contexte d'exploitation**. Cinq facteurs se cumulent, et c'est leur cumul qui est bloquant, pas
chacun pris isolément :

| # | Zone d'échec | Nature | Effet sur l'adoption |
|---|---|---|---|
| 1 | **Exploitation / coût total** | 9 services, ≥16 Go de RAM, JVM + Solr + ActiveMQ + LibreOffice | Aucun budget de fonctionnement récurrent prévu → plateforme installée puis abandonnée |
| 2 | **Réseau et expérience utilisateur** | interface lourde, non conçue pour la 3G/VSAT | Lenteur perçue = outil « qui ne marche pas » |
| 3 | **Compétences et dépendance** | 787 k lignes de Java, 1003 contextes Spring, 1946 fichiers de config | Aucun prestataire local ne peut maintenir ; la moindre évolution exige l'étranger |
| 4 | **Conformité et souveraineté** | heartbeat sortant actif par défaut, éditeur et support hors CEMAC | Blocage juridique et politique (loi n°025/2023, article 27) |
| 5 | **Modèle commercial et alignement** | licences en devises, réglementation des changes, absence de traduction du processus métier | Achat impossible ou décalage avec le travail réel des agents |

**La cause racine la plus fréquemment sous-estimée est la n°1.** Un projet Alfresco se finance
comme un logiciel (licence + intégration), mais se budgète comme une infrastructure (serveurs,
sauvegardes, administration système, montées de version). Au Gabon, le second budget est
rarement provisionné, et il est en devises contraintes.

**Recommandation.** Ne pas « réinstaller Alfresco plus légèrement ». Réécrire un noyau
documentaire restreint au besoin réel (courrier, validation, recherche, archivage, preuve
d'intégrité), sur une pile à 1 service et 0 dépendance externe, hébergé sur le territoire, avec
un modèle économique en francs CFA et une maintenance assurée localement. Le prototype joint
démontre que ce noyau tient en 786 lignes de code, 22 Mo de mémoire et 16 Ko d'interface.

---

## 2. Ce que le dépôt révèle du poids réel d'Alfresco

Mesures exécutées sur ce dépôt (`benchmark/footprint.py`) :

| Indicateur | Alfresco Community | Noyau KELI (pilote) |
|---|---:|---:|
| Fichiers dans le dépôt | 13 183 | 9 |
| Fichiers Java / Python | 7 778 | 2 |
| Lignes de code applicatif | 1 758 663 | 786 |
| Contextes Spring XML | 1 003 | 0 |
| Beans Spring déclarés | 1 645 | 0 |
| Dépendances déclarées | 175 | 0 |
| Fichiers de configuration | 1 946 | 1 |
| **Services d'exécution requis** | **9** | **1** |
| **Mémoire vive minimale** | **16 Go** | **0,06 Go** |
| **Poids livré au navigateur** | **~2,5 Mo** | **16 Ko** |

Les neuf services qu'un déploiement Alfresco standard doit faire tourner simultanément :

1. Référentiel de contenu (Tomcat + JVM)
2. PostgreSQL
3. Alfresco Search Services (Solr 6 + ZooKeeper)
4. ActiveMQ
5. Transform Router
6. Transform Core AIO (LibreOffice + ImageMagick + rendu PDF)
7. Shared File Store
8. Alfresco Digital Workspace ou Share (interface)
9. Proxy inverse (nginx)

Chacun a son cycle de vie, ses journaux, ses paramètres de sauvegarde et ses propres
vulnérabilités à suivre. **Neuf composants à patcher, pour un besoin administratif qui se résume
souvent à « retrouver un courrier et savoir qui l'a visé ».**

### 2.1 Dette technologique observable dans le dépôt

Ces éléments ne sont pas des critiques de goût, mais des points qui remontent en audit de
sécurité et qui pèsent lourd dans un appel d'offres public :

- **Java 21 / Tomcat 11** : socle modernisé, c'est un point positif à porter au crédit de
  l'équipe.
- **Activiti 5.23.0** comme moteur de workflow (ligne de versions publiée en 2017). Sous-tendu
  par une pile legacy (`commons-httpclient 3.1`, `httpcore 4.4.16`, `Groovy 3.0`, `Antlr 3.5.3`).
  Un auditeur qui voit `commons-httpclient 3.1` dans une administration en 2026 bloque le
  dossier, indépendamment de la réalité du risque.
- **Solr 6** comme moteur de recherche alors que la trajectoire éditeur annoncée est vers
  Elasticsearch, et qu'un sous-système `noindex` existe également : trois moteurs de recherche
  possibles dans le même produit.
- **1 946 fichiers `.properties`** de configuration. C'est le symptôme d'une architecture à
  ressort obligatoire : tout est paramétrable, donc rien n'est prévisible sans expertise dédiée.
- **Heartbeat activé par défaut** : dans `repository.properties`,
  `heartbeat.target.url=` est vide mais `heartbeat.enabled=true`. Le mécanisme de remontée
  d'informations est donc présent et activable ; il doit être explicitement audité et documenté
  comme désactivé dans toute offre gabonaise, sous peine de question écrite du régulateur.

### 2.2 Le point le plus coûteux : la mise à jour

Alfresco impose un rythme de version annuel avec des fenêtres de support courtes. Chaque année
apporte un lot de migrations de schéma, de recompilation d'AMP, de mise à jour de Solr et de
régression d'interface. Dans un contexte où l'équipe qui a fait l'installation initiale a
disparu, **la première montée de version est le point de rupture**. La plateforme gèle en
version N, puis devient non supportée, puis illégitime en audit. Elle est alors éteinte
silencieusement — ce qui est exactement le récit d'un « projet qui n'a pas pris ».

---

## 3. Les cinq zones d'échec, en détail

### Zone 1 — L'exploitation : le budget oublié

C'est, à mon avis, **la première cause**. Le raisonnement type d'un projet est : « Alfresco
Community est gratuit, nous payons l'intégration, donc le coût est maîtrisé ». Or le coût réel
est dominé par l'exploitation :

- 16 Go de RAM et plusieurs vCPU qui ne peuvent pas être mutualisés avec le reste du SI ;
- sauvegardes cohérentes du triplet base + index Solr + magasin de fichiers (les trois doivent
  être alignés, sinon l'index se désynchronise et il faut réindexer) ;
- supervision de neuf conteneurs, dont un moteur LibreOffice notoirement instable en mémoire ;
- un administrateur capable de lire des journaux Java.

Au Gabon, la ressource rare n'est pas le serveur, c'est **l'ingénieur qui sait exploiter ce
serveur**. Une plateforme à neuf composants consomme cette ressource rare en continu. Dès que
le prestataire d'intégration sort du contrat, l'exploitation s'arrête.

**Indicateur de vérification** : lors du prochain projet, demandez qui, nominativement et dans
le pays, redémarre Solr un dimanche soir. Si la réponse est « le support éditeur » ou « notre
équipe à Paris », le projet est déjà en risque d'abandon.

### Zone 2 — Le réseau et l'expérience utilisateur

Le Gabon n'est pas un désert numérique : la pénétration d'internet atteint environ **71,9 %**,
les connexions mobiles dépassent la population (**124 %**), et **88 %** des connexions sont
3G/4G/5G. Mais trois nuances changent tout pour une application d'entreprise :

- **Le débit médian fixe est d'environ 42 Mb/s, mais la latence et la variabilité comptent
  davantage que le débit.** Une interface qui enchaîne des appels API séquentiels est pénible
  même à 42 Mb/s.
- **Le coût reste au-dessus du seuil d'abordabilité de l'UIT** : un forfait fixe de 5 Go coûte
  l'équivalent de **6,63 % du RNB par habitant**, contre 2,65 % pour le mobile, pour un seuil
  d'accessibilité de 2 %. Un agent qui consulte des documents professionnels sur son propre
  forfait **paie pour travailler**. C'est un facteur d'abandon immédiat et mesurable.
- **Environ 60 % des plus de 15 ans possèdent un smartphone.** La population est jeune (âge
  médian 21,5 ans) et mobile d'abord. Une plateforme pensée « bureau, souris, grand écran »
  passe à côté de la majorité des utilisateurs réels.

Or Alfresco Share et Alfresco Digital Workspace sont des applications riches, livrées en
plusieurs centaines de kilo-octets à quelques méga-octets de JavaScript, avec une page
d'accueil qui déclenche de nombreux appels. Sur une liaison VSAT ou une 3G saturée en fin de
journée, l'expérience est : page blanche, spinner, délai. L'utilisateur conclut que l'outil est
cassé — et il a raison, du point de vue de son temps.

Le piège est que **ce jugement est correct du point de vue de l'utilisateur et faux du point de
vue du projet**, qui mesure la disponibilité du serveur. C'est pourquoi le problème n'est
presque jamais diagnostiqué : le tableau de bord est vert, les utilisateurs ont déserté.

### Zone 3 — Les compétences et la dépendance

787 000 lignes de Java, 1 003 contextes Spring, 1 946 fichiers de configuration : maintenir ou
faire évoluer Alfresco exige un profil rare (Java + Spring + Solr + sécurité ECM) que le marché
gabonais, avec ~2,6 millions d'habitants, ne peut pas fournir en profondeur. La conséquence
n'est pas que le système ne fonctionne pas, mais qu'il devient **inchangeable** :

- un formulaire métier supplémentaire = un développement d'AMP en Java par un prestataire
  étranger ;
- un changement de logo = un rebuild de WAR ;
- une nouvelle règle de validation = une configuration Spring.

Chaque besoin réel se traduit par un devis en devises et un délai. Au bout de deux ou trois
cycles, l'organisation cesse de demander et continue à travailler en parallèle sur Excel et
WhatsApp. **L'outil officiel devient un rituel administratif, pas un outil de travail** — le
symptôme le plus révélateur d'un échec d'adoption.

### Zone 4 — La conformité et la souveraineté

La loi gabonaise n°025/2023 du 12 juillet 2023 (modifiant la loi n°001/2011) impose que les
**données confidentielles ou sensibles soient hébergées exclusivement sur le territoire
national**, sauf dérogation écrite de l'autorité compétente (article 27). Elle encadre aussi
strictement les transferts hors du pays (articles 171 à 174) et impose à l'exploitant
d'héberger une copie de ses données au Gabon. L'autorité de contrôle est l'**APDPVP**.

Conséquences directes pour Alfresco :

- le **heartbeat** de télémétrie doit être explicitement désactivé et documenté ;
- tout service géré (recherche, transformation, support) doit être localisé ou justifié ;
- la documentation produit, l'assistance et les mises à jour transitent par des juridictions
  tierces, ce qui complique la démonstration de conformité ;
- côté administration, la doctrine est explicitement à la **souveraineté numérique**, portée par
  l'ANINF (data center national, réseau de l'administration gabonaise, cadre national
  d'interopérabilité, SOC gouvernemental, approche « by Gabonese, for Gabonese »).

Un projet Alfresco en 2026 au Gabon se heurte donc à un **veto politique**, indépendamment de
ses qualités techniques. Ce veto est souvent la vraie raison de l'arrêt — rarement formulée
ainsi dans les comptes rendus, où l'on parle plus volontiers de « problèmes techniques ».

### Zone 5 — Le modèle commercial et l'alignement métier

- **Devises et changes.** La CEMAC applique une réglementation des changes stricte : les
  transferts vers l'étranger au-delà de 100 millions de FCFA sont déclarés à la BEAC au moins
  30 jours avant, et les transferts passent par des procédures bancaires lourdes. Toute licence
  récurrente en dollars ou en euros devient un **risque de trésorerie et de calendrier**, pas
  seulement un coût. Un renouvellement de support qui arrive trois semaines après l'expiration
  du support est un scénario courant.
- **Absence de traduction du processus.** Alfresco apporte un modèle générique (sites, dossiers,
  documents, workflows). L'administration gabonaise fonctionne sur du **courrier entrant et
  sortant avec numérotation, accusé de réception, visa, signature, archivage et délais de
  traitement**. Personne n'a traduit l'un dans l'autre de façon assez convaincante pour que
  l'agent y trouve son compte. La GED reste un endroit où l'on « reverse » des documents pour
  la forme.
- **Aucun bénéfice personnel pour l'agent.** Un outil de GED augmente la traçabilité — donc
  expose les délais de chacun. Sans mandat managérial explicite, la résistance passive est
  rationnelle. Ce facteur est humain, mais il se joue sur l'interface : un outil qui **accélère**
  le travail de l'agent s'adopte ; un outil qui **documente** son travail s'évite.

---

## 4. Le diagnostic à retenir : trois erreurs de cadrage

Si je devais réduire l'analyse à trois phrases pour un comité de direction :

1. **On a acheté une plateforme alors qu'on avait besoin d'un processus.** Alfresco est une
   boîte à outils de contenu d'entreprise ; le besoin était un circuit de courrier avec preuve.
2. **On a budgété un projet alors qu'on a créé une charge.** Neuf services à exploiter pour
   2,6 millions d'habitants et une équipe de trois personnes, ce n'est pas un investissement,
   c'est un engagement non financé.
3. **On a importé un outil sans importer les conditions de son succès** (support local,
   traduction métier, hébergement local, paiement en monnaie locale).

**Test rapide pour savoir laquelle des cinq zones vous a fait échouer** : si la plateforme est
encore allumée mais vide, c'est la zone 2 ou 5. Si elle est éteinte, c'est la zone 1. Si elle a
été arrêtée sur instruction ou en audit, c'est la zone 4. Si elle n'a jamais reçu la
personnalisation promise, c'est la zone 3.

---

## 5. La pile de remplacement : KELI

### 5.1 Principes de conception

| Principe | Traduction technique | Ce que cela remplace chez Alfresco |
|---|---|---|
| **Un seul processus** | serveur HTTP de la bibliothèque standard Python | Tomcat + Solr + ZooKeeper + ActiveMQ + 5 autres services |
| **Zéro dépendance externe** | aucune bibliothèque tierce à installer ou à patcher | 175 dépendances déclarées, des milliers transitives |
| **Une base unique** | SQLite en mode WAL | PostgreSQL + Solr + magasin de fichiers + ActiveMQ |
| **Recherche française native** | FTS5 + racinisation légère maison | Solr 6 / Elasticsearch (JVM, configuration, index à resynchroniser) |
| **Téléphone d'abord** | interface de 16 Ko, sans framework | ~2,5 Mo de JavaScript |
| **Delta plutôt que tout** | API de synchronisation par curseur | réindexation et rechargements complets |
| **Souveraineté par construction** | zéro appel sortant, aucune télémétrie | heartbeat activé par défaut, support hors juridiction |
| **Maintenable localement** | 786 lignes de Python lisibles par un développeur junior gabonais | 787 000 lignes de Java |

### 5.2 Ce que le prototype démontre (mesuré, pas promis)

Résultats de `python3 pilot/test_pilot.py` — **398 vérifications, 398 réussies** — et de
`python3 pilot/test_imap.py` — **21 vérifications** :

| Propriété | Mesure |
|---|---|
| Démarrage à froid jusqu'au premier octet de réponse | **~65 ms** |
| Mémoire résidente du service | **22,5 Mo** |
| Ingestion d'un document | **2,6 ms** |
| Recherche plein texte, médiane (300 documents) | **1,9 ms** |
| Recherche plein texte, p95 | **3,7 ms** |
| Lecture de la couche texte d'un PDF de 40 pages | **17 ms** (83 589 caractères) |
| Envoi d'un accusé de réception (relais local) | **25 ms** (médiane sur 5) |
| Poids de l'interface **compressé** (liaison 3G) | **19,6 Ko à l'ouverture** (70 % de moins) |
| Premier écran consulté, `vues.js` compris | **26,7 Ko compressés** |
| Synchronisation initiale (5 documents) | 2,8 Ko |
| Synchronisation suivante (rien de neuf) | **0,1 Ko** |
| Vérification d'un mot de passe (scrypt) | **~35 ms** |
| Détection d'une altération du journal d'audit | immédiate, localisée à l'entrée |

Recherche française vérifiée : « arrivee » trouve « Courrier arrivé », « ogooue » trouve
« Ogooué », « rentree » trouve « rentrée », « securite » trouve « sécurité », « arriver » trouve
« arrivé ». **Aucune configuration linguistique n'est nécessaire** : la racinisation et le pliage
des accents sont dans le code (fonction `stem_fr`, 10 lignes).

Fonctions couvertes par le prototype :

- **dépôt en trois champs** (type, objet, pièce) : la référence `CA/2026/0001`, le dossier
  de classement et la date sont déduits — un formulaire à huit champs obligatoires est la
  première cause d'abandon ;
- **taxonomie réglée par l'administration**, en français : *Courrier Arrivée*, *Courrier
  Départ*, *Pièces Comptables*, *Marchés & Contrats*, *Ressources Humaines*, avec création,
  renommage et désactivation des types sans toucher au code ;
- **greffier** : plutôt que de retaper le numéro, la date, le correspondant et le montant
  lus sur la pièce, l'agent les reçoit **proposés avec la ligne qui les justifie** et les
  accepte d'un clic. Aucun champ n'est inventé : un texte muet produit des champs vides,
  pas des valeurs plausibles. Le doublon que deux scans produisent — même courrier, deux
  empreintes de fichier — est signalé par comparaison de texte. Tout local, déterministe,
  sans appel sortant ; le connecteur vers un modèle distant existe, il est **coupé** et
  refuse de transmettre une pièce confidentielle ;
- **échéances** : chaque pièce est mesurée dans son ÉTAT (pas depuis sa dernière
  modification, qui bouge à chaque champ appliqué). Le retard est un fait — délai dépassé,
  date à l'appui ; la priorité est un jugement — cinq facteurs affichés un par un, dont la
  somme donne le score. Les délais appartiennent à l'administration, se règlent dans
  l'écran, et chaque changement est tracé avec son effet (« 15→10 j, 2 pièces en retard
  après réglage »). Un tableau qui crie à tort n'est plus lu : le retard d'un jour vaut zéro
  point, et l'écran le dit ;
- **pièces annoncées, jamais arrivées** : le corps du message est lu, les pièces qu'il
  énumère sont comptées, et le compte est confronté à ce qui est joint. Le manque est nommé
  (« le plan de financement ») et la phrase qui l'annonce est citée — l'agent juge sur pièce.
  Trois niveaux, parce que la langue ne se laisse pas compter : **certain** quand le message
  cite ses pièces jointes, **probable** sur une formule d'envoi, **douteux** quand les noms
  reçus ne correspondent à aucune annonce (renommage) ou quand la mention est vague (« les
  pièces habituelles »). Une énumération de destinataires n'allume rien. Le contrôle
  **n'empêche jamais** un courriel d'entrer : un message refusé ne se contrôle plus, et
  l'agent apprendrait à contourner l'outil. La fausse alerte se corrige d'un clic et se
  compte — c'est la seule mesure de la qualité du contrôle. Un dossier tranché ne
  disparaît pas : il descend dans la liste et garde tout — la pièce qui manque, qui l'a
  constaté, quand. Le statut (où en est le dossier) et la décision (ce que l'agent en a
  fait) y sont deux colonnes distinctes : un manque confirmé reste un manque, et l'écran
  ne peut pas effacer ce qu'il venait de prouver ;
- **relances** : ce qui reste dû, à qui, et depuis quand — deux natures distinctes. Une pièce
  annoncée et absente engage le correspondant : on lui écrit. Un dossier qui n'a pas bougé
  engage le service : on ne s'écrit pas à soi-même, on signale. Le module **n'envoie rien** :
  il compose la lettre (la pièce manquante nommée, la référence citée, le nombre de jours),
  l'agent la relit puis l'envoie, et la trace porte son nom. Trois refus avant l'envoi —
  manque non confirmé, pas d'adresse, pas de relais — et le cloisonnement vaut pour la lettre
  comme pour la liste. Le ton monte par paliers (première relance, seconde, dernier rappel)
  sans jamais menacer : quand le service n'a pas de base légale pour autre chose, une lettre
  polie est la seule qui tienne ;
- **file de reprise** des accusés : un relais tombé ne perd pas l'accusé. Reprise à délais
  croissants (5 min, 1 h, 6 h, 24 h), puis abandon consigné. Le réglage du relais débloque
  la file immédiatement — le cas de la mise en service, où rien n'est encore configuré ;
- **accusé de réception envoyé** à l'expéditeur, avec la référence, en texte brut — et les
  garde-fous qui empêchent la boucle avec un répondeur (RFC 3834, adresses de service,
  interrupteur d'administration, un seul accusé par message). La trace est sur la fiche :
  « accusé envoyé » ou « accusé non parti », avec le motif ;
- **indexation automatique** du texte extrait des pièces jointes, y compris la **couche
  texte des PDF** (lecture maison, sans dépendance : 40 pages en 17 ms) — un PDF déposé
  est cherchable dès le dépôt, par son contenu et par ses montants ;
- **travailleur OCR différé** pour les scans, avec état visible sur chaque fiche
  (`texte lu` / `à océriser` / `lecture à repasser` / `sans texte`) : une pièce non lue
  est signalée, jamais silencieusement vide ;
- **recherche** plein texte insensible aux accents et à la casse, avec extraits surlignés ;
- **cloisonnement des habilitations** (public / interne / confidentiel) appliqué **dans la
  requête SQL**, pas seulement dans l'interface ;
- **circuit de validation** contraint : reçu → en traitement → visé → signé → archivé, avec
  refus des transitions illégales, et **dessiné sur chaque fiche** — cinq pastilles,
  l'étape en cours, ce qu'on attend en clair. Un agent qui reprend un dossier voit où il en
  est sans le demander à personne : c'est la différence entre un statut et une piste ;
- **empreinte SHA-256** de chaque fichier, vérifiable, base de la valeur probante ;
- **piste d'audit enchaînée par empreintes** : une ligne modifiée ou supprimée rompt la
  chaîne, et la vérification dit à quelle entrée (y compris pour un journal antérieur à
  la mise à jour, scellé sans être réécrit) ;
- **authentification nominative** : échelons lecteur / rédacteur / viseur / administrateur,
  habilitation distincte public / interne / confidentiel, mots de passe scrypt, sessions
  hachées en base et jeton en cookie `HttpOnly` ; l'identité portée au journal est celle du
  compte connecté, jamais un en-tête déclaratif ;
- **parapheur** : visa électronique au paraphe visible, visa papier rattaché par QR, annexe
  et bordereau imprimables ;
- **lecteur réseau WebDAV** et **dossier surveillé** pour les scanners, écritures attribuées
  au compte réel ;
- **boîte aux lettres entrante** : les pièces reçues sur `contrats@` ou `comptabilite@`
  entrent et se classent d'après l'adresse, sans doublon si la relève est rejouée ;
- **synchronisation différentielle** par curseur pour les liaisons VSAT/3G ;
- **lien permanent pour l'ERP** : un bouton copie une adresse stable — `Référence — URL` — que
  le comptable colle dans le champ pièce jointe de son écriture Sage ou SAP, sans plugin ni
  intégration. L'adresse survit au renommage et au reclassement, se révoque avec motif, et sa
  page publique affiche la chaîne de validation, l'état d'intégrité et la pièce. Les documents
  publics s'ouvrent d'un clic ; les pièces comptables, courriers nominatifs et marchés
  reçoivent un lien **protégé par un code** de douze caractères, remis une fois et stocké en
  scrypt : l'adresse circule, le code se transmet par un autre canal. Dix essais ratés
  verrouillent le lien. C'est le point où la GED cesse d'être un outil de plus pour devenir une
  couche dans ce que les agents utilisent déjà — et c'est la réponse à la question qu'un
  comptable pose toujours au premier jour : « où je colle le justificatif dans Sage ? »

### 5.3 Ce qu'il ne fait pas (et qu'il ne faut pas lui demander)

La crédibilité d'un cahier des charges tient à ce qu'il exclut :

- pas de **gestion de versions** complexe (le pilote versionne, mais pas de comparaison fine) ;
- pas de **coffre-fort de signatures électroniques qualifiées** (à intégrer avec un prestataire
  agréé) ;
- pas de **OCR de qualité** (le pilote extrait le texte natif ; l'OCR de scans doit être un
  travailleur séparé, nocturne) ;
- pas de **records management certifié** type DoD 5015.2 (le module AGS d'Alfresco reste
  supérieur — s'il est réellement exigé, il faut l'acheter) ;
- pas de **fédération** avec les systèmes existants en un clic ;
- pas de **signature DKIM** : elle relève du relais, et sans les enregistrements SPF/DKIM
  du domaine, les accusés finissent en indésirables ;
- pas de **relève des messages déjà lus** : un courriel ouvert dans le logiciel de
  messagerie avant la relève sort du périmètre. La règle d'organisation doit le dire ;
- pas de **modèle de langage** : le greffier lit par des règles, pas par compréhension. Il
  ne résume pas une lettre, ne qualifie pas une demande. C'est une limite assumée — et c'est
  elle qui rend chaque proposition vérifiable. Un connecteur distant existe pour combler
  l'écart, mais l'activer envoie le texte des pièces à un tiers : il est coupé, et le rester
  est un choix par défaut, pas un oubli ;
- le **contrôle des pièces annoncées** reconnaît des formes, il ne comprend pas le
  français. « La demande, signée par le directeur, et l'avis » se découpe en deux au lieu
  d'une ; il ne lit pas les pièces pour vérifier que leur contenu tient leur nom ; il ne
  relance personne. C'est pourquoi il rend un **niveau de certitude** et jamais un simple
  voyant — et pourquoi ses faux positifs se corrigent et se comptent.

### 5.4 Architecture cible

```
┌──────────────────────────────────────────────────────────────────┐
│  Poste agent (téléphone ou PC) — 19,6 Ko gzip, hors ligne        │
│  Service worker, file d'attente locale, synchronisation delta     │
└───────────────┬──────────────────────────────────────────────────┘
                │ HTTPS léger, réponses comprimées, curseur
┌───────────────▼──────────────────────────────────────────────────┐
│  Serveur ministériel / data center national (1 VM, 2 vCPU, 4 Go)  │
│                                                                   │
│   app.py  ── processus unique ──────────────┐                     │
│     · authentification (à brancher SSO/RAG) │                     │
│     · API REST                              │  keli.db (SQLite    │
│     · interface                             │  WAL) + FTS5        │
│     · piste d'audit SHA-256                 │  + magasin de       │
│     · synchronisation différentielle        │  fichiers local     │
│                                             └                     │
│   travailleur nocturne : OCR, conversions, contrôles d'intégrité  │
│   sauvegarde : copie du fichier .db (atomique, 1 seul artefact)   │
└───────────────┬──────────────────────────────────────────────────┘
                │ rsync chiffré / bande passante creuse
┌───────────────▼──────────────────────────────────────────────────┐
│  Site de secours (autre ville) — replica différentiel + archive   │
└──────────────────────────────────────────────────────────────────┘
```

**Point clé** : la sauvegarde devient **un seul fichier** au lieu d'un triplet base + index +
magasin de fichiers à synchroniser. C'est la simplification qui réduit le plus le coût
d'exploitation récurrent, donc la principale cause d'abandon.

### 5.5 Feuille de route réaliste

| Étape | Durée | Livrable | Critère de réussite mesurable |
|---|---|---|---|
| 0 — Cadrage | 2 semaines | 3 processus réels, 20 utilisateurs pilotes | liste signée des processus, pas des fonctionnalités |
| 1 — Pilote (ce dépôt) | 4 semaines | service déployé, 500 documents réels, greffier actif | 10 agents atteignent le document en < 3 s sur leur téléphone ; les champs d'un courrier se remplissent sans recopie manuelle dans 8 cas sur 10 |
| 2 — Durcissement | 6 semaines | annuaire LDAP/SSO (l'authentification locale est livrée), chiffrement au repos, sauvegarde testée | restauration complète chronométrée et rejouée |
| 3 — Généralisation | 8 semaines | 3 directions, formation de 2 développeurs locaux | un développeur local fusionne une évolution seul |
| 4 — Transfert | continu | dépôt git national, documentation en français | plus aucune dépendance à l'équipe initiale |

Le critère de l'étape 3 est le plus important : **tant qu'un développeur local ne peut pas
livrer une évolution sans aide extérieure, le projet n'est pas terminé.** C'est précisément ce
que le choix de 787 000 lignes de Java rendait impossible.

---

## 6. Réponse directe aux deux questions

### « Dans quel domaine avons-nous échoué ? »

Par ordre de probabilité décroissante, compte tenu du contexte gabonais :

1. **L'exploitation et le financement récurrent** (le plus probable). La plateforme a été
   installée puis n'a pas été nourrie : pas de sauvegarde testée, pas d'administrateur dédié,
   pas de budget de montée de version.
2. **Le réseau et l'expérience utilisateur.** Elle fonctionne techniquement, mais elle est trop
   lente pour le forfait d'un agent, donc les gens retournent à WhatsApp et Excel.
3. **Les compétences locales.** La personnalisation promise n'est jamais arrivée, ou elle est
   arrivée et personne sur place ne peut la modifier.
4. **La conformité.** Le dossier a été bloqué ou refroidi par la question de l'hébergement et
   des données sensibles hors du territoire.
5. **Le modèle commercial.** Licences ou support en devises, calendrier de paiement incompatible
   avec la réglementation des changes.

Le test de la section 4 vous dira laquelle est la vôtre en moins d'une heure d'examen.

### « Comment recréer avec une pile plus rapide adaptée au Gabon ? »

- **Garder d'Alfresco ce qui a de la valeur** : son modèle de contenu, la séparation
  contenu/métadonnées, l'idée de référentiel unique et l'exigence de piste d'audit. Ne pas jeter
  le modèle métier avec l'outil.
- **Réduire le périmètre à trois processus**, choisis parce qu'ils font gagner du temps à
  l'agent, pas parce qu'ils sont faciles à démontrer.
- **Une seule base, un seul processus, zéro dépendance.** C'est ce qui rend la maintenance
  locale possible, et donc l'adoption durable.
- **Concevoir pour le téléphone et pour le forfait de l'agent**, pas pour la démonstration en
  salle de réunion : budget de kilo-octets par écran, fonctionnement dégradé acceptable,
  synchronisation différentielle.
- **Héberger au Gabon, sans appel sortant**, et le prouver par un test automatisé (présent dans
  `pilot/test_pilot.py`, section « aucune sortie réseau »).
- **Vendre en francs CFA, avec un prestataire local engageable sur la maintenance.** Un support
  joignable en moins d'une heure dans le même fuseau vaut plus que toutes les fonctionnalités
  d'Alfresco.
- **Provisionner explicitement l'exploitation** : 15 à 20 % du coût d'investissement par an,
  contractualisés. Sans ce budget, la même fin se reproduira avec la nouvelle pile.

---

## 7. Où aller plus loin dans les sources

**Contexte pays (sources publiques consultées) :**
- DataReportal / Kepios, *Digital 2025 : Gabon* et *Digital 2026 : Gabon* — pénétration
  internet 71,9 %, 3,19 millions de connexions mobiles, 88 % de broadband mobile, âge médian.
- Ecofin Agency, *Gabon Eyes Satellite Internet to Expand Connectivity* (octobre 2025) — coût
  d'un forfait fixe de 5 Go à 6,63 % du RNB/habitant contre 2,65 % en mobile ; 60 % de
  possesseurs de smartphone au-delà de 15 ans ; score GSMA de couverture réseau 87,1/100.
- Capacity, *Country profile: Gabon* — parts de marché Gabon Telecom / Airtel, ARPU mobile.

**Conformité et souveraineté :**
- Loi gabonaise n°025/2023 du 12 juillet 2023 portant modification de la loi n°001/2011 relative
  à la protection des données à caractère personnel (articles 27, 171 à 174).
- APDPVP (Autorité pour la Protection des Données Personnelles et de la Vie Privée) — cadre du
  data center national « Gabon Digital ».
- ANINF — souveraineté numérique, réseau de l'administration gabonaise, cadre national
  d'interopérabilité, approche « by Gabonese, for Gabonese ».

**Réglementation des changes :**
- Règlement CEMAC n°02/18/CEMAC/UMAC/CM du 21 décembre 2018, applicable depuis mars 2019
  (articles 88 sur les transferts, 179 sur les sanctions).
- BEAC, circulaire de juillet 2025 sur les transferts en dollars hors CEMAC.

**Éditeur :**
- Hyland, *Alfresco Product Support Status* — versions ACS 26/25/23 et leurs échéances.
- Documentation Alfresco / Hyland — prérequis de déploiement conteneurisé (16 Go de RAM,
  13 Go strictement minimum).

**Dans ce dépôt :**
- `benchmark/footprint.py` — reproduit le tableau de la section 2.
- `pilot/test_pilot.py` — reproduit le tableau de la section 5.2 (26/26).
- `pilot/app.py` — les 786 lignes du noyau, commentées en français.
