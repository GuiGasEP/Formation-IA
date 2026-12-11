# Questions au métier : réponses du 11 décembre et décisions appliquées au Silver

> **Contexte.** Le notebook [`Silver.ipynb`](../Silver.ipynb) (temps A) a produit 14 questions pour le métier. Ce document consigne **chaque question, la réponse reçue, ce qu'elle change dans le Silver et où le vérifier**. Les règles sont versionnées dans [`config/silver/rules.yml`](../config/silver/rules.yml) (`silver-rules-v3`) ; les migrations sont [`f5d5cb3923d1`](../alembic/versions/f5d5cb3923d1_silver_business_answers.py) et [`868077994cde`](../alembic/versions/868077994cde_silver_business_answers_2.py).
>
> **Réponses du 11 décembre 2026.**
> - **À 15 h** : 12 questions sur 14 (Q1 à Q12).
> - **À 15 h 50** : précision de Q1 (« dernière valeur non vide »), précision de Q11 (arrêt machine), réponses à Q13, Q15 (nouvelle) et Q16 (nouvelle).
> - **À 16 h** : Q14 (« personne »), Q17 (début de l'incident) et Q18 (ne pas reporter).
>
> **Plus aucune question bloquante.** Les règles (`silver-rules-v4`) sont toutes validées ; la construction du Silver passe donc à **`PUBLIE`**. Reste à préciser, sans bloquer : la durée de conservation des données personnelles et la garde du sel (sous-questions de Q14).

## Vue d'ensemble

| # | Sujet | Réponse du métier (résumé) | Effet sur le Silver | Statut |
| --- | --- | --- | --- | --- |
| Q1 | Doublons (machine, heure) | Garder la **dernière reçue**, et la **dernière valeur non vide** | Politique `keep_last_non_null_v1`, lignes remplacées loguées, 3 cellules complétées | Appliqué |
| Q2 | Fuseau horaire | **UTC (décalage 0)** | Colonnes `observed_at` / `occurred_at` en `TIMESTAMPTZ` | Appliqué |
| Q3 | Lien incident <-> maintenance | **L'incident fait foi** pour la machine | Machine corrigée (24 lignes), clé étrangère composite | Appliqué |
| Q4 | Capacité horaire | Indication constructeur, **pas forcément respectée** | Signal informatif, aucune borne | Appliqué |
| Q5 | Bornes physiques | Bornes des capteurs, **possiblement fausses** (surtout hautes) | Jamais utilisées pour rejeter ou écrêter | Appliqué |
| Q6 | Équipes (3x8) | **Toujours aux mêmes heures** | `shift` dérivé de l'heure : confirmé | Appliqué |
| Q7 | Type d'action | **Uniquement proactif et réactif** | Table de référence : confirmé | Appliqué |
| Q8 | Libellé de maintenance | **Fait à la main** | `description` **conservée** (correction de ma v1) | Appliqué |
| Q9 | Drapeaux de type | `0` = « non signalé » ou « non renseigné » ; **toujours un type** | Booléens confirmés, contrôle « au moins un type » | Appliqué |
| Q10 | Badge partagé | **Erreur de saisie ou échange de badges** | Badge jamais utilisé comme clé | Appliqué |
| Q11 | Absences de mesures | **Capteur défaillant** : voisins antérieurs ; machine **à l'arrêt** si en maintenance ou production à 0 | Temps B : `locf_v2`, absences pendant un arrêt non estimées et tracées | Appliqué |
| Q12 | Définition de la panne | Un **arrêt machine non planifié** | Définition retenue pour le Gold (pas de label en Silver) | Noté |
| Q13 | Livraisons et réingestion | Les futures livraisons **complètent** les actuelles | Tous les lots `SUCCEEDED` lus : confirmé | Appliqué |
| Q14 | Accès et conservation | **Personne** ne lit `operator` ni `incident_comment` | RLS forcée sans politique de lecture, aucun privilège `PUBLIC` | Appliqué |
| Q15 | Plafond de durée du report | **Pas de plafond** | `max_gap_hours` = `NULL`, âge enregistré | Appliqué |
| Q16 | Signal d'un arrêt non planifié | Une **intervention réactive** | Vue `v_arret_non_planifie` | Appliqué |
| Q17 | Date de l'arrêt | Le **début de l'incident** | Colonne `debut_arret` de la vue | Appliqué |
| Q18 | Continuité après un arrêt | **Ne pas reporter** | Cellules laissées vides, raison `RUPTURE_APRES_ARRET` | Appliqué |
| Q19 | Le début de l'incident est-il l'arrêt ? | **À poser** (né des figures) | Aucun changement tant que le métier n'a pas répondu | Ouverte, non bloquante |
| Q20 | Début du poste du matin | **À poser** (né des figures) | Aucun changement : `shift` suit le référentiel (Q6) | Ouverte, non bloquante |

---

## Q1 · Doublons (machine, heure)

- **Question posée :** deux lignes à la même heure pour une machine : deux capteurs, une réémission corrigée ou une agrégation horaire ? Faut-il en garder une, les moyenner, ou garder les deux ?
- **Ce que montraient les données :** 1 340 couples concernés (2 686 lignes), écarts d'au plus 3,7 % d'un écart-type (médiane 0,6 %), lignes voisines dans la source, même nombre de pièces.
- **Réponse du métier :** *la valeur à conserver est la dernière reçue.* **Précision du 11 décembre, 15 h 50 : « la dernière valeur non vide ».**
- **Décision appliquée :** politique `near_duplicate_telemetry: keep_last_non_null_v1` (règle **R19c-KEEP-LAST** v2).
  - « Dernière » = dernier lot d'ingestion, puis dernière position dans le fichier source (l'ordre du fichier est l'ordre de réception).
  - On garde la **dernière ligne reçue** ; si l'une de ses cellules est vide, elle est **complétée par la dernière valeur non vide** des lignes reçues avant elle. La v1 (15 h) gardait la ligne entière, `NULL` compris.
  - Chaque ligne remplacée est inscrite dans `silver.dedup_log` (décision `ABSORBE_REMPLACE`, ligne retenue indiquée) et **reste liée** à la ligne Silver dans `silver.telemetry_source` : rien n'est perdu.
  - Chaque cellule complétée est inscrite dans **`silver.value_override`** : valeur source (vide), valeur Silver, et ligne Bronze d'où vient la valeur.
- **Résultat :** 134 280 relevés Silver = 134 280 couples (machine, heure) distincts ; 1 346 lignes remplacées ; **3 cellules complétées** (1 pression, 1 température, 1 rotation).
- **Alternatives conservées dans le code** (non actives) : `keep_last_v1` (ligne entière), `pending` (tout charger, conflits en attente) et `mean_v1` (moyenne).
- **Vérifier :** `silver.dedup_log` (`decision = 'ABSORBE_REMPLACE'`), `silver.value_override` (`rule_id = 'R19c-KEEP-LAST'`), notebook §8.

## Q2 · Fuseau horaire

- **Question posée :** la télémétrie et les incidents sont-ils en heure locale ou UTC ? Observe-t-on l'heure d'été ? Quel décalage appliquer à `maintenance_at` (UTC explicite) ?
- **Ce que montraient les données :** l'heure locale inexistante du 29/03/2026 02:00 est présente ; chaque machine a 8 952 heures distinctes sur 8 952 attendues, sans trou : l'horloge ne suivait pas le changement d'heure.
- **Réponse du métier :** *UTC, décalage 0.*
- **Décision appliquée :** règles **R05-TIME-UTC** v2, **R06-TIME-INCIDENT** v2, **R07-TIME-UTC** v2.
  - `telemetry.observed_at_local` -> **`observed_at`** et `incident.occurred_at_local` -> **`occurred_at`**, en `TIMESTAMPTZ`.
  - L'UTC est posé **par règle métier** (la source CSV n'indique pas de fuseau) ; `maintenance_at` (déjà `+00`) est inchangé.
  - Plus aucun décalage à appliquer pour rapprocher télémétrie, incidents et maintenance.
