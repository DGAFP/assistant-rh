# Workloads reporting & observabilité dans Kapsule (`assistant-rh-ingestion`)

Ces manifests déploient sur le pool `apps` existant (sans surcoût) :

1. **`rag-health-exporter`** (`Deployment` 1 réplica) :
   - Expose sur `:9108/metrics` les métriques corpus, évaluations, traces (`assistant_rh_rag_*`) et usages/feedbacks agrégés (`assistant_rh_usage_*`, `assistant_rh_feedback_*`), scrapées par Grafana Alloy (`monitoring`).
   - Utilise uniquement le rôle PostgreSQL `assistant_rh_observability` (lecture seule, `PGSSLMODE=verify-ca`).
2. **`feedback-grist-sync`** (`CronJob` `*/15 * * * *`, `Europe/Paris`, `concurrencyPolicy: Forbid`) :
   - Synchronise vers Grist :
     - la table `Feedbacks` (`feedback_id`, sans jamais écraser `hors_champs`, `missing_document`, `traite`) ;
     - la table `Questions` (Option 2A : toutes les questions avec et sans feedback sur fenêtre glissante `GRIST_QUESTIONS_WINDOW_HOURS=48`, pilotable via `public.reporting_settings` depuis l'admin Django Conversations).

## Prérequis avant mise en service

1. **Avant le déploiement de l'API**, appliquer la migration SQL `supabase/migrations/20261203120000_reporting_settings.sql` (nécessaire pour les nouvelles colonnes `chat_runs` et la table `reporting_settings`) ainsi que les droits `assistant-rh-infra/scripts/grant-observability-readonly.sql`.
2. Provisionner le Secret `scw-registry` (`kubernetes.io/dockerconfigjson`, identité `registry-pull`) dans le namespace `assistant-rh-ingestion`, puis synchroniser les Secrets applicatifs via `assistant-rh-infra/scripts/sync-observability-secrets.py`.
3. Remplacer les digests d'images (`@sha256:...`) et `GRIST_FEEDBACK_DOC_ID` / `GRIST_FEEDBACK_SINCE` (calé sur l'ouverture de la nouvelle prod pour éviter tout doublon avec l'ancienne base).
4. Valider un `--dry-run` ponctuel puis un job unique avant d'activer le `CronJob` :

```sh
kubectl -n assistant-rh-ingestion create job --from=cronjob/feedback-grist-sync feedback-grist-dry-run \
  --dry-run=client -o yaml | ... # ou surcharger --dry-run en args
```

5. En cas d'interruption ou de désactivation du réglage `grist_questions_sync_enabled` supérieure à `GRIST_QUESTIONS_WINDOW_HOURS` (48 h), lancer un rattrapage ponctuel avec `--questions-window-hours 0`.
6. Après validation en production, couper l'ancien cron Serverless `assistant-rh-feedback-grist-production` et l'ancien Serverless Container `assistant-rh-rag-health-prod`.
