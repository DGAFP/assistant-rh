# Workloads data, reporting & observabilité dans Kapsule (`assistant-rh-ingestion`)

Ce répertoire regroupe les manifests GitOps (Kustomize / Flux) de l'issue `#674` et des lots `#675` / `#676` :

## 1. Workloads permanents & reporting (pool `apps`, sans surcoût)

1. **`rag-health-exporter`** (`Deployment` 1 réplica, [rag-health-exporter.yaml](rag-health-exporter.yaml)) :
   - Expose sur `:9108/metrics` les métriques corpus, évaluations, traces (`assistant_rh_rag_*`) et usages/feedbacks agrégés (`assistant_rh_usage_*`, `assistant_rh_feedback_*`), scrapées par Grafana Alloy (`monitoring`).
   - Utilise uniquement le rôle PostgreSQL `assistant_rh_observability` (lecture seule, `PGSSLMODE=verify-ca`).
2. **`feedback-grist-sync`** (`CronJob` `*/15 * * * *`, `Europe/Paris`, [feedback-grist-sync-cronjob.yaml](feedback-grist-sync-cronjob.yaml)) :
   - Synchronise vers Grist `Feedbacks` (sans jamais écraser `hors_champs`, `missing_document`, `traite`) et `Questions` (fenêtre glissante `GRIST_QUESTIONS_WINDOW_HOURS=48`, pilotable via `public.reporting_settings` depuis l'admin Django Conversations).
   - `Questions.question_ts` accepte `Text` (ISO UTC), `Date` (jour UTC) ou `DateTime` (horodatage complet). Le job utilise le type configuré dans Grist.

## 2. Pipelines d'ingestion data quotidiens (pool dédié `ingestion`, `PRO2-XS` `0 -> 2`, `50 Go`)

Les 6 `CronJob`s delta exécutent chaque chaîne séquentiellement via `initContainers` (`backoffLimit: 0`, arrêt immédiat au premier échec) et passent les **quality gates** + **couverture embeddings 100 %** directement dans `PN-APP` sous le rôle lecture seule `assistant_rh_observability` :

| CronJob | Horaire (`Europe/Paris`) | Chaîne séquentielle | Manifest |
|---|---|---|---|
| `data-service-public-delta` | `23:15` | `medallion (--delta --from-grist)` → `ingest (--delta)` → `embeddings` → `quality gates` (RO) → `embeddings --check-only` (RO) | [cronjob-service-public.yaml](cronjob-service-public.yaml) |
| `data-legifrance-delta` | `23:30` | `medallion (--delta, 3500m/10Gi)` → `ingest (--delta)` → `embeddings` → `quality gates` (RO) → `embeddings --check-only` (RO) | [cronjob-legifrance.yaml](cronjob-legifrance.yaml) |
| `data-pdf-mi-delta` | `02:00` | `mi medallion --ingest` → `embeddings mi` → `embeddings mi --check-only` (RO) | [cronjob-pdf-mi.yaml](cronjob-pdf-mi.yaml) |
| `data-pdf-masa-delta` | `02:15` | `masa medallion --ingest` → `embeddings masa` → `embeddings masa --check-only` (RO) | [cronjob-pdf-masa.yaml](cronjob-pdf-masa.yaml) |
| `data-pdf-matte-delta` | `03:30` | `matte medallion --ingest` → `embeddings matte` → `embeddings matte --check-only` (RO) | [cronjob-pdf-matte.yaml](cronjob-pdf-matte.yaml) |
| `data-pdf-mso-delta` | `03:45` | `mso medallion --ingest` → `embeddings mso` → `embeddings mso --check-only` (RO) | [cronjob-pdf-mso.yaml](cronjob-pdf-mso.yaml) |

Les six `CronJob`s sont actifs en production (`suspend: false`). Le contrôle de couverture Légifrance cible `rag_chunks_dgafp`, la table d’articles alimentée par le delta.

## 3. Procédure de mise en service (Lots 1 à 5)

1. **Infra (`assistant-rh-infra`)** :
   - Appliquer `envs/production/infra` (pool Kapsule `ingestion` `0..2`, `PRO2-XS`, `50 Go`, label `k8s.scaleway.com/workload=ingestion`, taint `k8s.scaleway.com/workload=ingestion:NoSchedule`, IAM `ingestion` `ObjectStorageFullAccess`).
   - Appliquer `monitoring/access.yaml` (RBAC `batch/jobs` sur `assistant-rh-ingestion` + Service `assistant-rh-collector`).
2. **SQL (en admin Postgres sur `assistant_rh`)** :
   - Appliquer `supabase/migrations/20261203120000_reporting_settings.sql`
   - Appliquer `assistant-rh-infra/scripts/grant-observability-readonly.sql` (RO, tables auth révoquées)
   - Appliquer `assistant-rh-infra/scripts/grant-ingestion-readwrite.sql` (RW corpus, tables auth révoquées, tables chat/feedback en RO)
3. **Secrets Kubernetes (`assistant-rh-ingestion`)** :
   - Provisionner `scw-registry` (`kubernetes.io/dockerconfigjson`, identité `registry-pull`).
   - Synchroniser `rag-health-runtime` + `feedback-grist-runtime` + `scaleway-database-ca` via `assistant-rh-infra/scripts/sync-observability-secrets.py`.
   - Synchroniser `ingestion-runtime` (et optionnellement Secret Manager `/assistant-rh/production/ingestion`) via `assistant-rh-infra/scripts/sync-ingestion-secrets.py`.
4. **Build & épinglage des 9 images (`rg.fr-par.scw.cloud/assistant-rh-production/*`)** :
   - Lancer le workflow GitHub Actions **Build Ingestion & Observability Images (Kapsule)** (`build-ingestion-images.yml`) sur `kapsule-production`, télécharger l'artefact `digests.json`, puis épingler :
     ```bash
     python3 scripts/k8s_data_jobs.py pin-digests --digests-file digests.json
     ```
   - Renseigner `GRIST_FEEDBACK_DOC_ID` et `GRIST_FEEDBACK_SINCE` dans `feedback-grist-sync-cronjob.yaml`.
5. **Déploiement & recette (Mode M1 : CLI `scripts/k8s_data_jobs.py`)** :
   ```bash
   kubectl apply -k deploy/ingestion/

   # 1) Validation feedback-grist-sync en dry-run
   python3 scripts/k8s_data_jobs.py run --source feedback-grist-sync --mode apply --grist-dry-run --wait

   # 2) Validation d'un run plan (aucune écriture DB, valide l'autoscale 0 -> 1 -> 0)
   python3 scripts/k8s_data_jobs.py run --source service-public --mode plan --wait

   # 3) Premier delta complet service-public (medallion -> ingest -> embeddings -> gates RO)
   python3 scripts/k8s_data_jobs.py run --source service-public --mode apply --confirm-prod --wait

   # Exemples de lancements manuels ponctuels :
   python3 scripts/k8s_data_jobs.py run --source r2 --target-env staging --mode generate --r2-limit 50 --wait
   python3 scripts/k8s_data_jobs.py run --source r2 --mode generate --r2-limit 50 --confirm-prod --wait
   python3 scripts/k8s_data_jobs.py run --source r2 --mode apply --r2-reviewed-cache --confirm-prod --wait
   python3 scripts/k8s_data_jobs.py run --source legifrance-bulk-dump --mode apply --confirm-prod --wait
   python3 scripts/k8s_data_jobs.py run --source quality-gates --mode apply --wait
   ```
6. **Cutover (Lot 5, après bascule DNS `assistant-rh.beta.gouv.fr`)** :
   - Vérifier que les six `CronJob`s data sont actifs et que leurs exécutions remontent dans Cockpit. Pour gérer les alertes, utiliser `monitoring/alerts.py --env production --include-api --include-ingestion ...`.
   - Couper `DATA_PROD_CRON_ENABLED` sur les anciens Serverless Jobs, désactiver `assistant-rh-feedback-grist-production` et stopper `assistant-rh-rag-health-prod`.
   - En cas d'interruption de `grist_questions_sync_enabled` supérieure à 48 h, lancer un rattrapage ponctuel : `python3 scripts/k8s_data_jobs.py run --source feedback-grist-sync --mode apply --grist-questions-window-hours 0 --confirm-prod --wait`.