- **Migration :** renommage + `USING ... AT TIME ZONE 'UTC'` (données existantes lues comme UTC).
- **Vérifier :** `select pg_typeof(observed_at) from silver.telemetry` -> `timestamp with time zone`.

## Q3 · Lien incident <-> maintenance

- **Question posée :** une intervention corrective est liée à un incident d'une **autre** machine, parfois des semaines après. `related_incident_id` désigne-t-il bien l'incident déclencheur ?
- **Ce que montraient les données :** 24 interventions correctives sur 25 liées à un incident d'une autre machine.
- **Réponse du métier :** *la source de vérité est le relevé d'incident ; la machine de la maintenance est celle du relevé d'incident. Documenter la transformation.*
- **Décision appliquée :** règle **R25-MAINT-MACHINE-FROM-INCIDENT** v1 (famille `CORRECTION`).
  - Pour une intervention liée à un incident, `maintenance.machine_code` est **remplacé** par la machine de l'incident.
  - **24 remplacements sur 25** interventions liées (la 25e était déjà cohérente). Les 90 interventions proactives n'ont pas d'incident lié : inchangées.
  - **Trace ligne à ligne** dans la table `silver.value_override` : valeur source, valeur Silver, ligne Bronze `(batch_id, source_record_index)` et motif. Exemple : maintenance 91, source `MACH-05` -> Silver `MACH-01` (incident `INC-000037`).
  - **Garantie par la base :** `UNIQUE (incident_id, machine_code)` sur `incident` et clé étrangère **composite** `(related_incident_id, machine_code) -> incident` sur `maintenance`. Une intervention liée ne peut plus pointer une autre machine que celle de l'incident.
  - Le Bronze n'est pas modifié : la valeur d'origine reste lisible.
