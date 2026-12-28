# Observabilité du runtime API

Chaque instance de l’application possède son registre Prometheus. Le listener
est activé uniquement avec `API_METRICS_PORT` (9109 dans le chart staging), sur un
port distinct du serveur utilisateur. Le Service HTTP n’expose pas ce port et
`/metrics` retourne 404 sur le serveur API. Le collecteur découvre chaque pod ;
un scrape du Service partagé ne conviendrait pas aux compteurs par processus.
Conserver une seule instance Uvicorn par pod. La NetworkPolicy autorise le
collecteur ; les autorisations internes déjà accordées par la plateforme restent
additives, notamment pour Conversations et les pods du namespace API.

Les compteurs HTTP incluent les refus 503 avant création d’un run. Leur label
`outcome` reflète aussi le résultat SSE après l’ouverture HTTP 200. Les flux ont
un compteur distinct pour succès, erreur, refus, déconnexion, arrêt serveur et
échec d’envoi. Les annulations ne sont pas assimilées à une panne fournisseur.

`assistant_rh_sse_first_text_seconds` mesure le temps depuis l’entrée ASGI jusqu’au
premier texte de pipeline envoyé avec succès à ASGI ; le rôle initial, les pings
et les sources de fin ne déclenchent pas cette mesure.
`assistant_rh_http_duration_seconds` couvre le dernier envoi de corps réussi ou,
en l’absence de fin, le retour de l’application. Ces mesures ne prouvent pas la
réception par le navigateur : la sonde externe Conversations assure ce contrôle.

Les histogrammes par stage incluent les stages échoués ou annulés. Les tentatives
HTTP fournisseur incluent les retries et fallbacks, avec opération, fournisseur
et catégorie fixe. Les statistiques SQL exposent le pool et l’admission sans
connexion ni requête SQL pendant le scrape. Le port diagnostic du cœur est pur,
synchrone, isolé par `ContextVar` et tolère l’échec d’un observateur.

Les labels proviennent de listes fixes : aucune question, réponse, identité,
conversation, modèle configurable, URL ou exception brute. Le request_id apparaît
seulement dans les logs techniques et dans l’en-tête HTTP, jamais dans les labels
Prometheus. Le filtre Alloy doit autoriser uniquement la grammaire technique
`api_diagnostic` / `api_request_finished` avant export vers Loki.

Les règles et dashboards associés sont dans `assistant-rh-infra/monitoring`.
La livraison du code, son activation par le chart, puis l’ingestion dans Cockpit
sont trois vérifications distinctes. L’ouverture du listener seule ne prouve
pas le bon fonctionnement d’un dashboard ou des notifications.

### Délai du premier texte en flux (#698)

Le budget de 25 s commence au chargement de la configuration et s'arrête au
premier texte produit. Il ne couvre ni l'authentification, ni le transport vers
le client, ni la persistance finale. La sonde conserve son délai de 30 s.
Avant ce changement, analyse et sélection utilisaient chacune les valeurs
par défaut du chat (120 s par tentative, deux tentatives, 240 s par fournisseur).

Pour chacune de ces deux étapes, le budget par défaut est de 8 s par étape
(configurable via `API_ANALYSIS_TIMEOUT_SECONDS`, borné à 10 s), partagé
équitablement entre Albert et Scaleway (4 s + 4 s par défaut) lorsque la
reprise Scaleway est activée, afin de rester sous les 25 s avant le premier texte.
La reprise exige la clé Scaleway et `API_ALLOW_SCALEWAY_ANALYSIS=true`, à activer
uniquement après autorisation de transmettre historique et extraits candidats.
Dans ce cas, si Albert échoue, la requête est reprise par
GPT-OSS 120B. La sélection déjà configurée sur Scaleway reste à fournisseur
unique. Ces limites s'appliquent également aux requêtes sans flux. Les modes
dégradés existants après épuisement des fournisseurs restent inchangés.

En cas d'expiration globale, chercher un tour en échec avec le diagnostic
`first_text_timeout_seconds` et l'étape interrompue. Comparer les tentatives
(fournisseur, modèle, erreur) et `assistant_rh_sse_first_text_seconds` aux
déconnexions. Ne pas exporter de questions ou de documents pour ce contrôle.
Le test `test_time_to_first_text_with_slow_analysis` simule séparément une
attente de 5 s à chaque étape avec un plafond réduit à 50 ms pour les tests.
Valider les seuils réels sur la sonde de staging avant promotion.

Une fermeture réseau n'est lancée qu'une fois. Elle dispose du délai restant
plus 150 ms de grâce, plafonné à 200 ms et au délai réseau configuré.
La fermeture et la lecture partagent cette échéance. Une tâche qui tarde à
s’annuler reste suivie en arrière-plan sans retarder la réponse.
Après un refus explicite, seule une liste d’indices entiers valides peut
rétablir des sources. Un booléen, une chaîne ou un indice hors plage invalide
la liste entière. En cas d'interruption, les métriques de l'étape indiquent
`interruption` et les tentatives de chat, sans le contenu des requêtes.
