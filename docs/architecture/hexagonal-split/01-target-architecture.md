# Architecture cible M4 — core interne à `apps/api`

> Référence : [décisions D3 à D5, D17 et D19](06-decisions.md).
> Pour la vue globale à jour (Conversations, pipelines d'ingestion, observabilité OTLP/Cockpit, Grist et CI/CD), voir [ARCHITECTURE.md](../ARCHITECTURE.md).

## Vue d'ensemble

![Architecture hexagonale apps/api](../diagrams/06-api-hexagonale.svg)

Le nœud `packages/rag-pipeline` reste une dépendance legacy de certaines pages admin/éval après M4 ; il n'est ni sur le chemin public ni une preuve du nouveau runtime. Aucun avertissement UI n'est requis pour ces pages non publiques. Leur repointage et le retrait de ce nœud appartiennent à `admin-hardening` ; le runner D3 via API reste la preuve canonique.

## Arborescence cible

```text
apps/api/
├── pyproject.toml            
├── moon.yml                  
├── src/assistant_rh_api/
│   ├── __init__.py           
│   ├── bootstrap.py          # Assemblage des services avec leurs adaptateurs
│   ├── core/                 
│   │   ├── chat.py           
│   │   ├── feedback.py       
│   │   ├── documents.py
│   │   ├── catalog.py        
│   │   ├── auth.py           
│   │   ├── reporting.py      
│   │   ├── health.py         
│   │   ├── pipeline/
│   │   │   ├── __init__.py
│   │   │   ├── pipeline.py
│   │   │   ├── stage_metrics.py
│   │   │   ├── trace_export.py
│   │   │   └── trace_projection.py
│   │   ├── ports/
│   │   ├── models/
│   │   ├── errors/
│   │   ├── ministry_policy.py
│   │   └── prompt_policy.py  
│   ├── handlers/             
│   │   ├── app.py            
│   │   ├── chat.py / chat_stream.py
│   │   ├── models.py          
│   │   ├── feedback.py          
│   │   ├── documents.py
│   │   ├── reporting.py
│   │   ├── health.py         
│   │   └── auth.py           
│   ├── db/                   
│   │   ├── search_store.py / search_catalog.py
│   │   ├── content_store.py / documents.py
│   │   ├── run_store.py / run_summary.py
│   │   ├── settings_stores.py
│   │   ├── auth_stores.py / login_limits.py
│   │   ├── feedback_store.py 
│   │   ├── reporting_store.py
│   │   └── pool.py / dsn.py  
│   └── gateways/             
│       ├── chat.py / embeddings.py / rerank.py
│       ├── delegation.py / auth.py
│       ├── documents.py
│       └── otlp.py
└── tests/
    ├── core/                 
    ├── db/                   
    ├── gateways/
    ├── handlers/             
    └── integration/          
```

## État par requête

`ChatService` crée un `RunContext` isolé pour chaque requête. Il porte les identifiants, le scope ministère, les snapshots et révisions de config/prompts/acronymes, les résultats intermédiaires, les outcomes providers, les timings et les événements de trace. Chaque étape produit un événement structuré ; la sélection finale de sources est extraite séparément dans `chat_run_sources`. Le run, ses sources finales et ses traces sont persistés dans une même transaction avant la réponse terminale, puis les spans OTLP sont exportés en best-effort vers Grafana Alloy (`:4318`) / Cockpit Tempo. Les pools, clients, secrets et caches process restent dans les adaptateurs et n'y figurent jamais.

Les ports et adaptateurs partagés ne stockent aucun résultat de requête. Le détail des champs, des états historiques à supprimer et des contrats de concurrence est tenu dans l'[audit d'isolation A5](07-runtime-isolation-audit.md#runcontext-minimal).