- **Pas encore tranché (à noter pour le Gold) :** le délai de 1,5 à 102 jours entre l'incident et l'intervention (calculé à titre indicatif, avant le passage en UTC). Le lien est retenu comme valide, il ne dit pas que l'intervention est *la* réparation de la panne.
- **Vérifier :** `silver.value_override` ; notebook §9 et §11.

## Q4 · Capacité horaire maximale

- **Question posée :** `max_hourly_capacity_pieces` est-elle une capacité théorique, nominale ou autre ? Des relevés la dépassent largement.
- **Ce que montraient les données :** 37 136 relevés (27 %) dépassent la capacité, jusqu'à 134 % ; 271 relevés à 0 pièce.
- **Réponse du métier :** *c'est une indication constructeur, pas forcément respectée sur site.*
- **Décision appliquée :** règle **R21-CHECK-CAPACITY** v2 (validée) : le dépassement n'est **pas une anomalie**. Il reste signalé pour information, **aucune borne** n'est imposée, aucune valeur n'est modifiée. En Gold, la capacité sert de **référence** (taux d'utilisation), pas de plafond.

## Q5 · Unités, bornes physiques et saturation

- **Question posée :** quelles sont les bornes physiques de chaque mesure ? Les valeurs répétées aux extrêmes sont-elles une saturation du capteur ?
- **Ce que montraient les données :** températures plafonnées à 80, rotation entre 1 100 et 1 900, tension à 242 ; valeurs répétées exactement aux extrêmes.
- **Réponse du métier :** *les bornes min et max sont celles des capteurs ; il est donc possible qu'elles soient fausses, surtout les limites hautes.*
- **Décision appliquée :** règle **R22-CHECK-CLIPPING** v2 (validée) : ces bornes ne servent **jamais** à rejeter, écrêter ou corriger une valeur. Les valeurs répétées aux extrêmes restent des **candidats à examiner** (statut `a_examiner`, §13 du notebook). Il n'existe pas de statut `impossible_selon_regle_metier` tant qu'aucune borne fiable n'est fournie.
- **Conséquence pour le temps B :** une valeur au plafond du capteur peut être reportée comme dernière valeur connue ; l'estimation en garde la trace (`source_telemetry_id`).

## Q6 · Équipes (3x8)

- **Question posée :** l'équipe est-elle strictement fonction de l'heure ?
- **Réponse du métier :** *les équipes sont toujours aux mêmes heures.*
- **Décision appliquée :** règle **R15-DROP-SHIFT** v2 (validée) : `shift` reste **non recopiée** (nuit 22 h-6 h, matin 6 h-14 h, après-midi 14 h-22 h, **en UTC**), table `ref_shift_hour` + vue `v_incident`. Le build continue de **refuser** de charger si une ligne dévie.

## Q7 · Type d'action et type de maintenance

- **Question posée :** `proactive` implique-t-il toujours `changement_programme`, et `reactive` `changement_suite_panne` ? D'autres types d'action ?
- **Réponse du métier :** *uniquement proactif et réactif.*
- **Décision appliquée :** règle **R16-DROP-ACTION-TYPE** v2 (validée) : table `ref_maintenance_type` confirmée, domaine fermé aux deux valeurs.

## Q8 · Libellé de maintenance

