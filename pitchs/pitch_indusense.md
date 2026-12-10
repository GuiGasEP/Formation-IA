# Indusense

## Contexte

Une entreprise industrielle fabrique des vis à partir de demandes spécifiques de la part de ses clients.
Aucune production grand public n'est réalisée au sein du site de production.
La particularité de la fabrication réside dans le procédé dit de "frappe à froid", le métal d'origine n'étant jamais chauffé,
il conserve ses propriétés de solidité naturelles.

Le site dispose de 15 machines, ces 15 machines sont répartis en plusieurs modèles, et chaque modèle est en charge d'une opération spécifique :

- Découpe,
- Emboutissage,
- Frappe de la tête,
- Filetage,
- Dégraissage, nettoyage et emballage

L'entreprise entame la programmation des machines après que la faisabilité de la demande ait été validée en bureau d'étude.

La production est lancée une fois la matière première (rouleaux de fils du métal retenu) arrivée.

Le parc machine à ce stade est assez ancien, même si les productions ne sont pas volumineuses.

**Le principal problème d'une production à la demande est lié à la livraison en temps et en heure. Les clients professionnels sont exigeants
sur le respect des délais et imposent des pénalités de retard conséquentes.**

## Les données disponibles

Depuis 2025, des capteurs IoT ont été installés sur chacune des machines, ils captent :

- Température,
- Pression,
- Voltage,
- Rotation,
- Nombre de pièces produites

Ces informations sont collectées toutes les heures et stockées dans un journal sur un des serveurs de l'entreprise.
Une base de données SQL Server sert à gérer le parc machine et les maintenances extérieures liées au fonctionnement dans les conditions correctes du parc machine.
Certaines interventions non programmées y sont aussi conservées.

Les opérateurs disposent d'un PC portable leur permettant de signaler des "anomalies" machines, ces données sont les suivantes :

- id_incident : unique a priori, incrémentation automatique par le système,
- date : alimentée par le système,
- heure : alimentée par le système,
- operator_name : nom et prénom de l'opérateur, défini en début de prise de poste,
- machine_id : alimenté par le système et l'identification de l'opérateur,
- severity : indice de sévérité sélectionné par l'opérateur (1 à 5),
- operator_badge : numéro d'identification de l'opérateur,
- comment : commentaire sélectionné par l'opérateur,
- shift : rotation d'équipe (3 x 8),
- type_surchauffe,
- type_baisse_pression,
- type_vibration,
- type_bruit_mecanique,
- type_surconsommation,
- type_blocage_mecanique,
- type_alarme_capteur,
- type_arret_urgence,
- type_defaut_qualite

Ces données sont journalisées et stockées sur le serveur interne de l'unité de production.

## La demande

L'entreprise nous a confié la mission de concevoir une solution permettant d'anticiper un arrêt machine non programmé (panne) suffisamment tôt
pour permettre d'organiser une intervention en amont de la panne et ainsi ne pas immobiliser le personnel et la machine trop longtemps.
Il a été dit que si le système était capable de prédire dans l'année 3 pannes, alors, le système prendrait tout son sens.
Il a été ajouté que le signalement de fausses erreurs devait être le plus faible possible pour éviter que le système ne soit finalement plus utilisé.