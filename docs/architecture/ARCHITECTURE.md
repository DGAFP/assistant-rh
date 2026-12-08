# Architecture applicative — Assistant RH

> Mise à jour : 2026-12-07
> Périmètre : ensemble applicatif Assistant RH (`conversations`, `apps/api`, pipelines RAG / ingestion / reporting, observabilité et chaîne de livraison CI/CD).
> Voir aussi : [architecture infrastructure Scaleway](https://github.com/DGAFP/assistant-rh-infra/blob/main/docs/architecture.md) · [architecture hexagonale cible M4](hexagonal-split/01-target-architecture.md) · [pipeline RAG détaillé](../PIPELINE.md) · [schéma de base de données](../DATABASE.md).
> Tous les schémas sont des fichiers vectoriels SVG (`diagrams/*.svg`), prêts pour export slides / DAT / PNG / PDF.

---

## 1. Vue d'ensemble applicative

L'application repose sur un découpage **front/back hexagonal** déployé sur Scaleway Kapsule :

- **Conversations** (`DGAFP/conversations`, fork de La Suite numérique) porte l'interface utilisateur (Vite SPA), l'authentification individuelle (**ProConnect OIDC** + formulaire local technique en staging), les habilitations ministérielles, l'envoi des codes d'invitation (**Scaleway TEM**) et la délégation signée (Ed25519) vers l'API.
- **API Assistant RH** (`apps/api`, FastAPI) expose un contrat **OpenAI-compatible** (`/v1/chat/completions` SSE, `/v1/models`) ainsi que `/v1/feedback`, `/v1/documents`, `/v1/auth/*`, `/v1/admin/reporting` et `/healthz`, structurés en architecture hexagonale (`handlers` → `core` → `ports` → `db` / `gateways`).
- **Workloads d'ingestion & reporting** (`assistant-rh-ingestion`) exécutent `rag-health-exporter`, la synchronisation vers **Grist** (`feedback-grist-sync`) et la CLI `data-ingestion`.
- **Streamlit admin/ops** (`apps/streamlit-ui`) reste hors chemin public (exception DB directe allowlistée, périmètre legacy).

### Vue synthétique (slides / comité)

![Architecture applicative globale](diagrams/01-architecture-applicative.svg)

### Vue détaillée (DAT / ingénierie — composants, ports et flux)

![Architecture applicative détaillée](diagrams/01b-architecture-applicative-detaillee.svg)

---

## 2. Architecture détaillée du pipeline RAG V3

Chaque requête `/v1/chat/completions` crée un `RunContext` isolé (aucun état partagé entre requêtes) qui porte les snapshots de configuration, les résultats intermédiaires, les statuts fournisseurs et les événements de trace.

![Pipeline RAG V3](diagrams/02-pipeline-rag-v3.svg)

---

## 3. Pipelines de données, Computer Vision, ingestion et reporting

Deux flux complémentaires alimentent et exploitent la base `assistant_rh` :

1. **Ingestion documentaire (Manifeste Grist, OCR / Computer Vision VLM & Médaillon)** : portée par la CLI `data-ingestion` (`apps/data-ingestion-cli` + `packages/data-engineering`) et orchestrée par GitHub Actions + Scaleway Serverless Jobs :
   - **Manifeste / Référentiel unique Grist** (`utils/grist.py`) : source de vérité de tous les corpus (`uid`, `source_corpus`, `cle_bucket`, `abroge`, whitelists Légifrance `LEGIARTI…` / Service-Public `FXXXX`), alimentée avec la dropzone S3 `assistant-rh-sources-pdf` via la page d'import admin (`15_Import_Sources`).
   - **Conversion & Bronze** : conversion LibreOffice headless (`.doc/.docx/.xls/.xlsx` → PDF), cache Bronze content-addressed par `sha256` (`assistant-rh-bronze`) et archives XML DILA / PISTE.
   - **OCR & Computer Vision (Albert VLM)** : extraction OCR (`Albert /ocr`), classification et description des crops d'images (`image_annotation.py`, filtrage des visuels décoratifs vs captures procédurales informatives) et re-passe **vision pleine page** (`page_vision.py`, `is_risk_page` + garde-fou `is_faithful_reconstruction`, cache versionné `pvlogic3`) pour reconstruire les tableaux multi-colonnes et schémas à flèches aplatis par l'OCR.
   - **Processing Silver → Gold & Réconciliation** : sectionnement Markdown par ministère, extraction Q&A, résumés d'articles R2, **Data Quality Gates** (couverture ≥ 99 %, fraîcheur, intégrité), embeddings (Albert BGE-m3 1024d + Scaleway BGE 3584d), réconciliation atomique delta `sha256` (suppression cascade `abroge` / `a_supprimer` / orphelins), journalisation dans `rag_ingestion_runs` et **writeback bidirectionnel vers Grist** (`statut_ingestion`, `ingere_staging` / `ingere_prod`, `nb_chunks`, `hash_contenu`).
2. **Reporting & synchronisation Grist** : `feedback-grist-sync` (`CronJob` toutes les 15 min dans `assistant-rh-ingestion`), pilotable depuis l'admin Django Conversations via `/v1/admin/reporting` (`public.reporting_settings`).

![Pipelines Data Engineering, Computer Vision et Reporting Grist](diagrams/03-pipelines-data-reporting.svg)

---

## 4. Pipeline d'observabilité applicative

Quatre piliers collectés sans exposition de données personnelles (PII) :

- **Métriques temps réel API** (`:9109/metrics`) : HTTP/SSE, TTFT, pool SQL, stages RAG, fournisseurs IA.
- **Métriques métier, corpus & évaluations** (`rag-health-exporter`, `runtime-exporter` `:9108/metrics`).
- **Traces OTLP** (`apps/api` → Alloy `:4318` → **Cockpit Tempo**) : spans par étape et `rag.evidence` ≤ 16 Ko.
- **Logs corrélés & filtrés PII** (`X-Client-Request-Id` → `request_id` hex 32 chars) : Alloy n'émet que des événements à grammaire fixe (`assistant_rh_request`, `api_diagnostic`, `api_request_finished`, `feedback_grist_sync_finished`, `http_request`).

![Observabilité applicative et Cockpit](diagrams/04-observabilite-cockpit.svg)

---

## 5. Chaîne IaC, CI/CD par tags (ADR 0001) et Data Engineering

`main` est la seule branche permanente. Les livraisons Kapsule sont pilotées par **tags protégés** et réconciliées par **FluxCD** depuis Scaleway Container Registry (OCI) :

![Chaînes IaC, livraisons par tags et Data Engineering](diagrams/05-iac-cicd-pipelines.svg)