- **Question posée :** la description est-elle toujours générée par le système (modèle fixe) ou saisie à la main ?
- **Réponse du métier :** *le libellé est fait à la main.*
- **Décision appliquée :** règle **R17-KEEP-DESCRIPTION** v2 : **la colonne `description` est conservée** dans `silver.maintenance`.
  - **Correction de ma première version.** Elle supprimait `description` en la jugeant « dérivable » : c'était vrai des données observées, faux par nature. Un texte saisi à la main peut différer du modèle demain, et le supprimer aurait perdu de l'information.
  - La conformité au modèle habituel n'est plus qu'un **indicateur** journalisé.
  - La vue `v_maintenance` ne reconstitue plus la description : elle ajoute seulement `action_type`.

## Q9 · Drapeaux de type d'incident

- **Question posée :** la liste des 9 types est-elle fermée ? `0` = « non signalé » ou « non renseigné » ? Un incident peut-il n'avoir aucun type ?
- **Réponse du métier :** *`0` signifie bien « non signalé » ou « non renseigné » ; il y a toujours un type, a priori.*
- **Décision appliquée :** règles **R03-TYPE-BOOL** v2 (validée) et **R26-CHECK-INCIDENT-TYPE** v1.
  - Les colonnes booléennes sont confirmées. `0` est lu « non signalé » : l'absence d'un type n'est **pas** une preuve que le phénomène n'a pas eu lieu.
  - « Toujours un type » est un **contrôle** (pas une contrainte bloquante, car « a priori ») : 0 incident sans type sur 1 245.

## Q10 · Identité des opérateurs

- **Question posée :** pourquoi un badge est-il partagé par deux noms ? Faut-il conserver l'opérateur en Silver ?
- **Ce que montraient les données :** 5 badges sur 10 associés à 2 noms ; chaque nom n'a qu'un badge.
- **Réponse du métier :** *même badge = erreur de saisie ou échange de badges.*
- **Décision appliquée :** règles **R13-PSEUDONYMIZE** v2 et **R24-CHECK-FD** v2. Le badge est **peu fiable** : il n'est jamais utilisé comme clé, l'opérateur est identifié par son **nom pseudonymisé**. Le badge pseudonymisé reste dans `operator` **à titre indicatif** et ne doit pas servir de variable en Gold.
- **Limite connue :** la réponse n'indique pas **quel** nom porte le bon badge ; on ne le déduit pas. Les droits d'accès restent en Q14.

## Q11 · Absences de mesures

- **Question posée :** un capteur qui ne répond pas, une machine à l'arrêt et une perte de transmission se ressemblent : comment les distinguer ? Quel trou maximal accepter ?
- **Ce que montraient les données :** 2 847 cellules absentes sur 2 828 relevés (avant déduplication) ; plus longue suite : 15 h.
- **Réponse du métier :** *capteur défaillant ; un capteur qui ne fonctionne pas se remplit par les plus proches voisins antérieurs.* **Précision du 11 décembre, 15 h 50 :** *on peut supposer que la machine est à l'arrêt quand elle est en maintenance ou que sa production est à 0.*
- **Décision appliquée (temps B) :** règles **R27-IMPUTE-LOCF** v2, **R29-IMPUTE-SKIP-STOPPED** v1 (validées), méthode `locf_v2`.
  - Une absence est remplie par la **dernière valeur connue antérieure**, même machine, même variable. Strictement **causal** : aucune observation future n'est utilisée (important pour la prédiction à 48 h).
  - **Arrêt machine :** si la machine est **en maintenance** (heure de la mesure dans `[maintenance_at, maintenance_at + duration_hours[`) **ou** si sa **production est à 0**, la mesure absente est « sans objet » : elle n'est **pas estimée**. C'est le cas C de l'énoncé (pression sans objet à l'arrêt), enfin traitable.
  - L'estimation **n'écrase jamais** la mesure : `silver.telemetry` garde son `NULL` ; l'estimation vit dans **`silver.measurement_estimate`**, avec `source_telemetry_id`, `gap_hours`, `was_missing`, version de règle et texte de preuve.
  - Chaque absence **laissée vide** est inscrite dans **`silver.imputation_skip`** avec sa raison (`ARRET_MAINTENANCE`, `ARRET_PRODUCTION_NULLE`, `RUPTURE_APRES_ARRET`, `AUCUN_ANTECEDENT`).
  - Une estimation n'est jamais reportée à son tour : la source est toujours une mesure **réellement observée**.
  - Variables : `temperature_c`, `pressure_bar`, `rotation_mean_rpm` (la tension et les pièces n'ont aucune absence).
  - **Résultat :** 2 811 absences : **2 798 estimées** (872 température, 978 pression, 948 rotation) et **13 laissées vides** (7 pendant un arrêt, 6 après un arrêt : voir Q18). Plus longue durée reportée : 15 h.
  - La vue `v_telemetry_completee` expose « mesure observée, sinon estimation » avec un indicateur `*_was_missing` par variable, ainsi que `production_nulle`, `en_maintenance` et `machine_a_l_arret`.
- **Hypothèse de travail à confirmer (Q18) :** sans plafond de durée (Q15), on **ne reporte pas** une mesure antérieure à un arrêt au-delà de cet arrêt : la machine a changé de régime. C'est la règle **R30-IMPUTE-BREAK-ON-STOP** (`A_CONFIRMER`). Elle concerne 6 cellules ; désactivable avec `break_continuity: false` dans `rules.yml`.

## Q12 · Définition d'un arrêt non planifié

- **Question posée :** qu'est-ce exactement qu'une panne ? Quelle échelle de gravité ? Quel délai de consolidation ?
- **Réponse du métier :** *une panne est un arrêt machine non planifié.*
- **Décision appliquée :** **aucun label produit en Silver** (c'est le rôle du Gold). Définition retenue : *panne = arrêt machine non planifié*. Sa matérialisation dans les données est la réponse à **Q16**.
- **Reste à définir pour le Gold :** l'échelle de gravité (1 à 5) et le délai de consolidation du signalement ne sont pas précisés.

## Q13 · Livraisons et réingestion

- **Question posée :** les deux lots Bronze sont le même fichier relu. Les livraisons futures remplacent-elles ou complètent-elles les précédentes ? Une ligne livrée peut-elle être corrigée ?
- **Réponse du métier (15 h 50) :** *les livraisons futures vont compléter les livraisons actuelles.*
- **Décision appliquée :** le comportement par défaut est **confirmé** : le Silver lit **tous les lots `SUCCEEDED`** (jamais seulement le dernier). Les lots sont des **incréments** :
  - une ligne livrée plusieurs fois (même `row_checksum`) est **fusionnée** : une seule ligne Silver, toutes les sources liées ;
  - de nouvelles lignes (nouvelles heures, incidents, interventions) **s'ajoutent** ;
  - pour la télémétrie, deux lots qui donnent des valeurs différentes pour un même (machine, heure) sont départagés par la règle Q1 : **le dernier lot l'emporte** ;
  - pour `incident`, `maintenance` et `machine`, une **version différente** d'une même clé fait **s'arrêter** le build : la réponse « compléter » ne prévoit pas de corrections, ce cas reste donc une décision humaine.
- **Vérifier :** `silver.run_batch` (lots lus), `make silver-build` (par défaut tous les lots `SUCCEEDED`), notebook §2.

## Q14 · Accès et conservation

- **Question posée :** qui peut lire `incident_comment` et `operator` ? Quelle durée de conservation ? Qui garde le sel de pseudonymisation ?
- **Réponse du métier (16 h) :** *personne.*
- **Décision appliquée :** règle **R32-ACCESS-NOBODY** v1 (validée) : **personne** ne lit `silver.operator` ni `silver.incident_comment`.
  - Aucun privilège pour `PUBLIC` sur ces deux tables.
  - Sécurité au niveau des lignes (**RLS**) **activée et forcée**, sans aucune politique de lecture : toute lecture renvoie **0 ligne**. Une seule politique existe, d'**insertion** (le pipeline écrit, il ne relit pas).
  - Les vues ne les exposent pas (`v_incident` ne contient que `operator_id`).
  - Les règles **R13** (pseudonymisation) et **R14** (commentaire isolé) passent à `VALIDE`.
- **Preuve :** le notebook (§15.2) crée un rôle de test **sans privilège de superutilisateur**, lui donne explicitement `SELECT`, et constate **0 ligne** dans `operator` et `incident_comment` contre 1 245 dans `incident` ; le rôle est ensuite supprimé.
- **Limite à connaître :** un **superutilisateur** PostgreSQL contourne toujours la RLS. Le compte `indusense` de `docker-compose` (utilisé par le pipeline, le notebook et pgAdmin) **est** superutilisateur : pour lui, « personne » n'est pas appliqué par la base. Pour que ce soit vrai aussi pour l'équipe, faire tourner le pipeline sous un **rôle propriétaire non superutilisateur**.
- **Hors périmètre de cette décision :** les noms et commentaires **en clair** restent dans le **Bronze** (`bronze.releves_incidents`), que cette règle ne couvre pas.
- **Sous-questions sans réponse (non bloquantes) :** la **durée de conservation** et **qui garde le sel**. Le sel reste dans `.env` (non versionné).
- **Vérifier :** `select relname, relrowsecurity, relforcerowsecurity from pg_class where relname in ('operator','incident_comment')` ; `select * from pg_policies where schemaname = 'silver'`.

## Q15 · Plafond de durée du report (question née de l'imputation)

- **Question posée :** jusqu'à combien d'heures consécutives peut-on reporter la dernière valeur connue ? Le plafond est-il le même pour la température, la pression et la rotation ?
- **Réponse du métier (15 h 50) :** *pas de plafond.*
- **Décision appliquée :** règle **R28-IMPUTE-MAX-GAP** v2 (validée) : **aucun plafond** de durée (la v1 posait 24 h par hypothèse). `imputation.variables.*.max_gap_hours` vaut `null` dans `rules.yml` ; la colonne `imputation_decision.max_gap_hours` est devenue nullable (`NULL` = aucun plafond).
- **Garde-fou conservé :** l'âge de chaque valeur reportée reste enregistré (`gap_hours`) ; un consommateur du Gold peut filtrer s'il le souhaite. Sur ce jeu de données, la plus longue durée reportée est de 15 h.
- **Limite :** sans plafond, une panne de capteur très longue serait comblée par une valeur de plus en plus périmée. C'est pourquoi la rupture de continuité après un arrêt (Q18) est testée.

## Q16 · Quelle donnée matérialise un arrêt non planifié ?

- **Question posée :** Q12 définit la panne (un arrêt machine non planifié) mais pas son signal dans les données : `type_arret_urgence` ? une intervention réactive ? une production à 0 ?
- **Réponse du métier (15 h 50) :** *une intervention réactive.*
- **Décision appliquée :** règle **R31-UNPLANNED-STOP-VIEW** (validée) : un arrêt machine non planifié est une ligne de `silver.maintenance` de type `reactive` (25 sur 115). La vue **`silver.v_arret_non_planifie`** les expose : machine, date de l'arrêt (Q17), début et fin de l'intervention, durée, incident lié et sa gravité. **Aucun label** n'est produit en Silver.
- **Conséquence :** `type_arret_urgence` (incident) et la production à 0 **ne définissent pas** une panne. Ils restent des variables possibles pour le Gold, pas la cible.
- **Vérifier :** `select * from silver.v_arret_non_planifie`.

## Q17 · Date d'un arrêt non planifié

- **Question posée :** pour construire « panne dans les 48 h », quelle est la **date** de l'arrêt : le début de l'intervention réactive (`maintenance_at`), ou l'incident qui lui est lié ?
- **Pourquoi elle comptait :** l'incident lié précède l'intervention de plusieurs jours (de 1,7 à 102,7 jours dans les données). Une fenêtre de 48 h ne donne pas la même cible selon la date choisie.
- **Réponse du métier (16 h) :** *le début de l'incident.*
- **Décision appliquée :** règle **R31-UNPLANNED-STOP-VIEW** v2 (validée). La vue expose **`debut_arret`** = date et heure (UTC) de l'**incident** lié ; les 25 arrêts ont une date. Le début et la fin de l'intervention restent disponibles (`debut_intervention`, `fin_intervention`) à titre d'information. C'est `debut_arret` qui sert de référence pour « panne dans les 48 h » au Gold.
- **À savoir :** l'incident est une déclaration d'opérateur ; l'arrêt réel peut précéder ou suivre ce signalement. C'est la définition retenue par le métier, pas une mesure de l'arrêt.
- **Vérifier :** `select maintenance_id, machine_code, debut_arret from silver.v_arret_non_planifie` ; le notebook (§15.2) contrôle que `debut_arret` est l'heure de l'incident pour les 25 arrêts.

## Q18 · Continuité après un arrêt

- **Question posée :** quand une mesure est absente juste après un arrêt (maintenance ou production à 0), faut-il la remplir avec la dernière valeur **d'avant l'arrêt** ?
- **Pourquoi elle comptait :** sans plafond de durée (Q15), cette valeur peut être très ancienne, et la machine a changé de régime (redémarrage, remplacement d'un capteur lors d'une maintenance).
- **Réponse du métier (16 h) :** *ne pas reporter.*
- **Décision appliquée :** règle **R30-IMPUTE-BREAK-ON-STOP** v2 (validée) : la cellule reste **vide**, raison `RUPTURE_APRES_ARRET` dans `silver.imputation_skip`. 6 cellules concernées. Le notebook contrôle qu'aucune estimation ne traverse un arrêt.

## Q19 · Le début de l'incident est-il bien celui de l'arrêt ? (question née des figures, à poser)

- **D'où elle vient :** l'exploration visuelle du notebook (§11b.9, figure 15) compare un indice d'anomalie des capteurs (température et tension en hausse, pression en baisse) autour du début d'incident des 25 pannes à des dates témoins (même machine, même heure du jour). Avant le début d'incident, les deux courbes se confondent. Après, celle des pannes s'écarte, avec des sommets vers +21 h et +46 h ; 6 pannes sur 25 (24 %) ont leur pic entre 44 h et 50 h, contre 6 % des témoins.
- **Pourquoi elle compte :** par Q17, `debut_arret` est le début de l'incident et sert de date à la cible « panne dans 48 h ». Si les capteurs ne dérivent qu'**après** cette date, ils ne peuvent pas la prévoir.
- **Question au métier :** l'incident lié est-il l'arrêt de la machine, ou un premier symptôme (l'arrêt survenant ensuite) ? Le lien `related_incident_id` désigne-t-il bien l'incident qui a **provoqué** l'intervention ? (Le délai incident -> intervention va de 1,7 à 102,7 jours, il augmente avec le temps, et les couples se suivent dans le même ordre.)
- **Statut :** exploratoire (25 pannes, indice choisi à la main, fenêtre de 44 à 50 h repérée après coup). Aucune règle Silver n'est modifiée ; la décision Q17 reste appliquée jusqu'à réponse.

## Q20 · Début du poste du matin (question née des figures, à poser)

- **D'où elle vient :** la figure 06 (§11b.3) montre que la production passe de ~29 à ~58 pièces/h à **05:00** UTC du lundi au samedi, alors que le référentiel place le début du poste du matin à **06:00** (Q6 : « toujours aux mêmes heures »).
- **Question au métier :** le poste du matin démarre-t-il bien à 06:00 UTC, ou la production démarre-t-elle une heure plus tôt (préparation, décalage d'heure) ?
- **Statut :** aucun changement ; `shift` suit le référentiel confirmé en Q6.

---

## Hypothèses prises sans réponse explicite (à garder visibles)

| Hypothèse | Pourquoi | Où la changer |
| --- | --- | --- |
| « Dernière reçue » = dernier lot puis dernière position dans le fichier | l'ordre du fichier est l'ordre de réception | `silver/build.py` (labels croissants), règle R19c |
| Une machine est à l'arrêt si l'heure de la mesure est dans `[maintenance_at, maintenance_at + durée[` ou si la production est à 0 | formulation du métier ; une mesure horaire est datée à l'heure pile | `machine_stopped` dans `rules.yml` |
| Toute absence **hors arrêt** = capteur défaillant | réponse Q11 | `imputation` dans `rules.yml` |
| Badge conservé en pseudonyme mais non fiable | Q10 ne dit pas quel nom est le bon | `operator` |
| « Personne » (Q14) = aucun accès en lecture pour tout rôle non superutilisateur | la base ne peut pas contraindre un superutilisateur | rôle du pipeline, règle R32 |

## Ce que ces réponses débloquent

- **Silver :** toutes les règles sont `VALIDE` ou `SANS_OBJET` ; la construction est **`PUBLIE`**. Le statut est calculé à partir de `rules.yml` (aucune règle `A_CONFIRMER` = publié) : si une règle repasse en `A_CONFIRMER`, la prochaine construction repasse en `EN_REVUE`.
- **Gold :** série horaire sans doublon (Q1), instants comparables entre sources (Q2), machine fiable pour relier incidents et maintenances (Q3), entrées avec indicateurs `was_missing` et `machine_a_l_arret` (Q11), liste et date des pannes (Q16, Q17, vue `v_arret_non_planifie`).
- **Reste à faire hors Silver :** durcir l'accès (rôle non superutilisateur pour le pipeline), décider de la conservation des noms et commentaires du **Bronze**, puis construire les séries de 48 h et le label au Gold.
