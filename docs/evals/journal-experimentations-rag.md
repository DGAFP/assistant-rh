# Journal des expérimentations RAG — goldset `baseline_v1` (100 questions)

> **Règle d'équipe : chaque run d'eval lancé = une entrée dans ce journal**, avec
> ce qui a changé depuis le run précédent, les résultats agrégés et la lecture
> qu'on en fait. Sans ça, les chiffres sont ininterprétables deux jours plus tard.
> Les runs vivent dans `rag_quality_eval_runs` (staging) ; le CLI est
> `scripts/run_rag_quality_eval.py` (comparaison de baseline intégrée via
> `--baseline-run-id`).

## Panel et métriques

- **Panel** : questions taguées `baseline_v1` (~100 ; sélection `--any-goldset --tag baseline_v1`).
  Répartition : ~57 manual, 14 Service-Public, 12 MATTE, 11 synthetic, 4 MSO, 2 DGAFP
  (+ goldset `mi_mso_v1` créé le 06/07 : 10 MI + 6 MSO, tag séparé).
- **Métriques** : `judge_pass_rate` (judge qwen3-235b-a22b-instruct-2507, Scaleway),
  `doc_recall`/`hit_rate` (matching d'ids déterministe), RAGAS, et depuis le 06/07
  `retrieval_gap_rate` (part des questions sans aucun gold doc retrouvé).
- **Générateur & sélecteur** : `openweight-large` = `gpt-oss-120b` (Albert), temp 0,
  fenêtre 131k. Non déterministe malgré temp 0 → ne jamais conclure sur un
  single-shot, toujours comparer à périmètre constant.

---

## Run 19 — `baseline_v1_canonical_20260629` (29/06/2026) — LA baseline legacy

- **Corpus** : MATTE/MSO legacy (notebooks one-shot), avant Phase D.
- **Résultats** : judge_pass **0,58** — MATTE 0,67 · SP 0,71 · manual 0,53 · synthetic 0,73 · MSO 0,25 · DGAFP 0,50. doc_recall 0,297.
- **À savoir pour comparer** : les bons scores venaient en partie de l'**injection
  de documents entiers** (fiches MATTE complètes dans le contexte) ; `mso` absent
  des tables de retrieval (déjà) ; goldset avec défauts découverts plus tard
  (golds du régime privé, art. 2-8, etc.).

## Run 45 — `phase-d-rebuild-20260705` (05/07 soir) — post-rebuild, avant fixes

- **Changements** : reconstruction MATTE (49 docs, 2535 chunks) + MSO (16 docs,
  1219 chunks) via pipeline médaillon Grist+OCR (PR #266/#267), migration
  backfill-before-cutover, REINDEX IVFFLAT.
- **Résultats** : judge_pass **0,21** — MATTE 0,42 · SP 0,57 · manual 0,12 · synthetic 0,00.
- **Lecture (autopsie)** : PAS une régression de chunking — hit_rate MATTE stable
  (0,92), faithfulness stable. Trois mécanismes :
  1. **Sélecteur famélique** : 1,7 section servie en moyenne (sur 10 offertes) —
     tolérable avec les gros chunks legacy, fatal avec les sections QNA fines.
  2. **Doc-entier perdu** : les `doc_markdown` OCR sont ~3-5 % plus longs → la
     fiche MATTE 6 (5 144 tk) passait 144 tokens au-dessus du seuil
     `doc_entire_threshold_wide=5000` → section de 334 tk servie au lieu de la
     fiche → « je n'ai pas trouvé » sur du contenu présent.
  3. **Artefacts goldset** : gold_doc_ids legacy morts après rebuild.

## Run 52 — `post_ingestion_refactor_20260705` (nuit 05→06/07) — fixes contexte

- **Changements** (PR #271, mergée avant le run) :
  - `SelectorConfig.min_kept_sections=4` (plancher : complément au rang d'agrégation) ;
  - `doc_entire_threshold_wide` 5000 → 9000 ;
  - goldset : pont legacy→nouveau sur les 16 questions MATTE/MSO d'iteration2_V1.
- **Résultats** : judge_pass **0,26** — **MATTE 0,75 (> baseline 0,67 ✅)** ·
  SP 0,64 · manual 0,12 · synthetic 0,00 · MSO 0,25. Contextes servis : 3,2 en moyenne (vs 1,6).
- **Lecture (audit sur pièces, 45 dossiers + décomposition des caps)** : les 74 fails =
  **35 retrieval** (47 %) + **22 goldset** (30 %) + **9 juge trop sévère** (12 %) +
  **8 vraies fautes de génération** (11 %). L'écart global vs run 19 venait surtout
  du **cap dur `no_expected_source_retrieved`** (pass impossible si hit_rate=0 par
  matching d'ids — 29 cas dont 18 artefacts d'ids) et des golds défectueux.
  Le seul corpus modifié (MATTE) **dépasse sa baseline**.

## Run 54 — `retrieval_probes_topk_20260705` (06/07 matin) — élargissement amont

- **Changements** (PR #272 mergée) : `SET ivfflat.probes=15` (le retriever scannait
  **1 % des listes** d'index depuis toujours — défaut PostgreSQL probes=1) ;
  `initial_top_k` 15→30 (code) et `v3_initial_top_k` 20→30 (runtime staging).
- **⚠️ Run contaminé** : corrections goldset (ponts, golds réécrits) appliquées
  PENDANT le run — ses questions mélangent deux régimes de gold.
- **Résultats** : judge_pass **0,26** (= run 52) — mais retrieval en net progrès :
  hit_avg 0,36→**0,43**, doc_recall 0,241→**0,318**, questions sans gold 64→52.
- **Lecture** : les gains de retrieval ne convertissent pas car (1) l'entonnoir a
  un **étage rigide** : chunks bruts 110→160 mais sections offertes au sélecteur
  plafonnées à 10,0 pile (`section_rerank_top_k=10` / `v3_rerank_top_k`) ;
  (2) l'ancien juge (cap dur) tournait encore ; (3) flips de variance symétriques
  (6 gagnées / 6 perdues, toutes coté juge).

## Changements du 06/07 non encore mesurés par un run complet

- **PR #273 (mergée)** : cap retrieval → **soft** (ne bloque plus le pass, évalué
  sur le score pré-soft) + `retrieval_gap_rate` ; doctrine corpus réglementaire
  dans le prompt judge (jamais de savoir externe, refus correct sur contexte
  insuffisant = `retrieval_gap`, complétude ancrée ≠ contradiction,
  contradiction matérielle = citations exigées) ; **scope ministériel de l'eval**
  (`--ministry-scope`, défaut `per-question` : une question MATTE/MSO/MI/MASA est
  évaluée dans le scope de SON ministère, comme dans l'app — la sonde en scope
  « all » montrait des contaminations inter-ministères, ex. question MSO répondue
  depuis un doc MASA).
- **PR #274 (ouverte)** : `section_rerank_top_k` 10→16 (l'étage rigide) +
  overrides CLI `--selector-model` / `--section-rerank-top-k` pour les A/B
  (la config runtime est partagée, deux runs parallèles doivent surcharger localement).
- **Goldset** : `mi_mso_v1` créé (20 questions Paul : 10 MI + 10 MSO, dont 4 mises
  à jour en place sur iteration2_V1) ; 4 golds corrigés (177 : congé parental
  régime privé→FP ; 205/206 : art. 2-8 projet→art. 45 ; 219 : arithmétique) ;
  q195 (« name ») retirée du panel ; pont legacy étendu à tout `baseline_v1` ;
  références « Décret 86-83, Article N » résolues via `metadata->>'num_norm'`
  (93 docs Légifrance) — restent 7 questions citant des articles **abrogés**
  (recodification 2025) à réviser sur le fond.

## Runs 58 & 59 — A/B sections vs modèle sélecteur (06/07) — INTERROMPUS à 22/100

Les deux partageaient : probes+top_k, juge découplé+doctrine, goldset corrigé,
scope « all » (lancés avant le per-question), baseline de comparaison = run 52.

- **Run 58** `ab_sections20_20260706` : `--section-rerank-top-k 20`, sélecteur gpt-oss.
- **Run 59** `ab_selector_mistral_20260706` : `--selector-model mistral-medium-2508`, 10 sections.
- Sonde qualitative pré-run (6 questions × 2 variantes) : **0 refus / 12**,
  gold MSO dans le contexte (le scope fonctionne).
- **Résultats appariés à l'arrêt (22 questions communes, décision d'interrompre)** :
  - judge_pass identique : **0,59 (A) = 0,59 (B)** (réf. 52 sur ces questions : 0,64)
    → **le modèle du sélecteur n'est pas le levier** ; gpt-oss conservé.
  - Avantage secondaire à A : hit 0,73 vs 0,68, refus 1 vs 3
    → **20 sections retenues**.
  - **MSO 3/3 pass** dans les deux runs — première fois de la campagne
    (plafonné 0,25 depuis le run 19) : le triptyque scope + juge découplé +
    goldset enrichi débloque le corpus reconstruit.
  - **MATTE 0,56 vs 0,75 (run 52, mêmes questions)** dans les deux variantes :
    la contamination inter-ministères du scope « all » coûte cher (le
    Vademecum MSO pollue les réponses MATTE — il n'existait pas dans les
    tables du run 52). Confirme la décision de passer au scope per-question.
- **Décision** : arrêt à 22/100 (les deux hypothèses étaient tranchées), runs
  marqués `aborted` en base, remplacés par le run 60.

## Run 60 — `per_question_scope_20260706` — scope par ministère (en cours)

- **Changements vs 58/59** : `--ministry-scope per-question` (défaut du CLI
  depuis 4411ea1) — chaque question ministérielle évaluée dans le scope de SON
  ministère ({ministère} + service_public + dgafp), comme dans l'app ;
  `--section-rerank-top-k 20` (gagnant de l'A/B) ; sélecteur gpt-oss (idem).
- **Hypothèses** : récupérer les points MATTE perdus à la contamination ;
  conserver MSO à ~1,0 ; c'est la config candidate pour devenir la nouvelle
  baseline de référence.
- **⚠️ Chantier parallèle (06/07, Paul)** : correction en cours des erreurs de
  **mismatch doc_id / short_id** qui faussent plusieurs maillons (résolution
  des golds, matching retrieval, liaisons sections/chunks). Si les fixes
  touchent la base pendant le run 60, celui-ci sera partiellement contaminé
  (même précédent que le run 54) — à re-baseliner après la stabilisation.
- **INTERROMPU (id 61, aborted)** avant résultats : fixes doc_id/short_id en
  cours en base. À relancer après stabilisation — même config, plus la règle
  ci-dessous.
- **Règle de scope ajoutée (décision Paul 06/07)** : les questions `manual`
  (57/100 du panel, collectées auprès d'agents MATTE) suivent le **parcours
  MATTE** en mode per-question (scope matte + tables partagées), pas le scope
  complet. `synthetic`/`DGAFP`/`Service-Public` restent en scope complet.

## Runs 67 / 68 / 69 — ANNULÉS : bug de gold_doc_ids (régression #276)

Le run 67 (id 67) puis les relances 68/69 ont révélé une **régression de #276**
qui corrompt les métriques retrieval et **biaise le juge** :

- **Symptôme** : `hit_rate=0` généralisé sur MATTE/MSO/MI alors que le gold est
  **servi dans le contexte** (recompute avec la colonne → hit=1.0). Le juge
  reçoit `retrieval_diagnostics` (hit_rate, `missing_gold_sources`) → nourri de
  faux « sources manquantes », il pénalise à tort les corpus à gold-UUID.
- **Cause racine** (après une première fausse piste `_column_exists`) :
  `run_eval` **écrasait** `question.gold_doc_ids` (colonne pré-résolue : pont
  par similarité de titres MATTE/MSO + résolution décrets) par
  `resolve_gold_doc_ids(gold_sources, maps)` — qui ne sait PAS mapper les
  F-codes/annexes MATTE vers un doc_id (short_ids ministériels = hex). run 52
  (pré-#276) utilisait la colonne → MATTE hit=1.0 ; runs 67+ re-résolvaient →
  hit=0.
- **Fix (PR #277)** : deux commits — (a) `_column_exists` supprimé (probe sur
  connexion séparée qui dégradait en silence → fail loud sur la connexion
  partagée) ; (b) `merge_gold_doc_ids` = **UNION** colonne curée ∪ résolution
  runtime, au lieu d'écraser. Vérifié en run réel (70) : q3 hit 0.0 → **1.0**.
- **Signaux directionnels avant annulation** (à re-mesurer proprement) : global
  provisoire ~0,65 ; **apparié vs run 52 = +12 pts** ; vs run 19 = +3 (mais
  DÉPRIMÉ par le bug sur MATTE/MSO/MI, donc plancher) ; MI 0,80, manual 0,78,
  MSO 0,50 (2× le run 19), SP 0,55. **SP** : le retrieval SP est réglé (5/6
  échecs ont le doc), les fails sont désormais en aval (1 génération fautive,
  1 sélecteur `all_rejected` → 0 section servie, nuances juge).

## Run 70 — `reference_v1_union_20260706` (run id **70**) — RÉFÉRENCE PROPRE ✅

Identique au run 67 (115 q, per-question + manual→MATTE, 20 sections, gpt-oss,
juge découplé+doctrine) **plus le fix gold_doc_ids (PR #277)**. Premier run où
le juge reçoit des diagnostics retrieval corrects sur tous les corpus.

- **Résultats (115/115)** : judge_pass **0,643** · hit_rate **0,791** (honnête,
  était corrompu à 0 sur MATTE/MSO avant le fix) · doc_recall 0,591.
  Par corpus : MI **0,80** · synthetic 0,73 · SP 0,64 · manual 0,63 · MSO 0,60 ·
  MATTE 0,58 · DGAFP 0,50.
- **Comparaisons appariées (SQL, sous-ensemble commun)** :
  - vs **run 52** (dégradé) : **+34 pts** (0,61 vs 0,27) — spectaculaire mais
    flatté par le fait que run 52 était un mauvais run (cap dur + gpt-oss du soir).
  - vs **run 19** (vraie baseline legacy) : **+4 pts** (0,61 vs 0,57) — LE signal
    honnête. Modeste, avec redistribution : MSO/MI/manual up, **MATTE en retrait**
    (0,58 vs 0,73 : le rebuild Phase D perd l'injection de fiches entières du legacy).
- **Audit des 10 échecs MATTE/SP (workflow 10 agents)** — **7 fixables / 3 plancher** :
  - **SÉLECTEUR affame le générateur (q11, q16, q17)** = levier majeur : q16
    `all_rejected` → 0 section servie ; q11/q17 doc gold récupéré (hit=1) mais
    mauvaises sections servies (heading générique au lieu du passage porteur).
  - **JUGE trop sévère (q15, q23)** : pénalise la complétude vs des détails du
    gold ABSENTS du contexte servi (issus d'une autre fiche non servie) → juger
    la complétude vs le servable, pas vs un gold plus large.
  - **GOLD défectueux (q32)** : omet l'IM 545 déconcentré (la réponse le donne).
  - **RETRIEVAL_MISS (q2)** : fiche 1 L332-22 pas récupérée (cas historique).
  - **Plancher irréductible (q1, q3, q21)** = vraies fautes de génération (refus
    CDIsation obligatoire ; IFC « suspendue » à tort ; 100 % vs 90 % congé
    maladie) — le juge a raison, doctrine réglementaire. Fidélité de génération.
- **Bilan** : MATTE/SP ~0,56 n'est PAS un plafond dur — 70 % des échecs fixables
  (sélecteur surtout), 30 % plancher de fidélité. Fixer sélecteur + juge ≈ +5-7 pts.

### Diagnostic ISO-JUGE — régression MATTE legacy → Phase D (expérience du 06/07)

Question de Paul : le brut MATTE 0,73 (run 19) → 0,58 (run 70) est-il une vraie
régression, ou du sous-jugement historique + dérive du juge ? **Méthode** :
re-juger les réponses FIGÉES de run 19 (legacy) ET de run 70 (Phase D) avec le
MÊME juge actuel + gold corrigé (`scratchpad/rejudge_matte.py`, 2 passes/question
pour lisser le bruit). Ça isole la qualité de génération.

- **Résultat** : run 19 re-jugé **0,750** vs run 70 re-jugé **0,667** → **vraie
  régression de ~8 pts** (pas un artefact). Le « −15 » brut était surestimé (dérive
  juge + bug gold). run 19 était à 0,73 ancien juge → 0,75 nouveau juge : **legacy
  PAS significativement sous-évalué** sur MATTE.
- **Mécanisme (2 questions, même cause)** : q2 (L332-22) — legacy récupérait la
  fiche 1, Phase D ne la récupère plus (retrieval/chunking) ; q11 (proration RTT)
  — legacy servait la **fiche entière** (passage porteur inclus), Phase D sert
  3,5 sections mais pas la bonne (famine sélecteur). **L'injection fiche-entière
  du legacy garantissait le passage-réponse ; le chunking fin le délivre moins
  fiablement.** = exactement le levier priorité 1. Régression réelle mais bornée
  et diagnostiquée ; le correctif sélecteur devrait la refermer.
- À faire : même re-jugement iso-juge sur SP/MSO (SP non rebuild → une baisse y
  serait pipeline, pas corpus).

## Ablation config + candidat v2 — récupération MATTE/SP (06/07)

**Question de Paul** : « à la base on n'avait pas les probes, on était à k30, c'était
plus simple » — mes changements de config Phase D (tunés en partie contre des
métriques CORROMPUES par le bug gold_doc_ids) ont-ils fait régresser MATTE/SP ?

**Diff config run 19 (bon MATTE/SP) → run 70** : 5 deltas, tous introduits par moi :
`initial_top_k` 20→30, `ivfflat_probes` (1)→15, `section_rerank_top_k` 10→20,
`doc_entire_threshold_wide` 5000→9000, `min_kept_sections` off→4.

**Ablation (20 cas, appariés vs run 70 : MATTE 0,56 / SP 0,50)** — un param reverté à la fois :
- reverter `probes` OU `min_kept` → MATTE↑ ET SP↑ (les deux aident les deux corpus).
- reverter `top_k` OU `rerank` → MATTE↑ mais SP indifférent ; reverter les 4 (full simple)
  → MATTE 0,78 mais **SP 0,40** (top_k=20+rerank=10 affament SP).
- **Sweep offline retrieval** : `probes=5` = sweet spot (recall 0,92 comme 15, mais
  Alan 0,25 vs 0,58) ; `probes=1` perd du recall (0,83) ; `probes=15` le plus bruité.

**Scope SP corrigé (question de Paul)** : les questions source=Service-Public/synthetic/
DGAFP tournaient en scope COMPLET (`matte,mso,mi,masa,sp,dgafp`) = pool le plus bruité,
irréaliste. Or 55/68 des questions manual+MATTE ont leur gold dans SP/Légifrance (donc
matte-path suffit) et aucun agent réel n'interroge tous les ministères → **toute source
non ministérielle suit désormais le parcours MATTE** (matte+sp+dgafp).

**Candidat v2** (`probes=5` + `min_kept=0` + scope matte-path pour SP ; top_k=30/rerank=20/
doc_entire=9000 inchangés) — 20 cas appariés vs run 70 :
| Corpus | candidat v2 | run 70 | run 19 (cible) |
|---|---|---|---|
| MATTE | **0,78** | 0,56 | 0,73 ✅ |
| Service-Public | **0,70** | 0,50 | 0,71 ✅ |
| GLOBAL | **0,75** | 0,55 | — |
- Décomposition : fix scope SP → SP +20 ; probes 15→5 → MATTE +22 ; min_kept→0 aide les deux.
- Les 3 changements sont justes **sur le fond** (probes 15 sur-bruité, min_kept force des
  sections = risque d'invention réglementaire, scope complet irréaliste), pas des hacks d'éval.
- **`candidate_v2_20260706` = full run 115 — RÉSULTATS** : judge_pass **0,678**
  (run 70: 0,643). Apparié **+4 vs run 70**, **+9 vs run 19** (99 communes: 0,68 vs 0,59).
  Par corpus : MI 0,90 · **SP 0,79** (run 19 0,71, dépassé) · synthetic 0,73 ·
  **MATTE 0,75** (run 19 0,73, récupéré) · manual 0,63 · **MSO 0,40 (régression)** · DGAFP 1,00.
  **Objectif MATTE/SP atteint.** Seule ombre : MSO 0,60→0,40 (le plancher min_kept
  l'aidait). Accepté temporairement — fix propre = **override config PAR MINISTÈRE**
  (MSO garde le plancher, les autres non), au backlog.
- **Défauts de config committés** : `ivfflat_probes` 15→5, `min_kept_sections` 4→0
  (config.py, code-only, non mappés runtime). Scope SP→matte-path = eval-only
  (l'app scope par groupe). Ces 3 changements sont justes sur le fond, pas des hacks.

## Backlog priorisé (état au 06/07)

0. **[PRIORITÉ 1] Famine du sélecteur** (audit run 70 : 3/10 échecs MATTE/SP) —
   deux sous-fixes : (a) plancher `all_rejected` : servir un top-N minimum quand
   le pool contient un hit (q16 : 0 section servie → refus forcé) ; (b) garantir
   que la section PORTEUSE d'un doc `hit=1` survive à la sélection (q11/q17 :
   heading générique servi au lieu du passage-réponse). Généralise au-delà de MATTE/SP.
0bis. **[PRIORITÉ 2] Calibration juge : complétude vs servable** (q15, q23) — ne
   pas pénaliser des détails du gold absents du contexte servi (les attribuer au
   retrieval/sélecteur, pas à la génération).
0ter. **Nettoyer la colonne `gold_doc_ids`** : le pont a APPENDU les UUID aux
   labels bruts → double-comptage qui sous-estime `doc_recall` (pas `hit_rate`).
0quater. **Fidélité de génération** (plancher : q1/q3/q21) — vraies fautes
   réglementaires malgré contexte correct ; prompt/vérification/modèle.
1. Résultats 58/59 → merger #274, choisir le modèle du sélecteur.
2. Recherche hybride BM25+dense par défaut (index GIN déjà en place ; nbsp SP à
   normaliser d'abord — 46 % des chunks SP en contiennent, cf. reprise PR #183).
3. Reprise PR #183 : parser XML SP (Introduction/préambule perdus à l'ingestion)
   + ré-ingestion SP ; généraliser l'injection d'intro pour les docs > seuil doc-entier.
4. Multi-query (2-3 reformulations + fusion RRF).
5. Goldset : 7 questions sur articles abrogés ; régénérer les golds synthetic sur
   le nouveau corpus ; valider la question MI n°9 (formulée par l'assistant, cellule vide).
6. Contextual retrieval (préfixer titre doc + chemin de section avant embedding — re-embed).

---

## Runs 112 (qwen3) + 113 (Claude) — `baseline_v1_*_20260716` (16/07) — protocole 2 runs : dérive + bascule de juge

**Objet** : établir la référence propre du Jalon 3 sur le vrai goldset (tag `baseline_v1`, **99 Q réelles résolues** : manual 56, Service-Public 14, MATTE 12, synthetic 11, MSO 4, DGAFP 2), et pouvoir se fier au run Claude comme nouvelle baseline en isolant deux effets.

**Protocole — deux runs, MÊME panel (99 Q), MÊME config `rag_config`, `--ministry-scope per-question`, `--skip-ragas`** :
- **Run A — juge Scaleway `qwen3-235b`** (identique à Run 70) : *contrôle de dérive*. Si `hit_rate`/`doc_recall` PAR CORPUS ≈ Run 70, le système (retrieval/génération sur la DB staging courante) n'a pas dérivé depuis le 05-06/07.
- **Run B — juge OpenRouter `anthropic/claude-sonnet-4.5`** (PR #318) : *nouvelle baseline*. À panel + système identiques à A, seul le juge change ⇒ B − A = effet pur de la bascule de juge.

**Changements depuis Run 70** : juge migré qwen3 → Claude (#318) ; corpus MASA re-traité par la re-passe vision (#319 + durcissement #320) — mais **`baseline_v1` sans question MASA**, donc ces runs ne mesurent pas le fix OCR (sonde dédiée `contrat-avenant-schemas`, 5/6). Panel 99 vs 115 au Run 70 (union plus large) → comparaison per-corpus, pas 1:1.

**Réf Run 70** (juge qwen3, n=115) : pass=0.643, hit_rate=0.791, doc_recall=0.591.

**Résultats** (99 Q, `--skip-ragas`, `--ministry-scope per-question`) :

| | Run A #112 (qwen3) | Run B #113 (Claude) |
|---|---|---|
| judge_pass_rate | **0.657** | **0.556** |
| hit_rate_avg | 0.747 | 0.747 |
| doc_recall_avg | 0.598 | 0.598 |
| retrieval_gap_rate | 0.253 | 0.253 |

Métriques déterministes (hit/recall/gap) **identiques** entre A et B (même panel + même système, seul le juge change) ⇒ l'écart de pass est l'effet PUR du juge.

`judge_pass` par corpus (qwen3 → Claude) :
| source | n | qwen3 | Claude | hit |
|---|---|---|---|---|
| manual | 56 | 0.57 | 0.48 | 0.63 |
| Service-Public | 14 | 0.79 | 0.71 | 1.00 |
| MATTE | 12 | 0.75 | 0.58 | 0.92 |
| synthetic | 11 | 0.64 | 0.73 | 0.91 |
| MSO | 4 | 1.00 | 0.75 | 0.75 |
| DGAFP | 2 | 1.00 | 0.00 | 0.50 |

Échecs Claude (44/99) par catégorie : **incomplete 18, retrieval_gap 16**, wrong_law 5, quality_gate_failed 3, gold_answer_alignment 1, refusal 1.

**Lecture** :
1. **Dérive (A #112 vs Run 70, même juge qwen3)** : `doc_recall` 0.598 ≈ 0.591, `pass` 0.657 ≈ 0.643 → **aucune dérive** ; le système sur la DB staging est stable depuis le 05-06/07. Le run Claude est donc une baseline fiable. (L'écart de `hit_rate` global 0.747 vs 0.791 vient de la composition du panel : 99 vs 115 questions, non d'une régression.)
2. **Bascule de juge (B − A = −0.101)** : **Claude ~10 pts plus sévère** que qwen3 à réponses identiques (temp 0). Plus marqué sur MATTE (−0.17) et MSO/DGAFP (petits n, bruit) ; Claude est même un peu plus indulgent sur synthetic (+0.09).
3. **Baseline J3 (Claude) = 0.556**. Deux leviers dominent les échecs : **génération incomplète (18)** et **trou de retrieval (16)** — le corpus `manual` (56 Q, hit=0.63) porte l'essentiel des trous. Cohérent avec le constat #67 (le générateur refuse/incomplet malgré un contexte parfois correct). MASA non couvert par ce goldset (sonde `contrat-avenant-schemas` 5/6 en parallèle).

**Caveats** : juge single-shot (variance ±1 dimension par question) ; DGAFP n=2 et MSO n=4 non significatifs ; RAGAS sauté (judge + déterministe seulement).

---

## Run 115 — `baseline_v1_claude_minkept4_20260716` (16/07) — A/B P1 : largeur de contexte (min_kept_sections 0→4)

**Hypothèse** (deep-dive J3, scratchpad `j3-diagnostic-retrieval-granularite`) : le levier dominant est le **retrieval de granularité** — le bon DOC est retrouvé (hit=1.0) mais la SECTION-réponse n'est pas servie (selector élague à 1-2 contextes, min_kept=0). Servir ≥4 sections devrait inclure la section-réponse borderline (cf. #67 : schéma rang 19, frontière rerank_top_k=20).

**Setup** : panel `baseline_v1` (99 Q), juge Claude, `--ministry-scope per-question`, `--skip-ragas`, **seul changement vs #113** : `min_kept_sections` 0 → 4.

**Résultats** (vs baseline #113) :
| | #113 (min_kept=0) | #115 (min_kept=4) |
|---|---|---|
| judge_pass_rate | 0.556 | **0.596** (+0.040) |
| échecs retrieval_gap | 16 | **12** (−4) |
| échecs incomplete | 18 | 17 |
| hit / recall / gap | 0.747 / 0.598 / 0.253 | **identiques** (déterministe) |

Flips : 8 gagnées (fail→pass), 4 perdues (pass→fail) → net +4 Q.

Par corpus : **manual 0.48→0.57 (+0.09)**, **MATTE 0.58→0.67 (+0.09)**, **Service-Public 0.71→0.57 (−0.14)** ; MSO/synthetic/DGAFP inchangés.

**Lecture** :
1. Le diagnostic est **confirmé** : plus de largeur de contexte réduit les `retrieval_gap` (16→12) et remonte les corpus **sous-servis** (manual, MATTE) — la section-réponse borderline est incluse.
2. Mais **Service-Public régresse (−0.14)** : déjà bien servi (hit=1.0), forcer 4 sections y ajoute du bruit → détails non étayés / mauvaise section. **Réplique la tension du 06/07** (min_kept 4→0 réduit pour ça).
3. Un `min_kept` **uniforme est sous-optimal** → **plancher PAR CORPUS/ministère** (élevé manual/MATTE/ministères, 0 pour SP). Valide le levier « min_kept par ministère » du plan.

**Caveats** : +0.040 modeste (proche variance juge single-shot ±0.02) ; le signal PAR CORPUS (SP −0.14 vs manual/MATTE +0.09) est plus robuste que le global.

**Prochain** : soit min_kept par corpus (capture les gains sans la régression SP), soit le levier reranker (remonter la section-réponse au lieu de forcer la largeur — plus principiel).

---

## Run 116 — `baseline_v1_qwen37max_20260716` (16/07) — bascule de juge Claude → Qwen 3.7 Max + baseline J3 propre

**Contexte** : spot-check de 99 réponses (run #113) re-jugées par 4 modèles OpenRouter. `claude-sonnet-4.5` (juge en place depuis #318) s'est révélé **over-strict** : il recale des réponses correctes en `incomplete`/`retrieval_gap`/`gold_answer_alignment`, parfois **en contredisant sa propre rationale** (#200, #204, #225). `glm-5.2` rend des verdicts **incohérents** (quality_gate_failed à rationale vide) → inutilisable. `muse-spark-1.1` géo-bloqué US (403). **`qwen/qwen3.7-max`** : verdicts cohérents avec la rationale, corrige les faux négatifs de Claude (15 corrections / 1 durcissement), **~71 % moins cher** ($4.42 vs $15 /M out). Adopté comme juge par défaut (PR #324) sous l'hypothèse, invalidée le 21/07 par #329/#331, que `data_collection: deny` garantissait la ZDR.

**Résultats** (baseline_v1, 99 Q, juge Qwen 3.7 Max, `per-question`, `--skip-ragas`) :
| | Run #113 (Claude, biaisé) | **Run #116 (Qwen)** |
|---|---|---|
| judge_pass_rate | 0.556 | **0.670** (+0.114) |
| hit / recall / gap | 0.747 / 0.598 / 0.253 | identiques (déterministe) |

Taxonomie des échecs (32/99 sous Qwen) : **`retrieval_gap` 16** (INCHANGÉ vs Claude), `wrong_law` 7, `incomplete` **6** (vs 18 chez Claude), `quality_gate_failed` 3.

Par corpus (Qwen) : MATTE 0.92, synthetic 0.82, Service-Public 0.64, **manual 0.61** (56 Q, le plus faible), MSO 0.50 (n=4), DGAFP 0.00 (n=2).

**Lecture** :
1. **Claude sous-estimait la qualité de 11 points** (0.556 → 0.670). Les 12 « incomplete » en trop étaient du **bruit de juge** (Claude recalait des réponses correctes) — confirmé par les métriques déterministes identiques.
2. Sous un juge fiable, **le seul bloc d'échec dominant est le `retrieval_gap` (16)** — les deux juges sont d'accord dessus = c'est le VRAI problème. Cela **valide et resserre** le diagnostic J3 (retrieval de granularité : le bon doc trouvé, la section-réponse pas servie).
3. **Nouvelle baseline J3 = 0.670** (juge Qwen). Tous les A/B suivants s'y comparent. L'A/B min_kept=4 (#115, +0.040) avait été mesuré sous Claude → à re-juger sous Qwen (re-jugement des réponses stockées, gratuit).

**Caveat** : Qwen conserve 1 cas trop strict (#19). Grok 4.5 ($6/M) est un backup viable (comportement proche, ZDR). GLM 5.2 rejeté malgré son prix ($2.87) pour incohérence des verdicts.

---

## Run 118 — `rebaseline_v2_goldsetfix_qwen37max_20260717` (17/07) — rebaseline post-curation goldset + découverte du σ single-shot

**Changements vs run 116** (pipeline et config STRICTEMENT identiques — seuls le goldset et la comptabilité changent) — curation en 3 volets, **36 questions** :
1. **5 sources fausses re-résolues** (gold answer non dérivable du doc pointé, vérifié à la main) : q198→CGFP L215-1 (au lieu de R214-1 hygiène/sécurité) ; q210→+fiche SP F537 (durées adoption) ; q216→fiche SP F34670 ; q220/q223→+Décret 84-972 art. 3.
2. **82 refs LEGIARTI de version re-keyées → cids chroniques sur 28 questions** (q1, q2, q173-194, q199, q200, q229, q660) — dette de la migration d'identité #289 ; résolution via `config/legifrance_article_cids.json`, 0 échec.
3. **3 questions d'articles 86-83 ABROGÉS 2025 requalifiées CGFP** (codification — vérif PISTE : 92 VIGUEUR + 37 ABROGE, exclusion par design) : q201→R331-7+R331-6 ; q226→L121-6+L121-7 ; q227→R331-2.

Re-juge offline des 2 items 429 du run 116 : **q228 = PASS** (pur artefact rate-limit), **q660 = FAIL réel** (`incomplete`).

**Résultats** (99 Q, juge Qwen, `per-question`, `--skip-ragas`) :
| | Run 116 | **Run 118** |
|---|---|---|
| judge_pass_rate | 0.670 | **0.646** |
| retrieval_gap_rate | ~0.30 | **0.232** |
| hit SP / MATTE | — | **1.00 / 0.92** |

Flips vs 116 : 8 gagnées (q28, 194, 197, 221, 223, 226, 228, 926), 9 perdues (q3, 4, 18, 20, 33, 199, 211, 215, 676).

**Lecture** :
1. **La curation a marché** : hit=1.0 sur les questions curées (q198/201/210/220/223/226/227/660), +5 conversions attribuables (q194/221/223/226/228). Les curées encore en échec ont basculé d'« ingagnables par construction » à échecs standard de pipeline (cibles des vagues suivantes).
2. **Le 0.646 n'est PAS une régression — c'est le bruit** : les 9 perdues ont hit=1.0 dans les DEUX runs à config identique (même retrieval, même contexte servi) ; seule la génération (gpt-oss non déterministe à temp 0) + le juge single-shot ont flippé. Avec les 3 gagnées par le même hasard : **~12 flips aléatoires = σ ≈ ±0.05-0.06 par run**.
3. **Conséquence méthodologique majeure** : un run unique ne peut PAS mesurer un effet +0.02-0.05. Éclaire rétroactivement la « régression min_kept » du 06/07 et le « SP −0.14 » du run 115 (bruit). **Protocole désormais requis** : référence = verdict majoritaire à 3 runs par question ; A/B en diff apparié par question + re-run des flips ; `--dedupe-scope config-and-git` pour les changements code-only ; goldset gelé pendant tout run.

**Caveats** : curation appliquée en DB staging uniquement (à versionner au repo) ; les backups fichiers de pré-curation ont été perdus avec le scratchpad de session (les anciennes valeurs restent documentées ci-dessus et dans `revue-strategies-qualite-rag.md`).

**Prochain** : 2 runs de stabilisation (référence majoritaire-à-3), puis vague 1 (`v3_rerank_input_k=40` + fix intent gating). Voir la revue stratégique complète : `docs/evals/revue-strategies-qualite-rag.md`.

---

## Runs 123-124 — stabilisation vague 0 : référence majoritaire-à-3 Qwen + σ mesuré (21/07, historique)

**Protocole historique** : 2 runs supplémentaires à config STRICTEMENT identique au run 118 (goldset curé gelé, juge Qwen alors considéré ZDR — hypothèse invalidée le 21/07), lancés sur **GitHub Actions** (le réseau du poste local bloque les ports DB et a tué les runs 119-121 — orphelins `running` à nettoyer). Workflow enrichi (`any_goldset`, `run_label_suffix`, concurrency par suffixe — branche #327). Incident : 32 (run 124) + 22 (run 123) appels juge en erreur `401 Provider returned error` → **re-jugés offline 54/54** depuis la VM pont (verdicts flaggés `rejudged_offline` en base).

**Résultats bruts (3 runs, config identique)** : run 118 = 0.646, run 123 = 0.667, run 124 = 0.697.

**RÉFÉRENCE MAJORITAIRE HISTORIQUE QWEN (verdict 2/3 par question) = 67/99 = 0.677.** Elle est remplacée comme référence officielle par le re-jugement Scaleway maj-3 du 22/07 ci-dessous.

| Mesure | Valeur |
|---|---|
| Questions instables (≥1 flip sur 3 runs) | **18/99 (18 %)** |
| Flips par paire de runs | 11-13 (±0.11-0.13 de churn par question) |
| Par corpus (réf. majoritaire) | manual 0.64, SP 0.71, MATTE 0.75, synthetic 0.82 |
| **Échecs stables historiques sous Qwen (3/3 fail)** | **24** : q3, 11, 16, 17, 23, 30, 181, 183, 191, 192, 198, 201, 205, 210, 212, 213, 216, 217, 220, 227, 229, 676, 4531, 4535 |

**Lecture** :
1. Le churn par question (11-13 flips/paire) est **plus grand encore** que le σ agrégé (±0.05) — les flips se compensent partiellement dans le global. Enseignement durable : aucun A/B ne doit être lu autrement qu'en verdicts appariés contre une référence construite avec le même juge. Les 24 échecs ci-dessus restent la photographie historique Qwen, pas les cibles officielles actuelles.
2. Sous cette référence historique Qwen, les cibles des leviers étaient q17/q192 (rerank_input_k=40), q220/q229/q191 (renvois), q212/q213/q217/q229/q30 (R2), q4535 (intent gating). Le re-jugement officiel Scaleway maj-3 ci-dessous reclasse notamment q220/q229 comme instables.
3. Instables notables : q19/q28/q926 (complétude borderline, déjà repérées), q223/q226 (curées, désormais à cheval), q660 (FFP).

**Prochain au 21/07 (historique)** : vague 1 (P1 `rerank_input_k=40` + P2 intent gating derrière flag, PR #327 à merger d'abord) mesurée en apparié. Le protocole et les cibles ont été remplacés le 22/07 par la référence officielle ci-dessous.

---

## Sélection du juge par la mesure + référence officielle souveraine (21-22/07)

**Contexte** : l'exigence ZDR stricte (revue #329/#331 : `data_collection: deny` ≠ Zero Data Retention chez OpenRouter) a révélé que **qwen3.7-max, juge depuis le 16/07, n'a aucun endpoint ZDR**. Qualification systématique de 5 juges par leur **bruit propre** (les 99 réponses FIGÉES du run 118 re-jugées 2x — tout flip = bruit du juge, le générateur étant hors de cause) :

| Juge | Bruit propre | Accord qwen | Sévérité | Conformité |
|---|---|---|---|---|
| qwen3.7-max (OpenRouter) | 2,0 % | — | 0,65 | ❌ deny-only, pas de ZDR |
| **scaleway qwen3-235b** | **5,1 %** | **86,9 %** | 0,60 | ✅ **souverain EU** |
| grok-4.5 | 6,1 % | 78,8 % | 0,68 | ✅ ZDR xAI |
| gemini-2.5-pro | 7,1 % | 73,7 % | 0,59 | ✅ ZDR |
| gpt-5.2 | 9,1 % | 68,7 % | **0,35 (sur-strict)** | ✅ ZDR |

**Décision (utilisateur, 22/07) — protocole à DEUX étages** :
- **OFFICIEL (gates d'adoption staging/prod uniquement)** : juge souverain **Scaleway qwen3-235b en vote majoritaire à 3 appels** — bruit effectif ~0,8 %, posture DINUM la plus défendable, sortie de la dépendance OpenRouter pour les décisions. Le support d'exécution `--judge-votes 3` est livré par la PR #333 ; les modes `full`/`production` forcent ce protocole et refusent les overrides incompatibles.
- **SCREENING intermédiaire** : grok-4.5 single-shot (coût minimal ; sa référence des 3 runs existe déjà en cache).

**RÉFÉRENCE OFFICIELLE** (runs 118/123/124 re-jugés offline en Scaleway maj-3, 891 votes, verdicts qwen préservés en base ; verdicts par question versionnés dans `docs/evals/verdicts-officiels/official_scw_maj3_{118,123,124}.json`) :

| Mesure | Valeur |
|---|---|
| **Référence majoritaire officielle** | **67/99 = 0,677** (continuité parfaite avec la référence qwen : même chiffre) |
| Par run (maj-3) | 0,616 / 0,646 / 0,667 |
| Votes partagés (bruit juge résiduel) | **10/297 (3,4 %)** — le maj-3 écrase le bruit juge |
| Questions instables inter-runs | 22 (= variance du GÉNÉRATEUR, désormais isolée du bruit juge) |
| **Échecs STABLES = cibles officielles des A/B** | **26** : q3, 11, 16, 17, 23, 30, 174, 181, 183, 191, 192, 198, 203, 205, 210, 211, 213, 215, 216, 217, 221, 222, 223, 676, 4531, 4535 |

**Cibles des leviers validées sous la référence officielle** : P1 `rerank_input_k=40` → **q17, q192** (stables ✓) ; R2 résumés-articles → **q213, q217, q221, q30** stables (+ q212/q229 instables = bonus) ; intent gating → **q4535** ✓ ; renvois → **q191** ✓ (q220/q229 instables).

**Incidents d'infra consignés** (journée du 21-22/07, tous de la famille « réseau silencieux ») : sockets à moitié mortes gelant les workers (fix : timeout HTTP client 45 s obligatoire sur tout script de juge — à porter dans `judge_answer`), pièges pgrep auto-matchants (3 occurrences), venv nu des worktrees. Runs locaux 119-121 = statuts orphelins à nettoyer.

**Prochain au 22/07 avant le run 145 (historique)** : vague 1 — P1 `rerank_input_k=40` (prérequis plomberie de R2 : un article remonté par R2 au rang ~25 doit franchir l'entrée du rerank, coupée à 20), screening grok, puis R2 (#332), puis gate d'adoption Scaleway maj-3 sur le paquet.

---

## Run 145 — `candidate_w1_rerankinput40_20260722` (22/07) — screening vague 1 : P1 `rerank_input_k=40`

**Changements vs baseline** : dev @10ee6e3 (#335 mergée) + `--rerank-input-k 40` (entrée du reranker 20→40, sortie inchangée). Juge : **grok single-shot (étage screening)** — lecture contre la **référence grok** des runs 118/123/124 (0,707 ; 16 échecs stables-grok), jamais contre la référence officielle Scaleway (juges non comparables).

**Résultats** :
| Lecture | Valeur |
|---|---|
| Global (ininterprétable en single-shot, σ-grok 6,1 %) | 0,677 vs réf 0,707 |
| Flips sur questions STABLES-grok | +3 (q175, q223, q657) / −6 (q6, q16, q200, q204, q212, q4534) — **dans la bande de bruit grok (~5 attendus)** |
| **Cibles nommées P1** | **q17 : FAIL→PASS ✓** ; q192 : déjà PASS-stable sous grok (c'est sous le juge officiel qu'elle est une cible) ; q218 : FAIL→PASS observé, mais non attribuable à P1 — le contrefactuel la classe rang 25 après rerank, hors du top-20 servi |

**Lecture** : le mécanisme produit le signal attendu sur q17 : sa section-réponse, auparavant coupée avant le reranker, atteint désormais le top-20 servi et convertit. Le PASS de q218 n'est pas une preuve du mécanisme sans trace montrant que la section-réponse a rejoint le contexte final ; il reste compatible avec le bruit du screening. Le net −3 sur les stables est lui aussi indistinguable du bruit du juge : c'est PRÉCISÉMENT pourquoi l'adoption doit passer par le gate Scaleway maj-3, seul étage capable de trancher.

**Prochain au 23/07** : #332 et #333 sont mergées. Générer, revoir humainement puis appliquer le corpus R2, puis soumettre le paquet P1+R2 à un seul **gate d'adoption Scaleway maj-3** (économie de runs).

---

## Run 156 — `gate_adoption_p1r2_20260723` (23/07) — GATE OFFICIEL du paquet P1+R2 → **ADOPTÉ**

**Changements vs référence (runs 118/123/124)** : dev @f8811de. Paquet complet vague 1 :
- **P1** : `--rerank-input-k 40` (entrée du reranker 20→40, sortie 20 inchangée — #335) ;
- **R2** : 4 203 lignes-résumé en base staging (`index_variant r2_summary/r2s1-openweight-medium-pfc72d953+embed-openweight-embeddings/…`), embedding = résumé métier, `chunk_text` = texte juridique authentique (#332). Vérifs post-apply : 4 203 lignes = 4 203 vecteurs, zéro divergence de texte, zéro orpheline.
- **Juge** : protocole OFFICIEL — Scaleway `qwen3-235b-a22b-instruct-2507`, **vote majoritaire à 3** (#333), lecture appariée contre les verdicts versionnés (`docs/evals/verdicts-officiels/`).

**Incident d'infra (résolu avant le run)** : le premier `--apply` R2 s'est auto-deadlocké — transaction lectrice FOR UPDATE du job bloquant l'`ALTER TABLE ADD COLUMN index_variant` de sa propre connexion sœur, retrieval staging gelé ~40 min derrière l'ACCESS EXCLUSIVE. Kill sans dégâts (0 ligne écrite), fix #343 (DDL avant la transaction apply, contrat « jamais de DDL dans la branche caller-conn »), re-apply propre (`applied=4203`, 1 seul appel LLM — cache).

**Résultats** :

| Mesure | Run 156 | Référence |
|---|---|---|
| judge_pass global | **0,677** (67/99) | 0,677 |
| Conversions (échecs stables) | **8** : q3, q17*, q23, q30*, q198, q215, q217*, q223 (* = cibles nommées) | — |
| Casses (passers stables) | 5 : q2, q20, q194, q202, q4534 | chaque run de réf. : 0,616-0,667 vs majorité |
| **Net stables** | **+3** | — |
| Cibles nommées | 3/6 (q17 P1 ; q30, q217 R2) — q192/q213/q221 restent FAIL, non dégradées | critère #336 : ≥4 |
| wrong_law | 5 | 10 (run 118, juge d'origine — caveat) |
| Latence retrieval p50/p95 | **1,56 s / 2,11 s** | 1,64-3,61 s / 2,57-4,55 s |
| retrieval_gap_rate | 0,263 | 0,232 |

**Analyse des 5 casses — aucune signature P1/R2** : q2/q194/q202 avaient déjà `hit_rate=0` en baseline (le gold n'a jamais été retrouvé ; leurs PASS étaient de la chance de génération) ; q20/q4534 gardent `hit_rate=1` avec des réponses « factuellement correctes » recalées sur un point manquant. C'est la variance générateur/juge, dans la bande des runs de référence eux-mêmes.

**Mécanisme R2 observé** : dès les premiers items, des lignes `_r2s` dans le pool de retrieval de 11/11 questions (ex. q1 : 23 chunks `_r2s` — CGFP, décret 86-83, décret 2022-662). Le pont lexical question-métier → article fonctionne en conditions réelles.

**Décision (utilisateur, 23/07)** : **ADOPTION** malgré le critère cibles à 3/6 — motifs : global = référence sous le juge le plus strict, net stables +3, 5 bonus hors cibles, casses expliquées par la variance, latence améliorée, et les 3 cibles restantes (q192, q213, q221) sont précisément les cibles des leviers suivants (vague 2 #244, renvois). `update_rag_config` staging appliqué le 23/07 à 16:10 (`v3_rerank_input_k=40`, hors fenêtre de run, orphelins #339 vérifiés inactifs). Rollback R2 disponible en 1 DELETE.

**À surveiller post-adoption** : retrieval_gap_rate (+3 questions vs baseline), feedbacks testeurs sur typologie_contrats, et les orphelins `running` (14 en base → #339).

---

## Run 161 — `candidate_input64_20260723` (23/07 soir) — screening `rerank_input_k=64`

**Changements vs run 156** : dev @f8811de inchangé, override CLI `--rerank-input-k 64` (config partagée restée à 40). Juge : **grok single-shot (étage screening)** — lecture appariée contre la référence grok (0,707), jamais contre la référence officielle.

**Résultats** : global **0,717** (+1 pt vs 0,707) ; 4 conversions d'échecs stables-grok (q175, q220, q657, q660), 6 casses (q2, q16*, q200, q204, q214, q4534 — majoritairement les fragiles connues) → net **−2**, dans la bande de bruit. Cibles nommées : q192 **convertie**, q16/q191 toujours FAIL malgré leur gold servi (rangs 15/6) — le selector les jette. Risques surveillés q185/q186 : **tous deux PASS**. Latence retrieval p95 : 1 810 ms (vs 2 105 ms au run 156).

**Lecture** : input64 fait exactement ce que le contrefactuel prédisait au containment, mais les conversions sont plafonnées par le selector (goulot aval mesuré). Décision : input64 **non adopté** — l'élargissement du pool passera par l'architecture 3-pipelines (design cible, cf. `revue-experimentations-sondes-20260723.md`), en paquet avec le selector v2 (#306) + union top-8, un seul screening + gate.

**Post-run** : curation goldset du 24/07 (7 questions re-annotées, backup versionné sur VM) → funnel final des 18 échecs stables réattribué : 4 génération / 4 selector / 4 coupe-candidats / 4 hors-pool / 2 goldset à re-sourcer.

---

## Gate issue #360 — redondance vs complémentarité du sélecteur (17/08, terminé)

**Objet** : vérifier sur le panel long officiel `baseline_v1` que la clarification
« redondant » versus « complémentaire » conserve les apports distincts de
DGAFP, Service-Public et des sources ministérielles sans dégrader les autres
questions. Aucun gate juridique ni changement de retrieval : DGAFP reste dans
le pool partagé permanent.

**Protocole apparié** : 99 questions taguées `baseline_v1`, scope ministériel
`per-question`, config live staging, RAGAS sauté, juge souverain Scaleway
`qwen3-235b-a22b-instruct-2507` en vote majoritaire à 3. Comparaison et gate
directs contre la baseline comparable déjà stockée :
**run #156 `gate_adoption_p1r2_20260723`** (0,677 ; doc recall 0,6345).

- Candidat branche `fix/issue-360-selector-legal-coverage` @ `8891397` :
  **run #180 `issue360_complement_candidate_baseline_v1_20260817`**.
- Changement mesuré : prompt du sélecteur uniquement pour distinguer les
  informations réellement dupliquées des contributions complémentaires ;
  garde-fous générateur contre les procédures locales inférées.

**Résultats du run #180** : gate passé, 99/99 sans erreur.

| Mesure | Run #180 | Baseline #156 | Delta |
|---|---:|---:|---:|
| judge_pass | **0,7374** (73/99) | 0,6768 (67/99) | **+0,0606** |
| doc_recall | **0,6410** | 0,6345 | **+0,0065** |

Lecture appariée : **11 gains / 5 pertes, net +6**. Coût juge : **1,55 €**
(297 appels, couverture complète). Le mécanisme attendu est notamment visible
sur q20 (Service-Public complémentaire de deux articles DGAFP), q213 (deux
dispositions DGAFP complémentaires) et q218 (sections MATTE précises retenues à
la place d'un article juridique lexicalement proche mais hors sujet).

**Rejeu issue #360 avec la config live staging** : succès en lecture seule avec
`SCW_POSTGRES_DSN_STAGING`, sans gate juridique (`needs_legal_search=false`). Le
sélecteur conserve L621-10, L621-11 et la section MATTE « Modalités de prise en
compte de la journée de solidarité » ; la réponse finale utilise les trois
apports complémentaires.

---

## Re-baseline panel curé + providers Scaleway (18/08 — ANNULÉ, malentendu de périmètre)

**Objet** : établir la nouvelle référence après la curation du 18/08 (98
questions, 4 golds réécrits), en testant au passage le service des mêmes
modèles par **Scaleway** au lieu d'Albert : générateur et sélecteur
`gpt-oss-120b` (mêmes poids que `openweight-large`), juge souverain
inchangé. Code : **champion v2** (dev + overrides de provider), PAS la
branche v4 — c'est la baseline du pipeline en production.

**Candidat** : branche `feat/eval-provider-overrides` @ `a84a25f` (dev +
overrides `--selector-provider/--generator-model/--generator-provider` +
double lecture `juge_borderline`).

**Protocole** : 98 questions `baseline_v1` (q202 retirée), scope
`per-question`, RAGAS sauté, juge Scaleway qwen3 maj-3 explicite.
Comparaison **informative** au run #180 (pas de gate : agrégats non
comparables — panel et golds modifiés, provider changé). Deux lectures
attendues : (a) niveau global de la nouvelle baseline ; (b) sur les 92
questions inchangées, flips vs #180 pour isoler l'effet provider du bruit.
Label : `rebaseline_scaleway_curated_20260818`.

**Statut** : consigné avant lancement ; résultats à compléter.

---

## Tournoi de modèles générateur+sélecteur (18/08 — ANNULÉ avant lancement)

**Objet** : mesurer des remplaçants de `gpt-oss-120b` sur le couple
générateur+sélecteur (config champion v2, panel curé 98 Q), contre la
re-baseline #193 (`rebaseline_scaleway_curated_20260818`), à juge constant
(scaleway qwen3 maj-3) et retrieval constant.

**Candidats** (catalogue Scaleway, un run chacun, séquentiel) :

1. `deepseek-v4-flash-0731` — tier rapide/économique, candidat latence ;
2. `qwen3.5-397b-a17b` — plus grand modèle du catalogue ; ⚠ même famille que
   le juge (biais de famille possible, à lire avec la double lecture
   borderline et l'audit de flips) ;
3. `mistral-medium-3.5-128b` — spécialiste français, successeur du
   mistral-medium testé au run 59.

Labels : `ab_gen_<modele>_curated_20260818`. Comparaison informative
`--baseline-run-id 193`, pas de gate mécanique. Coûts juge ~1,6 €/run ;
tarifs candidats absents de la table de prix (champs coût à null — à
compléter). Lecture attendue : pass global, flips par corpus vs #193,
latences sélecteur/générateur.

**Statut** : consigné avant lancement ; résultats à compléter.


> **Note d'annulation (18/08)** : les deux protocoles ci-dessus changeaient les
> modèles du pipeline RAG (générateur/sélecteur), alors que la demande portait
> sur le **juge de l'eval** (défaut openrouter/grok → scaleway). Le run #193 a
> été arrêté après ~2 items (statut `cancelled` en base). Les modèles du RAG
> restent ceux d'Albert. Correctif appliqué : `DEFAULT_JUDGE_PROVIDER =
> "scaleway"` dans `eval.py` — un launcher sans flags juge reste désormais
> dans le protocole souverain (les overrides `--judge-provider` subsistent).

---

## Re-baseline panel curé, config live (18/08, lancement)

**Objet** : nouvelle référence après la curation du 18/08 (98 questions, 4
golds réécrits), **config live inchangée** (générateur/sélecteur Albert
`openweight-large`, selector v2 champion). Juge scaleway qwen3 maj-3
(désormais le défaut du code). Comparaison informative au run #180 (agrégats
non comparables — panel/golds modifiés) ; lecture des flips sur les 92
questions inchangées. Label : `rebaseline_curated_20260818`.

**Statut** : consigné avant lancement ; résultats à compléter.

---

## A/B modèles Albert (18/08 — ANNULÉ avant lancement, 2e malentendu de périmètre)

**Objet** : tester des remplaçants de `openweight-large` (gpt-oss-120b) sur le
couple générateur+sélecteur en restant sur **Albert** (souverain,
prod-compatible), contre la re-baseline `rebaseline_curated_20260818`, juge
scaleway qwen3 maj-3 constant, retrieval constant, panel curé 98 Q.

Candidats (catalogue Albert vérifié le 18/08) :

1. `deepseek-v4-flash` — tier rapide/économique, candidat latence selector ;
2. `mistral-medium-3-5-128b` — successeur du mistral-medium-2508 (testé run
   59), spécialiste français.

Labels : `ab_albert_<modele>_curated_20260818`. Comparaison informative à la
re-baseline (id résolu au lancement), pas de gate mécanique. Lecture : pass
global + par corpus, flips, latences sélecteur/générateur, double lecture
borderline.

**Statut** : consigné avant lancement ; résultats à compléter.


> **Note (18/08)** : second recadrage — l'objet du test est le **juge de
> l'eval** (le harnais), pas les modèles du pipeline. Chaîne A/B modèles tuée
> avant tout lancement ; le run #195 (re-baseline config live) est préservé et
> sert de substrat au banc d'essai des juges.

---

## Banc d'essai des juges (18/08, lancé à la fin du run #195)

**Objet** : choisir le nouveau harnais d'eval. Pipeline intouché (config live
Albert). Les 98 réponses du run #195 sont rejugées par chaque candidat en
vote majoritaire à 3, et comparées au verdict souverain actuel (scaleway
qwen3-235b maj-3, verdicts du run #195 lui-même).

**Candidats** (Scaleway) : `deepseek-v4-flash-0731` · `glm-5.2` ·
`qwen3.5-397b-a17b` · `mistral-medium-3.5-128b`.

**Métriques par candidat** : taux d'accord avec le juge actuel (+ kappa) ;
auto-consistance (part de votes partagés 2-1) ; comportement sur les 8
questions `juge_borderline` (vérité de facto des audits : verdicts stables
attendus) ; latence moyenne par verdict ; tokens/coût. Résultats stockés en
JSON (scratchpad VM) + synthèse ici — PAS dans `rag_quality_eval_runs`
(expériences de juge, pas runs d'eval).

**Lacune notée** : `calibrate_judge.py` attend des labels humains
(`data/eval/judge_calibration/labels.csv`) jamais constitués — l'axe « accord
humain » manque au banc ; à combler pour le choix final si deux candidats
sont proches.

**Statut** : consigné avant lancement ; résultats à compléter.

**Résultats du banc (18/08, substrat = 98 réponses du run #195, maj-3 partout)** :

| Juge (Scaleway) | Accord vs réf | Taux de pass | Splits 2-1 | Splits borderline | s/verdict | €/panel | Échecs |
|---|---:|---:|---:|---:|---:|---:|---:|
| **mistral-medium-3.5-128b** | **86,7 %** | 68,4 % | 1,0 % | 0 % | 20,7 | 2,90 | 0 |
| **mistral-small-3.2-24b** | 83,7 % | 77,6 % | 1,0 % | 0 % | **14,7** | **0,24** | 0 |
| qwen3.5-397b-a17b | 82,7 % | 76,5 % | 5,1 % | 25 % | 240 | 5,30 | 0 |
| qwen3.6-35b-a3b | 78,6 % | 86,7 % | 7,1 % | 0 % | 53 | 1,32 | 0 |
| gemma-4-26b | 76,5 % | 82,7 % | 16,3 % | 12,5 % | 70 | 0,71 | 0 |
| deepseek-v4-flash-0731 | 73,1 % | 80,6 % | 7,5 % | 12,5 % | 333 | 1,90 | 5 |
| glm-5.2 | 71,0 % | 59,1 % | 9,7 % | 14,3 % | 255 | 7,48 | 5 |
| *qwen3-235b (réf. actuelle)* | — | 67,3 % | 1,0 % | — | lent (endpoint chargé) | 1,53 | 0 |

Deux passes invalidées puis corrigées au passage (dimensions à plat `2a2072b`,
verdict minimal sous response_format `d370781`) — le harnais est désormais
robuste aux modèles non conformes.

**Lecture** : les deux Mistral dominent sans ambiguïté — consistance parfaite
(1 % de splits, 0 sur borderline), latence 10-20× meilleure que la référence.
`mistral-medium-3.5` a le meilleur accord ET un calibrage de sévérité
quasi identique à la référence (68,4 % vs 67,3 % de pass) ; `mistral-small`
est 12× moins cher pour 3 pts d'accord de moins et un léger laxisme (+10).
Les modèles à long raisonnement (deepseek, glm, qwen3.5) sont pénalisés sur
les trois axes à la fois. deepseek-v4-flash, candidat initial, est écarté
(accord 73 %, 333 s/verdict, 5 échecs).

**Proposition de nouveau harnais** (à valider par arbitrage humain) :
- juge souverain des gates : **mistral-medium-3.5 maj-3** (2,90 €/run,
  runs d'eval ~2 h → ~40 min) ;
- screening intermédiaire : **mistral-small single-shot** (~0,08 €/panel) ;
- étape de validation AVANT bascule : audit humain des ~13 désaccords
  mistral-medium ↔ qwen (l'accord n'est pas une vérité terrain — les
  désaccords disent qui, du candidat ou du sortant, juge le mieux) ;
  CSV d'arbitrage à générer.

**Test rubrique amendée (19/08, mistral-medium-3.5, mêmes 98 réponses)** —
deux règles ajoutées (abstention = échec quand le gold attend une réponse ;
normalisation des unités avant toute contradiction), via
`JUDGE_RUBRIC_ADDENDUM` (env-gated, protocole officiel intouché) :

- accord : 86,7 % → **88,8 %** ; calage de sévérité conservé (pass 64,3 %
  vs réf 67,3 %) ;
- **les deux faux pass d'abstention (q2, q223) sont corrigés**, q221 résolue
  en bonus ; q218 (« 25 jours ouvrés » ≡ « 5 semaines ») reste faux malgré la
  règle — seule erreur franche récalcitrante ;
- « nouvelle » divergence q30 : mistral-v2 refuse une abstention que la
  référence qwen avait passée — c'est qwen qui contredit ici notre doctrine
  gold-explicite ; divergence à mettre AU CRÉDIT du candidat ;
- arbitrage humain-suppléant (Claude) des 11 divergences restantes :
  ~6 pour mistral (q30, q177, q200, q203, q208, q224 — pédanterie
  d'incomplétude de qwen), ~4 pour qwen (q17, q18, q19, q218 — sévérité de
  mistral sur des réponses correctes), 1 ambiguë (q220).

**Lecture** : à rubrique amendée, mistral-medium-3.5 est au moins aussi juste
que la référence, 10× plus rapide, parfaitement consistant. La bascule du
juge souverain est fondée, sous réserve de l'arbitrage humain final sur les
divergences (CSV disponible) et d'un re-jugement de référence du run #195
pour re-seuiller la baseline dans le nouveau harnais.

---

## Re-référencement sous le nouveau harnais (19/08, chaîné)

Suite à la bascule du juge (`2f13872`), deux runs de référence :

1. **Re-jugement officiel du run #195** par mistral-medium-3.5 rubrique v2
   (`rejudge_of_run_id=195`, maj-3, parallèle) — donne le facteur de
   conversion ancien↔nouveau juge sur réponses identiques. Label :
   `rebaseline_curated_rejudge_mistral_20260819`.
2. **Run frais basé dev** (pipeline champion v2, config live Albert, panel
   curé 98 Q), jugé nativement par le nouveau juge — c'est l'équivalent du
   run #180 dans le nouveau harnais et la **baseline vivante** des prochains
   gates. Label : `baseline_dev_mistral_judge_20260819`.

**Statut** : consigné avant lancement ; résultats à compléter.

**Résultats du re-référencement (19/08)** :

| run | contenu | pass | hors borderline |
|---|---|---|---|
| #195 | réponses du 18/08, juge qwen (ancien harnais) | 67,3 % | — |
| **#204** | mêmes réponses, rejugées mistral-medium v2 | **65,3 %** | 67,8 % |
| **#206** | run frais basé dev, juge mistral-medium v2 | **60,2 %** | 62,2 % |

- **Facteur de conversion juge** (mêmes réponses) : **−2 pts** — cohérent avec
  le banc (effet de la règle abstention-échec, légère sévérité en plus).
- **Écart #204→#206 (−5 pts, 7 baisses / 2 hausses sur 9 flips)** : variance de
  génération pure — 0 erreur technique, flips motivés sur le fond (couverture
  incomplète, cadrage légal différent d'un tirage à l'autre). Le pipeline
  génère avec ~±5 pts de bruit run-à-run sur ce panel : les réponses du 18/08
  étaient un tirage favorable.
- **Baseline officielle du nouveau harnais : run #206 — 60,2 % (62,2 % hors
  borderline)**, `baseline_dev_mistral_judge_20260819`.

**Doctrine de comparaison pour les prochains gates** : un changement de
pipeline se mesure par paire de runs frais sous le même juge ; un changement
de juge/rubrique par rejudge des mêmes réponses. Ne jamais comparer un chiffre
qwen à un chiffre mistral sans appliquer le facteur de conversion (−2 pts).
Compte tenu du bruit de génération (±5 pts), tout gate sérieux devrait
s'appuyer sur 2 runs frais ou sur un delta > au bruit.

---

## Run — `candidate_generator_dsv4flash_20260820` (20/08, en cours) — candidat générateur deepseek-v4-flash

**Objet** : premier A/B générateur via le nouveau flag `--generator-model`
(ajouté à `src/goldset/eval.py` ce jour, même mécanique d'override que
`--selector-model` : surcharge locale au run, config partagée intacte).
Candidat : `deepseek-v4-flash` (API Albert) à la place d'`openweight-large`.

**Amorce** : screening local du jour (base locale seedée de staging, juge
mistral single-shot) — run local 217 : judge_pass 0,663 vs 0,602 pour le run
staging 206 apparié, 17 gains / 11 pertes / 22 double-échecs. Encourageant mais
single-shot et corpus SP ré-embeddé entre les deux runs → validation staging.

**Protocole** : panel `baseline_v1` (98 q), scope `per-question`, config live
staging (seule surcharge : `generator_model=deepseek-v4-flash`), RAGAS sauté,
juge souverain Scaleway `mistral-medium-3.5-128b` en vote majoritaire à 3.
Baseline appariée : **run #206 `baseline_dev_mistral_judge_20260819`**
(0,602 ; même juge, mêmes votes, même panel). Code : dev @600c8f5 + flag.

**Résultats du run #215** : 98/98 sans erreur, coût juge 3,22 € (couverture complète).

| Mesure | Run #215 (deepseek) | Baseline #206 (openweight) | Delta |
|---|---:|---:|---:|
| judge_pass (maj-3) | **0,6531** (64/98) | 0,6020 (59/98) | **+0,0511** |
| doc_recall | 0,6996 | 0,7039 | −0,0043 |
| retrieval_gap_rate | 0,235 | 0,224 | +0,011 |

Lecture appariée : **17 gains / 12 pertes, net +5** (47 double-pass, 22
double-échec). Le retrieval est identique par construction (doc_recall et gap
plats) — le delta est bien porté par la génération. Parmi les gains : **q192,
q213, q221**, c'est-à-dire les 3 cibles nommées restantes de l'adoption P1R2
(run 156), plus q20/q218 (les questions « mécanisme » du gate #360). Pertes
notables : q13 (rupture conventionnelle — deepseek y hallucine des barèmes,
échec déjà vu au screening local : faiblesse reproductible du candidat), q3,
q4. Familles d'échec : 16 retrieval_gap / 10 incomplete / 7
material_contradiction / 1 wrong_law — même structure que la baseline (le
modèle ne déplace pas la typologie d'échecs).

**Lecture** : +5,1 pts sous le juge souverain maj-3 à périmètre constant, net
+5 sur 29 flips — au-dessus de la baseline mais un 17/12 n'est pas significatif
seul (test des signes p≈0,46) ; c'est la **convergence des deux étages**
(screening local 0,663 single-shot, staging 0,653 maj-3, gains recoupés dont
les cibles historiques) qui rend le signal crédible. deepseek-v4-flash est en
outre nettement plus rapide (~19 s/question en génération locale vs
openweight-large) et gratuit côté Albert. Vigilance : les hallucinations de
barèmes chiffrés (q13) — à traiter par prompt ou garde-fou avant toute bascule
prod. Décision d'adoption : à l'appréciation de l'équipe ; le cas échéant,
`update_rag_config` staging `v3_generator_model=deepseek-v4-flash` hors fenêtre
de run, rollback en 1 UPDATE.

**Infra** : premier run du banc local (docker pgvector seedé de staging,
`docs/LOCAL_DEV.md`) + nouveau flag `--generator-model` dans `eval.py`
(override au run, config partagée intacte, tracé dans `config_adjustments`).

---

## Run — `candidate_gen_sel_dsv4flash_20260820` (20/08 soir, en cours) — paquet générateur + sélecteur deepseek

**Changements vs run #215** : une seule variable — `--selector-model
deepseek-v4-flash` s'ajoute au générateur deepseek (les deux via overrides
CLI, config partagée intacte). Amorce : run local 218 (0,6735 vs 0,6633 ;
golds jetés par le sélecteur 6→3, sélection 3,6 vs 2,1 docs, 5 flips
seulement). Cf. `revue-deepseek-v4-flash-20260820.md`.

**Protocole** : identique au #215 — panel `baseline_v1` 98 q, scope
`per-question`, juge souverain Scaleway `mistral-medium-3.5-128b` maj-3,
RAGAS sauté. Baseline appariée : **run #215** (0,6531). Lecture attendue :
contribution du sélecteur sous juge souverain, funnel `selector_jette`.

**Résultats du run #216** : 98/98, coût juge 4,49 €.

| Mesure | #216 (paquet) | #215 (gen seul) | #206 (openweight) |
|---|---:|---:|---:|
| judge_pass (maj-3) | 0,6429 | **0,6531** | 0,6020 |
| golds jetés par le sélecteur (échecs) | **3** | 6 | 7 |
| docs gardés par le sélecteur (moy.) | 3,9 | 2,2 | — |
| échecs « génération, gold servi » | 19 | 16 | 15 |

Apparié #216 vs #215 : 9 gains / 10 pertes (net −1), 25 double-échecs.
Gains : les cibles sélecteur convergent (q186, q4528, q4530 — mêmes
conversions qu'en local) + q29, q187, q190, q200, q222, q926. Pertes :
plusieurs gains historiques du générateur re-basculent (q20, q33, q218,
q221, q660…) — les contextes changent, la variance de génération se
redistribue.

**Lecture** : le mécanisme se **réplique** sous juge souverain (golds jetés
divisés par 2, sélection plus riche 3,9 vs 2,2 docs, kept_hit 0,60 vs 0,55)
mais **ne convertit pas** : les golds sauvés sont mangés par l'étage
génération (16→19), vraisemblablement dilution du contexte élargi + variance.
Local (+1) et staging (−1) concordent : **swap sélecteur neutre au score**.
**Décision proposée** : adopter le générateur seul (config #215) ; garder le
sélecteur openweight ; re-tester le sélecteur deepseek APRÈS les correctifs
de prompt générateur (a contrario + interdiction de chiffres hors verbatim),
car l'étage génération est redevenu le plafond visible.

---

## Run — `candidate_dsv4flash_promptV7_20260821` (21/08, en cours) — reconfirmation #215 + correctifs de prompt

**Objet** : reconfirmer la config candidate (générateur deepseek, sélecteur
openweight) en y ajoutant la seule variable prompt : nouveau
`system_prompt_V7_ancrage.md` (ligne ADDITIVE dans system_prompts, la config
runtime reste sur V6 ; branché au run via le nouveau flag
`--system-prompt-name`). V7 = V6 + deux correctifs ciblés sur les modes
d'échec de la revue du 20/08 :
1. **Lecture a contrario** : sujet couvert par les sources mais disposition
   demandée absente → conclure (« les textes ne prévoient pas... ») au lieu
   de s'abstenir (cible : q3, q4, q227).
2. **Chiffres verbatim uniquement** : aucun taux/barème/montant/durée qui ne
   figure pas mot pour mot dans les sources (cible : q13 barèmes hallucinés).

**Protocole** : identique au #215 (98 q, per-question, juge souverain mistral
maj-3, sans RAGAS). Baseline appariée : **#215** (0,6531). Si ≥ #215 : le
niveau deepseek est reconfirmé ET les correctifs sont validés ; regarder
spécifiquement q3/q4/q227/q13 et le taux d'abstentions.

**Résultats du run #217** : 98/98, coût juge 3,26 €.

- judge_pass **0,6327** vs 0,6531 (#215) — net **−2** (5 gains / 7 pertes,
  29 double-échecs). Les pertes sont majoritairement les flip-floppers connus
  (q20, q213, q218, q660… basculent d'un run à l'autre à config quasi
  constante) : pas de régression attribuable au prompt, mais **aucun gain**.
- Cibles du correctif a contrario : **q4 convertie**, q3 et q227 s'abstiennent
  encore — 1/3, et le nombre total d'abstentions est inchangé (4 vs 4).
  Le paragraphe de prompt ne suffit pas contre ce réflexe.
- **q13 requalifiée — découverte majeure du run** : le barème « halluciné »
  (1/6e, 1/5e, 1/4, 1/3, plafond 1/24) est **verbatim dans le corpus**, et la
  fiche service-public.fr F31094 en ligne (« Vérifié le 08/08/2026 ») porte
  les mêmes valeurs : **le barème de la rupture conventionnelle a été réformé
  en 2026 et c'est la GOLD ANSWER qui est périmée** (1/4, 2/5, 1/2, 3/5 =
  ancien barème). Le PASS d'openweight au #206 était un faux positif (run du
  19/08, la veille de la ré-ingestion SP : son contexte portait encore
  l'ancienne fiche). deepseek n'a jamais halluciné sur q13 — il était fidèle
  au corpus à jour. → **q13 en curation goldset**, et audit à prévoir des
  golds chiffrées vs le corpus SP ré-ingéré le 20/08 (classe de dérive
  goldset-vs-corpus créée par la ré-ingestion en cours de campagne).

**Lecture** : (1) le niveau deepseek est **reconfirmé** — 3 runs souverains
(0,6531 / 0,6429 / 0,6327) tous nettement au-dessus d'openweight (0,6020) ;
la bande ±2 questions entre runs donne la variance maj-3 à config quasi
constante. (2) **V7 non adopté** en l'état : pas de gain net, a contrario ne
convertit qu'1 cible sur 3, et le vrai fix de q13 est goldset, pas prompt.
Le garde-fou « chiffres verbatim » reste défendable sur le principe mais n'a
rien démontré ici. (3) Prochain levier réel : curation goldset post
ré-ingestion, avant tout nouveau tuning de prompt.

---

## Run 222 — `baseline_openweight_promoted_20260824` (24/08, terminé, diagnostic uniquement) — contrôle Qwen post-promotion

**Objet** : établir le contrôle apparié avant la bascule staging du générateur
vers `deepseek-v4-flash`. Le code de #417, #419 et #372 est promu sur staging
par le merge commit `b3603048`; les workflows de promotion doivent être verts
avant le lancement. Le smoke automatique #221 (5 questions) ne constitue pas
une baseline d'adoption.

**Protocole exécuté** : panel `baseline_v1` (98 questions attendues), scope
`per-question`, config live staging, prompt
`system_prompt_V6_optimized_v2026-08-20.md`, sélecteur `openweight-large` et
générateur explicitement fixé à `openweight-large`. Le launcher a fixé par
erreur l'ancien juge Scaleway `qwen3-235b-a22b-instruct-2507`, vote majoritaire
à 3, au lieu du souverain courant `mistral-medium-3.5-128b` adopté par #385 ;
RAGAS sauté. L'override
générateur identique à la config active les nouvelles gardes de #419 : tout
fallback invalide le run au lieu d'être crédité au candidat.

**Comparabilité** : #206 utilise le bon juge Mistral maj-3 mais un corpus
antérieur à la ré-ingestion Service-Public ; #112 utilise Qwen sur 99 questions
et l'ancien protocole single-shot. Le #222 décrit utilement le pipeline et le
funnel post-promotion, mais **ne peut pas servir de baseline d'adoption** : le
contrôle doit être rejoué sous Mistral maj-3.

**Résultats** : 98/98 sans erreur technique, sans fallback générateur et sans
échec juge ; coût juge 1,7353 € (294 appels Qwen, couverture complète).

| Mesure | Run #222 |
|---|---:|
| judge_pass (maj-3) | **0,6327** (62/98) |
| judge_score moyen | 0,6551 |
| doc_recall | 0,7024 |
| hit_rate | 0,7755 |
| retrieval_gap_rate | 0,2245 |

Le profil temporel n'est pas une panne : les 40 premières questions font
26/40, contre 25/40, 26/40 et 25/40 aux runs récents #206/#215/#217 sur le
même ordre. Le creux 61–70 fait 2/10, dans la plage historique 2–6/10 : le
panel non mélangé regroupe des questions difficiles au milieu du run.

Diagnostic du funnel sur les échecs observés en cours de run : les pertes se
répartissent entre documents absents du pool initial, documents perdus au
reranking de sections, golds explicitement retirés par le sélecteur, et
réponses incomplètes malgré un gold présent dans le contexte final. Deux
causes concrètes ont été reproduites : (1) q29 MSO est un near-miss ANN à la
config courante ; un replay isolé le retrouve avec davantage de probes, mais
**ce n'est pas un levier à rouvrir** : l'ablation consolidée a déjà rejeté
`ivfflat_probes` 5→15/20 (sur-bruit global pour un gain isolé) ; (2) q181 est
classée à tort `document_request`, ce qui court-circuite le RAG. À traiter
séparément de l'A/B générateur afin de ne pas confondre les variables. La q177
est un faux négatif gold/juge : la réponse candidate restitue correctement
l'exception sourcée des naissances multiples, absente de la gold.

**Lecture corrigée** : exécution techniquement valide, mais protocole juge
obsolète. Le score Qwen ne doit pas piloter la décision DeepSeek. Conserver le
run comme diagnostic de funnel et rejouer le couple contrôle/candidat avec le
juge souverain Mistral maj-3.

---

## Run 224 — `candidate_dsv4flash_promoted_20260824` (24/08, annulé à 47/98) — candidat Qwen invalide

**Objet** : après réussite du contrôle #222, basculer uniquement
`rag_config.v3_generator_model` de `openweight-large` vers
`deepseek-v4-flash`, puis mesurer le générateur adopté sur le même état staging.
Le sélecteur et le prompt restent respectivement `openweight-large` et
`system_prompt_V6_optimized_v2026-08-20.md`.

**Protocole exécuté** : strictement identique au contrôle #222, donc avec le
même override Qwen obsolète, et pour seule variable le générateur
`deepseek-v4-flash`.

**Résultats** : arrêté à 47/98 dès identification de l'erreur de protocole et
marqué `cancelled` en base ; 31 PASS / 16 FAIL partiels, zéro fallback
générateur. Ces verdicts partiels ne participent à aucune décision ni gate.

---

## Run 225 — `baseline_openweight_promoted_mistral_20260824` (24/08, terminé) — contrôle officiel post-promotion

**Protocole figé** : panel `baseline_v1` 98 questions, scope `per-question`,
config live staging, générateur `openweight-large`, sélecteur
`openweight-large`, prompt `system_prompt_V6_optimized_v2026-08-20.md`, juge
souverain Scaleway `mistral-medium-3.5-128b` maj-3 avec rubrique v2, RAGAS
sauté. Il devient la baseline appariée du candidat DeepSeek rejoué ensuite.

**Résultats** : 98/98 sans erreur technique, sans fallback générateur et sans
échec juge ; coût juge 3,2891 € (294 appels Mistral, couverture complète).

| Mesure | Run #225 |
|---|---:|
| judge_pass (maj-3) | **0,6837** (67/98) |
| judge_score moyen | 0,6854 |
| doc_recall | 0,7024 |
| hit_rate | 0,7755 |
| retrieval_gap_rate | 0,2245 |
| judge_pass hors borderline | 0,7000 |

Les agrégats retrieval sont identiques au diagnostic Qwen #222
(`doc_recall=0,7024`, `hit_rate=0,7755`), mais les sorties ne sont pas figées :
les 19 flips de verdict portent tous une réponse différente et 9 ont aussi des
contextes/sources différents. Le +5 PASS ne mesure donc pas isolément le
changement de juge ; il confirme seulement que #222 ne peut piloter l'adoption.
L'audit des 7 pertes Mistral trouve 1 échec net justifié (q20), 5 faux négatifs
probables par exigence de complétude excessive (q1/q176/q186/q660/q926), et un
cas mixte avec raisonnement de contradiction défectueux (q206). Quatre réponses
non conformes du sélecteur ont déclenché le fallback sûr top-5 ; aucun item n'a
échoué techniquement.

**Lecture** : baseline officielle valide pour l'A/B apparié. Le candidat doit
conserver exactement ce juge Mistral maj-3, le même panel et le même funnel ;
seul `v3_generator_model` passe à `deepseek-v4-flash`.

---

## Run 226 — `candidate_dsv4flash_promoted_mistral_20260824` (24/08, terminé) — candidat officiel DeepSeek

**Protocole figé** : strictement identique au contrôle #225 — panel
`baseline_v1` 98 questions, scope `per-question`, sélecteur
`openweight-large`, prompt V6, juge Scaleway
`mistral-medium-3.5-128b` maj-3 avec rubrique v2, RAGAS sauté — avec pour
seule variable le générateur `deepseek-v4-flash`. Baseline appariée : **#225** ;
gates intégrés sur `judge_pass_rate` et `doc_recall_avg`, et invalidation au
moindre fallback générateur.

**Lancement** : démarré à 11:44 UTC depuis le commit `530dd68` (même code
évalué que #225). Le préflight config en base confirme que le diff complet
contre #225 se limite à `generation.model` : `openweight-large` →
`deepseek-v4-flash`. Le run enregistré porte bien `judge_provider=scaleway`,
`judge_model=mistral-medium-3.5-128b`, `judge_votes=3`, sélecteur
`openweight-large` et l'ajustement explicite
`generator_model=deepseek-v4-flash`.

**Résultats** : 98/98 sans erreur technique, sans fallback générateur et sans
échec juge ; coût juge 3,4451 € (294 appels Mistral, couverture complète). Trois
réponses non conformes du sélecteur ont utilisé le fallback sûr top-5.

| Mesure | #226 DeepSeek | #225 Openweight | Delta |
|---|---:|---:|---:|
| judge_pass (maj-3) | **0,6633** (65/98) | 0,6837 (67/98) | **−0,0204** |
| judge_pass hors borderline | 0,6778 | 0,7000 | −0,0222 |
| judge_score moyen | 0,6604 | 0,6854 | −0,0250 |
| doc_recall | 0,7024 | 0,7024 | 0 |
| hit_rate | 0,7755 | 0,7755 | 0 |
| retrieval_gap_rate | 0,2245 | 0,2245 | 0 |

Le gate de non-régression passe (`judge_pass` au-dessus de la tolérance −5 pts,
retrieval strictement plat). Lecture appariée : **8 gains / 10 pertes**, 57
double-pass et 23 double-échecs. Les réponses diffèrent sur 96/98 questions ;
les contextes sur 23/98. Parmi les 18 flips, 5 ont un contexte différent
(q1/q3/q20/q175/q926) et 13 gardent le même contexte. Par corpus, seul le lot
`manual` porte le delta (35/55 vs 37/55) ; Service-Public, MATTE, synthetic,
MSO et DGAFP sont tous à égalité en nombre de PASS.

**Audit humain des 18 flips** : le décompte brut 8 gains / 10 pertes surestime
la différence entre modèles. Cinq flips sont des artefacts du juge ou du gold,
et trois autres ne représentent qu'un écart mineur ou ambigu.

| Question | Flip brut | Contexte | Audit | Motif principal |
|---|---|---|---|---|
| q1 | gain DeepSeek | différent | avantage DeepSeek mineur | DeepSeek explicite mieux l'automaticité du CDI et l'avenant ; la réponse Openweight restait substantiellement acceptable. |
| q20 | gain DeepSeek | différent | **gain DeepSeek net** | Openweight omet les cas de temps partiel de droit et leurs quotités ; DeepSeek les couvre. |
| q33 | gain DeepSeek | identique | **gain DeepSeek net** | Réponse plus complète sur la procédure de licenciement pour insuffisance professionnelle. |
| q176 | gain DeepSeek | identique | artefact juge/gold | Le FAIL Openweight impose à tort aux fonctionnaires la condition d'ancienneté applicable aux contractuels ; les deux réponses sont adéquates dans le scope. |
| q183 | gain DeepSeek | identique | **gain DeepSeek net** | DeepSeek distingue correctement besoin temporaire (12/18 mois) et saisonnier (6/12 mois). |
| q186 | gain DeepSeek | identique | artefact juge | Les deux réponses donnent la même conclusion ; Mistral reproche seulement à Openweight une réserve sur les motifs illégaux, également absente chez DeepSeek. |
| q206 | gain DeepSeek | identique | **gain DeepSeek net** | DeepSeek sépare correctement le délai général du régime des contrats de projet ; la justification du FAIL Openweight contient en plus des contradictions factuelles. |
| q926 | gain DeepSeek | différent | **gain DeepSeek net** | Réponse TPT plus complète et cohérente ; Openweight mélange des règles du temps partiel ordinaire. |
| q3 | perte DeepSeek | différent | **perte DeepSeek nette** | DeepSeek refuse de conclure alors que les sources permettent de répondre sur l'indemnité de fin de contrat. |
| q4 | perte DeepSeek | identique | **perte DeepSeek nette** | DeepSeek expose les deux régimes mais refuse la conclusion attendue sur l'absence de droit à l'égalité de rémunération. |
| q18 | perte DeepSeek | identique | avantage Openweight mineur | DeepSeek couvre le fond mais n'explicite pas aussi nettement le caractère « de droit » et l'assimilation à du travail effectif. |
| q19 | perte DeepSeek | identique | avantage Openweight mineur | DeepSeek décrit surtout les modalités et omet l'objectif central de la formation statutaire ; le seuil de complétude reste appliqué de façon inégale. |
| q175 | perte DeepSeek | différent | **perte DeepSeek nette** | DeepSeek omet les exceptions essentielles à la protection contre le licenciement pendant la maternité. |
| q188 | perte DeepSeek | identique | artefact juge/gold | La question demande uniquement la durée minimale et maximale, correctement donnée par DeepSeek ; le FAIL sanctionne l'absence d'une précision hors question sur le CDI. |
| q189 | perte DeepSeek | identique | **perte DeepSeek nette** | DeepSeek répond sur le CDI mais refuse de conclure sur la titularisation. |
| q205 | perte DeepSeek | identique | artefact juge | Les deux réponses contiennent textuellement les quatre délais du gold ; Openweight passe et DeepSeek reçoit pourtant un score nul. |
| q213 | perte DeepSeek | identique | artefact gold/juge | Le gold affirme un plein traitement pendant toute l'absence, alors que l'article 14 du décret 86-83 le borne à 1, 2 ou 3 mois selon l'ancienneté ; les deux modèles donnent cette règle. |
| q227 | perte DeepSeek | identique | **perte DeepSeek nette** | DeepSeek refuse l'inférence opérationnelle sur l'absence de preuve d'aptitude malgré le caractère obligatoire du contrôle. |

Bilan audité : **5 gains nets DeepSeek / 5 pertes nettes**, 1 avantage mineur
DeepSeek / 2 avantages mineurs Openweight et **5 artefacts juge/gold**. Les
contextes différents sont équilibrés entre les deux sens (q1/q20/q926 en faveur
de DeepSeek, q3/q175 en faveur d'Openweight) et n'expliquent donc pas le delta.

Le signal qualitatif important est reproductible par rapport à #215 : DeepSeek
gagne encore sur la complétude (q20/q33/q206), mais reproduit les refus de
conclure déjà observés sur q3/q4/q227 ; q189 relève du même mécanisme. q19 reste
également une faiblesse récurrente. Cette stabilité invalide l'hypothèse d'une
simple variance de run : les deux modèles sont globalement à parité, avec un
léger avantage Openweight sur les cas exigeant une inférence juridique prudente
mais nécessaire.

**Décision corrigée après audit** : le gate automatique de non-régression passe,
mais #226 ne justifie pas une promotion production de DeepSeek. Le conserver en
staging reste possible pour observation. Un second run strictement inchangé
aurait peu de valeur avant de corriger le comportement d'abstention ou de
recalibrer le gold/juge sur q176/q186/q188/q205/q213 ; il faut ensuite rejuger
les réponses figées ou relancer l'A/B. Références juridiques contrôlées pendant
l'audit : [article 14 du décret 86-83](https://www.legifrance.gouv.fr/loda/id/JORFTEXT000000699956/2026-06-05),
[article 49](https://www.legifrance.gouv.fr/loda/article_lc/LEGIARTI000045662477)
et [article 11-1](https://www.legifrance.gouv.fr/loda/article_lc/LEGIARTI000045351577).

---

## Run 240 — `m0a_api_parity_dev_20260901_rerun1` (01/09/2026, terminé) — références M0a/M0b du chantier API

**Objet et changements avant lancement** : figer la référence de parité avant
l'extraction hexagonale (#439), sans aucun réglage qualité. Le code mesuré est
la révision `dev` `9bf1cf0cb92420e9e551f811edadb1d7129244b1`. La configuration
staging a été consommée telle quelle, sans override : intent
`openweight-medium`/Albert, générateur `deepseek-v4-flash`/Albert avec fallback
Scaleway `llama-3.1-70b-instruct`, sélecteur `openweight-large`/Albert,
embeddings Albert `openweight-embeddings` avec fallback Scaleway
`bge-multilingual-gemma2`, et prompt
`system_prompt_persona_gestionnaire_rh.md` (SHA-256 `108979e4…`). Le champ
legacy `system_prompt_name=system_prompt_V6_optimized_v2026-08-20.md` reste
présent dans la ligne `rag_config`, mais n'est pas le prompt résolu par le
runtime normalisé.

**Protocole M0a** : panel tagué `baseline_v1` de **98 questions**, sélection
cross-goldset (`--any-goldset`) et scope ministère `per-question` ; juge
souverain Scaleway `mistral-medium-3.5-128b` en vote majoritaire à 3 ; RAGAS
sauté ; enregistrement DB et déduplication par configuration. Le run apparié
officiel est **#230** `candidate_persona_gestionnaire_rh_deepseek_20260824` :
même fingerprint `51d6256b…`, même prompt, même panel et même protocole juge.
Le run #234 est exclu car il surcharge le prompt persona v2.

Le premier processus détaché **#238** s'est arrêté extérieurement après 25/98,
sans erreur dans les items persistés ; il a été marqué `failed` et remplacé par
le rerun propre #240. Le launcher avait aussi reçu par erreur
`--baseline-run-id 226` : cette comparaison embarquée, qui passe, reste un
diagnostic. La preuve officielle ci-dessous recalcule l'appariement contre
#230 ; ce choix de référence n'affecte aucune exécution ni aucun jugement.

**Résultats M0a** : 98/98, zéro erreur d'item, zéro échec juge, zéro fallback
générateur ; 294 appels juge pour 3,2243 €.

| Mesure | #240 | #230 apparié | Delta |
|---|---:|---:|---:|
| judge_pass (maj-3) | **0,6531** (64/98) | 0,6531 | **0** |
| doc_recall | 0,7243 | 0,7243 | **0** |
| hit_rate | 0,8061 | 0,8061 | **0** |
| retrieval_gap_rate | 0,1939 | 0,1939 | **0** |

La retrieval est identique dans chaque corpus. Le juge déplace un PASS de
`synthetic` vers MATTE, sans changer le total global, ce qui matérialise la
variance attendue du juge :

| Corpus | n | judge #240 | judge #230 | hit_rate #240 | doc_recall #240 |
|---|---:|---:|---:|---:|---:|
| DGAFP | 2 | 1,0000 | 1,0000 | 0,5000 | 0,0349 |
| MATTE | 12 | 0,5833 | 0,5000 | 0,9167 | 0,7907 |
| MSO | 4 | 0,5000 | 0,5000 | 0,5000 | 0,3452 |
| Service-Public | 14 | 0,6429 | 0,6429 | 1,0000 | 1,0000 |
| manual | 55 | 0,6545 | 0,6545 | 0,7455 | 0,6553 |
| synthetic | 11 | 0,7273 | 0,8182 | 0,9091 | 0,9091 |

**Snapshot reproductible** : la preuve versionnée est
[`evidence/m0a_api_parity_dev_20260901.json`](evidence/m0a_api_parity_dev_20260901.json),
fingerprint `ead6beec5b911d1ca8578823bec7c97ea79ddb3e1f7625092d93e1b140d49896`.
Elle enregistre le commit, l'empreinte de configuration du runner
(`51d6256b…`), la config pipeline normalisée (`87ab8ddb…`), les modèles et
fallbacks, les hashes des 36 prompts actifs en base et des 4 fallbacks locaux,
le panel et ses 98 IDs, les résultats et la comparaison #230. Les fingerprints
prompts base `bca512ab…`, prompts locaux `e6ad05de…`, panel `e25691b1…` et
corpus `f1ebccbe…` sont restés identiques entre le snapshot intermédiaire et la
fin du run. Le corpus figé compte 4 883 documents, 10 505 sections et les chunks
MATTE 2 455, Service-Public 4 993, DGAFP 8 592, RGRH 324, MSO 7 617, MI 707 et
MASA 1 216.

Les questions **q214** et **q676** restent incluses sans modification malgré
la dette connue #421 ; le panel complet et leurs empreintes individuelles sont
dans la preuve. Un `502` Albert sur q180 a exercé l'intent par défaut et le
fallback embeddings Scaleway ; q180 conserve néanmoins exactement les mêmes
`doc_recall=0`, `hit_rate=0` et verdict PASS que #230. Deux réponses sélecteur
non parseables ont exercé le fallback sûr top-5. Aucun de ces événements n'a
produit d'erreur d'item ou de fallback générateur.

**Référence M0b déterministe** : 7 fixtures synthétiques/publiques sans donnée
personnelle, 56 artefacts d'étape/résultat, 7/7 contrats de branche validés et
zéro fallback générateur. Le bundle
`tests/conformance/baselines/m0-api-parity-dev-9bf1cf0/` porte le fingerprint
`f5e9ffefe588248a352d7ac18a556df7bff6270a2879e7ddd32acc128733e02b` et
la même config normalisée que #240. Il couvre le chemin RAG, expansion
d'acronyme, legal-search/DGAFP, historique, scopes MATTE/MSO et les sorties
courtes chit-chat/document/hors périmètre. Le vérificateur offline impose les
schémas JSON, hashes, inventaire exact, garde données personnelles, couverture
déclarée et comparaison JSON exacte. Le rejet/retry sélecteur n'a pas de
fixture dédiée : il n'est pas produit de manière fiable par la config figée et
ne doit pas être forcé par un réglage qualité.

**Décision** : M0a et M0b sont figés comme références du chantier API. Aucune
curation goldset ni amélioration pipeline n'a été introduite ; #421 reste une
dette distincte à traiter hors de ce jalon.

## M1 — `m1_local_smoke_20260921` (21/09/2026, préparé)

**Avant lancement** : vérification du runner apparié sur q1 (MATTE) et q27
(MSO), sur la copie PostgreSQL locale du corpus staging. Deux paires au maximum
s'exécutent simultanément, avec une instance historique par question et le
service core partagé. Les deux runtimes écrivent leurs runs/traces localement ;
les items d'évaluation référencent leur `turn_id`. Aucun log utilisateur distant
n'est copié. Le run de référence M0a #240 et ses 98 items sont copiés localement.

Configuration inchangée, fingerprint `51d6256bace3d6c3c36b26ea0dee66b79ecc214f78e4b67dc6b76525e1bbf1ce` ;
générateur Albert `deepseek-v4-flash`, selector Albert `openweight-large`, juge
Scaleway `mistral-medium-3.5-128b`, majorité de trois votes, RAGAS désactivé,
scope `per-question`. Empreintes du code, questions et prompt enregistrées par
le runner. Les modifications mesurées ajoutent les métriques et projections SQL
manquantes et corrigent l’attribution des fallbacks dans le logger historique,
sans changement des décisions RAG. pgvector local 0.8.6, staging
0.8.2 : les résultats live seront appariés sur le même clone, avec #240 comme
référence historique complémentaire. Ce smoke de deux questions ne donne pas
à lui seul de GO M1.

**Résultats** : runs **locaux #241 (legacy) / #242 (core)** terminés, 2/2
items chacun sans erreur ni échec du juge ; hit_rate 1,0 des deux côtés.
Judge pass : 1,0 historique et 0,5 core. Ce petit panel valide le câblage,
pas la parité qualité. Les quatre runs de chat et leurs 26 événements sont
présents en base ; environnement `local` et métriques des six étapes métier
renseignés. Les questions, réponses gold et références des 98 questions sont
identiques aux items M0a #240 après normalisation du format des références.
Artefacts privés dans `_local/m1-20260921/smoke`. Le premier démarrage a
échoué à la validation des arguments avant création de run ou appel provider.


## M1 — `m1_local_paired_98_20260921` (21/09/2026, terminé)

**Avant lancement** : comparaison appariée complète des 98 questions M0a sur
le même snapshot local, ancien runtime et nouveau core. Même configuration
`51d6256b…`, juge Scaleway `mistral-medium-3.5-128b` en majorité de trois votes,
RAGAS désactivé, scope `per-question`, deux paires concurrentes au maximum.
Appels Albert/Scaleway et juge autorisés explicitement ; toutes les écritures
de chat, traces et évaluation restent locales. Le logger historique attribue
désormais les fallbacks au provider/modèle réellement utilisés.

Tolérances conservées du runner M0a : baisse maximale de 0,05 pour
`judge_pass_rate` et `doc_recall_avg`, avec lecture par corpus. Comparer le core
au runtime historique apparié et au run M0a #240 ; les écarts de corpus/pgvector
depuis M0a restent une limite explicite. Empreintes des sources, questions et
prompt dans les métadonnées des runs. Aucun réglage qualité entre les bras.

**Résultats** : runs locaux **#243 (historique) et #244 (core)** terminés,
98/98 chacun, sans erreur d'item ni de juge. Les deux obtiennent **64/98**
PASS (`0,653061`), un rappel documentaire `0,729138` et un hit rate `0,826531`.
Les seuils passent entre les deux bras et contre M0a #240 : delta juge nul,
delta rappel contre M0a `+0,004859`.

Relecture DB : 196 chats associés aux 196 items, 578 événements historiques et
676 événements core, tous `local`, aucune incohérence de configuration,
scope, provider/modèle, métriques, sources ou trace. Deux courts-circuits par
moteur ; l'API conserve correctement provider/modèle SQL `null` sans génération.
Les 290 appels LLM core réussis disposent de compteurs d'usage ; une tentative
de classification a échoué avant reprise, sans échec de run. Les tokens de cette
tentative interrompue ne sont pas inventés.

Code `16e6afe`, empreinte sources
`885ad582ee104e2b713d54dfd0d6e14885c8b1bcf8d128c04556f89752434582`.
Artefacts privés : `_local/m1-20260921/full` et `assessment-final.json`.
La décision finale utilise néanmoins le run corrigé suivant : l'égalité des
scores globaux ne dispense pas de corriger l'ordre des références découvert
pendant cette évaluation.

## M1 — `m1_local_core_orderfix_20260921` (21/09/2026, terminé — GO technique)

**Avant lancement** : le premier panel a révélé un écart déterministe dans
le texte des références Service-Public : l'adaptateur DB triait les clés JSON
avant leur rendu historique en chaîne dans le prompt. Le test SQL synthétique
`service-public-references` échoue avant correction et passe après. Le snapshot
immuable conserve désormais l'ordre reçu ; seul le calcul de révision trie les
clés. Aucun réglage de modèle, prompt, retrieval ou juge.

Réévaluation des **98 questions côté core uniquement**, comparées au bras
historique local #243 et à M0a #240. Le premier panel #243/#244 termine dans
son checkout figé ; le correctif est mesuré dans un checkout séparé. Cette
réutilisation du témoin évite 98 générations et 294 votes juge supplémentaires.
Même clone, configuration `51d6256b…`, questions, gold, scope `per-question`,
juge Scaleway `mistral-medium-3.5-128b` en majorité de trois votes, sans RAGAS.
Deux questions core simultanées au maximum. Les exécutions se chevauchent : les
latences mesurées décrivent ces runs, sans servir de benchmark de performance.
Les appels providers restent dans l'autorisation du smoke et du panel M1 ;
toutes les écritures DB et les artefacts restent locaux.

Tolérances inchangées : baisse maximale de 0,05 de `judge_pass_rate` et de
`doc_recall_avg`, contre le témoin #243 et M0a #240 ; analyse par corpus.
Empreintes du code, des questions et du prompt attachées au nouveau run.

**Résultats** : run local **#245**, 98/98, sans erreur d'item ni de juge.
Code mesuré `17c1955abd5d78e828b03bd86115dc36dc52d932` ; configuration
`51d6256b…`, empreinte des sources
`5ddfa118df1133323e9325ed9837911dbdb8fbe207edc27169678030210a41a8`,
questions `afd6cfc9…`, prompt `108979e4…`. Code et questions inchangés entre le
lancement et la fin ; les douze comptages du corpus sont également inchangés.

| Mesure | M0a #240 | Historique local #243 | Core corrigé local #245 |
|---|---:|---:|---:|
| judge_pass (majorité de 3) | 64/98 · 0,6531 | 64/98 · 0,6531 | **67/98 · 0,6837** |
| doc_recall | 0,7243 | 0,7291 | **0,7291** |
| hit_rate | 0,8061 | 0,8265 | **0,8265** |
| Erreurs d'item / juge | 0 / 0 | 0 / 0 | **0 / 0** |

Les deux gates globaux passent contre #243 et #240 : delta juge `+0,030612`,
delta rappel `0` contre #243 et `+0,004859` contre M0a. Hors des huit questions
déjà taguées `juge_borderline`, les deux bras locaux sont à **62/90** ; ce run
ne démontre donc pas une amélioration de qualité attribuable au correctif.

| Corpus | n | PASS historique | PASS core corrigé | Rappel documentaire, identique entre bras |
|---|---:|---:|---:|---:|
| DGAFP | 2 | 2 | 2 | 0,0349 |
| MATTE | 12 | 7 | 5 | 0,7907 |
| MSO | 4 | 3 | 4 | 0,6786 |
| Service-Public | 14 | 7 | 9 | 0,9286 |
| manual | 55 | 36 | 37 | 0,6579 |
| synthetic | 11 | 9 | 10 | 0,9091 |

L'analyse appariée compte sept passages FAIL→PASS et quatre PASS→FAIL.
Sur MATTE, q4 et q33 reculent malgré un rappel documentaire égal à 1 dans les
deux bras : refus de réponse jugé insuffisant pour q4, incomplétude pour q33.
Les deux contextes communs de q4 sont désormais textuellement identiques après
la correction d'ordre. Ces cas restent à surveiller en canary ; les petits
dénominateurs par corpus ne remplacent pas les tolérances globales fixées avant
lancement. Aucun réglage de qualité ni exclusion de question pour obtenir le GO.

Relecture DB finale : **98 chats core, 676 événements, 206 sources servies**,
aucun item orphelin ni incohérence de trace, scope, configuration, compteurs,
provider/modèle ou latence. 290 appels LLM réussis disposent de leur usage ;
trois tentatives de classification ont échoué avant reprise, sans échec final.
Leurs tokens non retournés restent inconnus. Les requêtes q30/MSO et q31/MATTE
se chevauchent réellement ; leur isolation complète est aussi couverte par les
tests de concurrence. Le smoke streamé ci-dessous valide les TTFT en DB.

**Décision : GO technique M1 vers D1–D4 après intégration des PR #579 et #580.**
Replays exacts 7/7, 27 sorties d'étapes, cinq contrôles négatifs détectés ;
964 tests API, 1 551 tests historiques (45 ignorés), mypy, Ruff et quatre
contrats d'import passent. La section « Reports depuis le runtime existant »
du LEDGER est vide. L'opérabilité du proxy et les métriques de coût complet
restent D4/M2. La différence pgvector 0.8.6 local / 0.8.2 staging et les index
reconstruits restent une limite explicite de cette preuve live locale.

[Preuve agrégée publiée](evidence/m1_api_parity_local_20260921.json), empreinte
`96809b972c5a83fd9deedde1ed0c65f2888bfee467771d34c71091283b53125d`.
Artefacts détaillés privés : `_local/m1-20260921/core-orderfix` et
`orderfix-assessment-final.json` ; aucun texte de question/réponse/contexte dans
la preuve publiée.

## Smoke streaming — `m1_local_stream_metrics_20260921` (21/09/2026, terminé)

**Avant lancement** : un tour q27/MSO sur le core corrigé `17c1955`, mêmes
providers Albert/Scaleway et clone local, sans juge. Vérifier avec des deltas
réels que les TTFT du run et de la génération sont distincts, puis relire le
run, ses sources, les compteurs d'usage et les timings SQL. Ce contrôle de
persistance complète les tests SSE/TCP de C7 ; il passe directement par le
service et ne constitue pas un nouveau test de proxy HTTP. Exécution détachée,
logs et écritures locaux, dans le périmètre du smoke autorisé.

**Résultats** : run `29c79ac84f3748d6ad79c93496e69d5b`, statut `completed`,
87 deltas et 1 332 caractères ; une source et sept événements `local` relus.
Durée du run `12 645 ms`, premier token depuis le début du run `6 063 ms`,
premier token depuis le début de génération `298 ms` ; les colonnes SQL
`ttft_ms` et `v3_ttft_ms` valent bien `298`. Provider réel Albert,
modèle `deepseek-v4-flash`, usage déclaré : 2 545 tokens d'entrée et 330 de
sortie, aucun fallback. Les valeurs JSON et SQL concordent.
Artefact privé : `_local/m1-20260921/stream-metrics.json`.

## M1 — `m1_local_paired_98_20260928` (28–29/09/2026, terminé — NO-GO)

**Avant lancement** : nouvelle comparaison appariée des 98 questions M0a,
après intégration de C7 et des corrections de `dev` (`7a1e5ac`) dans #580.
Le runner joint désormais tous les bras avant finalisation et attend la
persistance des annulations ; les estimations de volume core sont complétées.
Les protections de contexte vide, sources privées et pannes DB de `dev`
sont conservées. Les résultats du 21 septembre ne sont pas réattribués.

Même clone PostgreSQL local `assistant_rh_rag_local` sur `127.0.0.1:55434`,
pgvector 0.8.6, 4 882 documents et 10 397 sections. Les écritures d'évaluation,
chats et traces sont locales ; la base synthétique des tests utilise le port
55466. Les appels de génération, sélection et jugement utilisent les providers
Albert/Scaleway déjà configurés. Aucun changement de configuration distante.

Configuration attendue `51d6256bace3d6c3c36b26ea0dee66b79ecc214f78e4b67dc6b76525e1bbf1ce`,
générateur Albert `deepseek-v4-flash`, selector Albert `openweight-large`, juge
Scaleway `mistral-medium-3.5-128b`, majorité de trois votes, sans RAGAS,
scope `per-question`, deux paires simultanées au maximum. Les deux bras
s'exécutent sur le même code et snapshot, sans réglage qualité intermédiaire.
Tolérances M0a conservées : baisse maximale de 0,05 sur `judge_pass_rate`
et `doc_recall_avg`, contre le témoin apparié et #240 ; lecture par corpus,
avec attention aux q4/q33 MATTE et aux questions déjà taguées instables.

Le protocole prévoit de vérifier les empreintes du code, du panel, de la
configuration, des prompts et du corpus avant et après. Artefacts privés hors
Git dans `/tmp/assistant-rh-m1-20260928/`. Résultats finaux ci-dessous.

**Préflight terminé** sur `73e53767bb28f8ae1d98bea6b505b3ee7564f9ff` : les
98 questions, réponses gold et références sont identiques aux items #240.
Sources `e728708b4c0e64430ad526bcecdc9983ef2861a6c8770f4892d9efb74012081a`,
panel `afd6cfc97a4232e9f8b9253d9d9b5b930c63ed83421f544f5c8178a42e163bdc`,
snapshot config/prompts/acronymes/corpus
`092e036595dcb78d144fa128f07f05a55b3c5fe7dc3a8f70274a7af78abae572`.
Les comptages correspondent au clone du 21 septembre. Détail privé dans
`/tmp/assistant-rh-m1-20260928/before.json`.

**Arrêt initial avant autorisation** : le contrôle automatique a refusé les appels
Albert/Scaleway faute d'autorisation explicite de transmettre ce panel.
À ce stade, aucun nouveau run ID, appel provider ou résultat live ; les
résultats #243/#245 demeurent historiques.

**Autorisation obtenue le 28 septembre** : l'utilisateur autorise explicitement
l'évaluation complète et la transmission des questions, extraits de corpus et
réponses à Albert/DINUM et Scaleway. Lancement de la paire prévu avec les
paramètres et les écritures locales décrits ci-dessus.

**Lancé** : runs locaux **#246 (historique) / #247 (core)** sur `ea1115e`,
avec les mêmes sources `e728708b…` que le préflight et les tests. Processus
détaché, résultats privés dans `/tmp/assistant-rh-m1-20260928/paired/`.
La première paire termine sans erreur d'item ni de juge. Décision en attente
du panel complet ; CI Tests et CodeQL passent sur `4c7d293`.

**Interruption technique** : #246/#247 finissent `failed` avec
`ConnectionTimeout` lors de l'insertion d'un item, après une interruption
prolongée de l'exécution locale. Respectivement 57 et 58 items sont enregistrés,
sans erreur d'item ni de juge. Trois chats supplémentaires (deux historiques,
un core) sont persistés sans item d'évaluation associé ; ils restent conservés
et exclus de la comparaison qualité. Aucun de ces runs n'est déclaré complet.

**Avant reprise** : les empreintes sources, panel et snapshot complet restent
strictement identiques au préflight (`e728708b…`, `afd6cfc9…`, `092e0365…`).
Compléter seulement les **41 questions historiques manquantes** sous le label
`m1_local_resume_41_20260928` et les **40 questions core manquantes** sous
`m1_local_resume_40_20260928`, avec `--runtime legacy` / `--runtime core`.
Deux questions simultanées au maximum par moteur, mêmes modèles, trois votes,
scope, configuration et corpus ; autorisation de la campagne complète inchangée.
Les runs interrompus ne sont ni écrasés ni réétiquetés. La comparaison finale
assemblera 98 IDs uniques par moteur, en conservant les run IDs d'origine et
en distinguant les interruptions de l'évaluation qualité.

**Second arrêt local, constaté le 29 septembre** : #248 (core) finit `failed`
sur `OperationalError` avec 16 items ; le worker #249 (historique) a disparu
après 16 items et son statut `running` est régularisé en échec. Le système
signale des arrêts OOM ; l'audit intermédiaire chargé en mémoire a lui-même
été tué (137). L'audit est réduit aux colonnes utiles, sans charger les corps
de contextes/prompts/traces. Aucun code moteur ni paramètre provider ne change.
Le total acquis est de 73 items historiques et 74 core, sans erreur d'item.
Trois chats supplémentaires sans item associé s'ajoutent aux trois précédents.

**Avant continuation finale — `m1_local_remaining_25_20260929`** : snapshot,
panel et sources toujours identiques. Reprendre les 25 IDs absents de
l'intersection des deux bras avec `--runtime both`, deux paires au maximum,
mêmes modèles, trois votes et scope. Le résultat core q223 de #248 est
recalculé avec son témoin historique pour apparier la date des prompts après
le changement de jour ; il reste conservé mais n'entre pas dans l'agrégat
final. Ce choix est fixé avant le nouveau jugement, indépendamment du score.
Les 73 paires acquises et les 25 nouvelles formeront le panel de 98, avec
provenance par run et date. Aucun run interrompu n'est réécrit en succès.

**Résultat final le 29 septembre** : **#250 historique / #251 core** terminent
chacun 25/25 à 05:09 UTC, sur `c116d48`. Les reprises #248/#249 mesuraient
`99ef0f0` et la paire initiale `ea1115e` ; seules les pièces de documentation
ont changé entre ces commits. Les sources restent celles testées à `73e5376`.
L'assemblage contient **98 IDs uniques par moteur**, identiques à #240 :
historique **#246 + #249 + #250**, core **#247 + #248 + #251**, hors q223/#248
remplacé selon le protocole ci-dessus. Ces assemblages ne sont pas de nouveaux
run IDs en base. Les quatre runs interrompus restent en échec.

| Mesure | M0a #240 | Historique apparié | Core apparié |
|---|---:|---:|---:|
| Réponses validées | 64/98 (65,31 %) | 68/98 (69,39 %) | **62/98 (63,27 %)** |
| Rappel documentaire | 0,724278 | 0,729138 | **0,729138** |
| Hit rate | 0,806122 | 0,826531 | **0,826531** |
| Retrieval gap déterministe | 0,193878 | 0,173469 | **0,173469** |

| Corpus | n | PASS historique | PASS core | Rappel documentaire identique entre bras |
|---|---:|---:|---:|---:|
| DGAFP | 2 | 2 | 2 | 0,034884 |
| MATTE | 12 | 6 | 6 | 0,790675 |
| MSO | 4 | 4 | 3 | 0,678571 |
| Service-Public | 14 | 10 | 7 | 0,928571 |
| manual | 55 | 36 | 35 | 0,657879 |
| synthetic | 11 | 10 | 9 | 0,909091 |

**Décision : NO-GO M1 vers D1–D4.** Le core respecte les tolérances contre
M0a, mais son `judge_pass_rate` baisse de **0,061224 (6,12 points)** contre
le témoin apparié, au-delà de la baisse maximale autorisée de **0,05**.
Le seuil de rappel passe avec un delta nul. Le GO du 21 septembre reste
attaché à son ancienne révision ; il ne valide pas le code courant. La PR
#580 reste en brouillon. Aucun seuil, question ou paramètre n'est ajusté
après lecture des scores pour changer cette décision.

L'analyse appariée compte **60 PASS/PASS, 28 FAIL/FAIL, deux progrès et huit
reculs**. Les progrès concernent q1 et q211 ; les reculs q6, q20, q28, q186,
q188, q827, q926 et q4538. Tous les reculs conservent le rappel documentaire
de leur témoin. Sept sont classés `incomplete` par le juge ; q4538 est classé
`retrieval_gap` malgré un rappel égal à 1, ce qui ne prouve pas à lui seul
une perte de retrieval. q186/q827/q926 ont les mêmes contextes textuels et
longueurs de prompt ; les cinq autres diffèrent. Aucune cause déterministe
n'est établie, et la variance ne suffit pas à écarter ce résultat. Hors des
huit questions déjà taguées `juge_borderline`, historique **63/90**, core
**59/90** : diagnostic secondaire, sans effet sur le seuil du panel complet.

Les **98 jugements sont terminés dans chaque bras**, sans échec final d'item.
Un jugement core a seulement deux votes concordants sur trois demandés
(`2/2`) ; les autres ont trois votes. La couverture d'usage juge core est
incomplète : le coût total reste inconnu, sans extrapolation du vote manquant.
Les 290 appels LLM core réussis ont leurs compteurs d'usage ; une tentative
de classification échouée avant reprise reste sans usage factice.

**Audit final** : les 196 items retenus correspondent à 196 chats distincts.
Historique : **98 chats et 578 événements** ; core : **98 chats, 676 événements
et 203 sources persistées**. Aucune incohérence détectée de scope, trace,
configuration, provider/modèle, compteurs ou latence. Les six chats interrompus
sans item et le résultat q223/#248 remplacé restent conservés hors agrégat.
Les empreintes initiales et finales du code, du panel et du snapshot sont
identiques. Les dates effectivement rendues dans les prompts concordent entre
moteurs sur les 98 paires : 73 acquises le 28, 25 le 29. Aucun chevauchement
temporel inter-ministères n'a été observé dans ce panel ; l'isolation concurrente
est couverte par les tests déterministes. Le clone pgvector 0.8.6 et ses index
reconstruits ne prouvent pas l'identité des plans/rankings avec staging 0.8.2.

Replays M0b **7/7 exacts**, 27 sorties d'étapes, sept résultats structurés et
cinq contrôles négatifs détectés ; **1 257 tests API / 1 574 historiques**
réussis (46 historiques ignorés), Ruff, mypy et quatre contrats d'import au
vert sur les mêmes sources. La section des reports de parité du LEDGER est
vide ; le blocage actuel porte sur le seuil live, pas sur une dette masquée.

[Preuve agrégée publiée](evidence/m1_api_parity_local_20260928.json), empreinte
`845fd6862b1441b9cac1afe2436a15184c9854ac00e1a943b4b675984dcd1ab3`.
Artefacts détaillés privés : `/tmp/assistant-rh-m1-20260928/`, notamment
`final-assessment-final.json`, `before.json`, `after.json`, `prompt-dates.json`
et `loss-diagnostics.json`. La preuve publiée contient agrégats, IDs et
empreintes ; les textes de questions, réponses et contextes restent privés.

## M1 — diagnostic des écarts (30/09/2026, analyse terminée)

Lecture des 196 items de la campagne des 28–29 septembre, sans nouveau run,
appel provider ou écriture DB. Sources `e728708b…`, panel `afd6cfc9…` et
snapshot `092e0365…` vérifiés inchangés. CI Tests et CodeQL passent sur
`b57c498`. Les scores officiels et le **NO-GO** restent inchangés.

Prompts reconstruits et recoupés avec les traces/longueurs conservées : sur
96 paires RAG, **64 prompts sélecteur identiques**, dont **26 sélections
différentes** ; **56 entrées de génération identiques**, dont **54 réponses
différentes**. Les 192 réponses sélecteur enregistrées sont interprétées de
la même façon par les deux parseurs. Les deux autres paires sont des réponses
directes, sans génération.

Quatre reculs (q6/q20/q28/q4538) suivent une sélection différente malgré le
même prompt ; q188 reçoit déjà des candidats différents, notamment à cause
de la résolution SQL ambiguë de sections Service-Public. La section MATTE
pertinente demeure disponible dans les deux bras. Les trois autres reculs
(q186/q827/q926) partagent leurs entrées de génération et révèlent des motifs
juge incohérents : le témoin historique est crédité d'éléments absents de sa
réponse, dont l'absence est ensuite pénalisée côté core. Ces constats ne
certifient pas les réponses core et ne modifient aucun vote.

Le rappel global inclut les documents récupérés en amont, même éliminés par
le sélecteur. À la sortie du context builder, le rappel moyen est **0,460268
historique / 0,450397 core** ; pour q6, il passe de **1 à 0,6**, malgré un
rappel global égal à 1. La limite B2 des associations de sections ambiguës
est reproduite en lecture seule avec les helpers SQL réels ; elle reste
distincte des replays M0b exacts aux ports.

[Diagnostic détaillé](../architecture/hexagonal-split/13-m1-run-metrics.md#diagnostic-du-30-septembre-2026)
et [preuve agrégée](evidence/m1_api_parity_diagnosis_20260930.json), empreinte
`0bdc551f3459157dae63b95db68863d73b177b0e8a580fc696be5f4bcb90eba7`.
Artefacts privés dans `/tmp/assistant-rh-m1-investigate-20260930/`. Les requêtes
HTTP complètes d'origine n'étant pas enregistrées côté core, l'égalité des
prompts est reconstruite et recoupée ; aucun nouveau résultat live n'est
revendiqué et aucune correction du score officiel n'est appliquée.

## M1 — réévaluation `gold-quotes-v1` (30/09/2026, protocole avant lancement)

Autorisation utilisateur de poursuivre le diagnostic et les corrections,
puis de relancer une comparaison complète. Label
`m1_rejudge_gold_quotes_v1_20260930`, suffixes `m0a`, `legacy`, `core`.
Réévaluation de **294 réponses enregistrées**, sans nouvelle génération :
M0a #240, historique #246/#249/#250, core #247/#248/#251, avec la seule
exclusion déjà déclarée de q223/#248. Les anciens items et verdicts restent
intacts. Les 98 textes question/gold concordent dans les trois bras.
Empreinte du manifeste d'entrées :
`6dd46790aef6fd88ad701da5aa00621e0f086050b82d9214e50a05947f2ef120`.

Le juge reste Scaleway `mistral-medium-3.5-128b`, température 0,
majorité de trois votes avec quorum de deux, même rubrique, mêmes seuils,
sans RAGAS ni addendum implicite. Chaque vote énumère les points requis du
gold, leur couverture et des citations exactes. La validation mécanique
vérifie leur présence dans les textes (espaces normalisés), **pas leur
implication sémantique ni l'exhaustivité de l'audit**. Une seule réparation
d'une preuve mal formée est autorisée, indépendamment du verdict ; une
preuve encore invalide devient une erreur du juge. Aucun vote négatif
valide n'est relancé. Les trois audits et usages sont conservés.

Le scope porte `judge_evidence=gold-quotes-v1` : ces scores ne seront pas
comparés directement aux anciens scores. Concurrence de deux jugements,
écritures uniquement sur le clone local, checkpoint privé après chaque
réponse dans `/tmp/assistant-rh-m1-rejudge-20260930/`. Aucun provider de
génération n'est sollicité. Le script reproductible est
`scripts/conformance/m1_rejudge.py` ; `--prepare-only` a confirmé 98 items
uniques par bras. L'ordre question/bras est fixé avant les appels ; aucun
nom de moteur n'est transmis au juge.

La correction SQL sera évaluée dans une **nouvelle paire complète**, avec
ce même protocole de juge et les seuils existants (baisse maximale de
5 points de pass rate et de rappel contre le témoin et M0a réévaluée).
La campagne initiale reste **NO-GO** ; aucun recalcul rétroactif ni sélection
des seules questions perdantes n'est utilisé pour faire passer M1.

### Résultat technique v1 : #252 / #253 / #254, campagne interrompue

Trois items seulement (q1 dans chaque bras), neuf votes, aucun jugement
valide : les citations produites restent non littérales après réparation.
Arrêt demandé dès le premier échec de quorum ; les deux autres jugements
déjà engagés ont été attendus et sauvegardés. Les trois runs sont `failed`,
avec checkpoints et compteurs conservés. Aucun score de qualité ni résultat
de gate n'est déduit de cet échec du protocole de citation. Pas de reprise
de ces runs ni de remplacement de leurs items.

### Relance v2 préenregistrée : passages numérotés

Label `m1_rejudge_gold_passages_v2_20260930`, mêmes 294 entrées et même
empreinte, scope `judge_evidence=gold-passages-v2`. Chaque texte est découpé
en phrases/lignes sans réécriture. Le juge sélectionne des identifiants de
passages ; le code vérifie leurs bornes et extrait les citations exactes.
Cela évite de demander au modèle de recopier sans altération les textes
français et leur Markdown. Le modèle doit toujours justifier chaque point
requis ; la validation ne certifie toujours pas l'implication sémantique.

Même rubrique, modèle, température, majorité et seuils. Les réparations
restent bornées à une par vote mal formé. Un échec final de quorum arrête
désormais automatiquement les tâches en attente ; les appels engagés sont
attendus et conservés. Aucun verdict négatif valide ne déclenche de reprise.
Concurrence fixée à **quatre** jugements, uniquement sur réponses stockées.
Artefacts privés : `/tmp/assistant-rh-m1-rejudge-v2-20260930/`.
Les tests de validation des passages, quorum, conservation des votes et
sélection du panel passent. Aucune donnée textuelle brute n'est publiée.

### Correction indépendante de la résolution SQL

Le résolveur historique départage désormais les chemins/titres identiques
par `section_id`, comme le core, dans les deux schémas Service-Public
(sans colonne `section_id`, ou colonne partiellement renseignée). Une
relation explicite reste prioritaire. Le test différentiel garde les deux
sections ambiguës, insérées dans l'ordre inverse, pour les 15 combinaisons
mode/ministère ; le test de migration partielle exécute les deux helpers SQL.
Les deux divergences réelles du diagnostic se résolvent maintenant de façon
identique en lecture seule. Ce correctif ne prétend pas deviner le sens d'un
titre ambigu ni remplacer une réingestion avec liens explicites.
**1 257 tests API réussis**, aucun ignoré, dont les replays M0b privés.

## M1 — paire complète après départage SQL (30/09/2026, protocole avant lancement)

Label `m1_sql_ties_gold_passages_v2_20260930`, suffixes `legacy` et `core`.
Les deux moteurs régénèrent chacun les **98 réponses**, avec la correction
de départage SQL historique et le juge `gold-passages-v2` : aucun résultat
de la paire précédente n'est substitué. Sources mesurées
`440699d13d50ff5362e153eadfd73bb958ac7077e53f962772d479fee4abf5c0`
(code `cf937ee`), panel `afd6cfc9…`, configuration `51d6256b…`, snapshot
corpus/config/prompts/acronymes `092e0365…`, tous vérifiés avant lancement.

Paramètres identiques à la campagne du 28 septembre : Albert
`deepseek-v4-flash` pour la génération, `openweight-large` pour le sélecteur,
`openweight-medium` pour l'intention, scope `per-question`, juge Scaleway
`mistral-medium-3.5-128b`, majorité de trois, sans RAGAS, concurrence maximale
de deux paires. Seules les écritures du clone local sont autorisées.
Artefacts privés dans `/tmp/assistant-rh-m1-v2-20260930/`. Les résultats
seront comparés au témoin régénéré et à M0a réévaluée #255, avec baisse
maximale de **0,05** sur le pass rate et le rappel. Les anciens jugements
#252–254 sont invalides ; les réévaluations #255–257 utilisent v2.

Avant cette campagne : **1 257 tests API / 1 583 tests historiques réussis**,
46 historiques ignorés ; lint ciblé et diff vérifiés. Les scores partiels ne
permettent pas de conclure. La PR reste draft et la phase D reste bloquée
jusqu'à comparaison complète, audit de persistance et contrôle des empreintes.

Consignation de fin détachée préparée dans
`/tmp/assistant-rh-m1-v2-20260930/finish.py` : attend la fin des deux processus,
relit les résultats, audite chats/traces/scopes/sources/modèles, compare les
dates des prompts et les empreintes avant/après, puis publie uniquement les
agrégats. Les scénarios GO et NO-GO du rendu documentaire sont vérifiés dans
des copies temporaires ; un garde rejette les champs de texte brut. Si le
worktree ou les empreintes changent, la vigie conserve le bilan privé et
n'écrase aucun travail. Elle ne fait aucun appel provider et ne relance aucun
vote. Après un bilan valide, elle met à jour preuve, journal, rapport, LEDGER,
plan et description de #580 ; la PR reste draft, sans merge ni déploiement.

## M1 — bilan corrigé du 30/09/2026 (#255–259)

**GO technique M1 — campagne corrigée du 30/09/2026.** Core 60/98, témoin apparié 62/98, M0a réévaluée 60/98. Seuils inchangés : baisse maximale de 5 points de pass rate et de rappel contre chaque référence.

| Mesure | Run | Items | PASS / jugés | Rappel | Hit rate |
|---|---:|---:|---:|---:|---:|
| m0a_rejudged | #255 | 98/98 (completed) | 60/98 | 0.724278 | 0.806122 |
| legacy_rejudged | #256 | 98/98 (completed) | 64/98 | 0.729138 | 0.826531 |
| core_rejudged | #257 | 98/98 (completed) | 58/98 | 0.729138 | 0.826531 |
| legacy_live | #258 | 98/98 (completed) | 62/98 | 0.729138 | 0.826531 |
| core_live | #259 | 98/98 (completed) | 60/98 | 0.729138 | 0.826531 |

- `core_rejudged_vs_legacy_rejudged` : FAIL, panel complet/comparable : True/True.
- `core_live_vs_legacy_live` : PASS, panel complet/comparable : True/True.
- `core_live_vs_m0a_rejudged` : PASS, panel complet/comparable : True/True.

Empreintes code, panel et snapshot inchangées. Les comparaisons utilisent toutes `gold-passages-v2`. Les scores et le NO-GO du 29 septembre restent historiques ; aucune réécriture de ces verdicts. La validation des citations porte sur leur provenance, pas sur leur implication sémantique. La campagne visait les 294 réponses stockées et la nouvelle paire complète, sans sélection selon le score ; les effectifs réellement terminés figurent au tableau.

[Preuve agrégée](evidence/m1_api_parity_followup_20260930.json). Empreinte `b8acbd1c3325a593d5d1122399ca14a084a65d7d85bd21527cafb9d5afa7140a`. Artefacts détaillés privés, écritures uniquement locales. Les 196 items ont été persistés avant disparition du processus pendant la finalisation. Le statut core et les agrégats ont été reconstruits depuis ces lignes, sans rejouer de question ni modifier les verdicts ; les agrégats legacy reconstruits sont identiques à ceux déjà finalisés. Cause de terminaison non établie. Bilan consigné après cette récupération locale ; aucun appel provider depuis la vigie. PR conservée en brouillon ; aucun merge ni déploiement.

## M1 — diagnostic hors ligne de la paire corrigée (30/09/2026)

Analyse des 98 paires #258–259 et de leurs dix verdicts discordants, sans
nouvel appel aux fournisseurs ni modification des items ou des votes.
Le résultat officiel reste 60/98 core contre 62/98 historique (GO au seuil
préenregistré, six pertes et quatre gains).

Le départage SQL est aligné sur les 12 506 observations de chunks communs.
Sur 95 prompts sélecteur identiques, 49 sélections servies diffèrent ; sur
51 paires de messages de génération identiques, 50 réponses diffèrent.
Les 192 sorties brutes du sélecteur sont interprétées pareil par les deux
parseurs, dont huit échecs déclenchant le repli commun. Les pertes de sources
utiles sont observables sur q6, q224 et q225 ; des incohérences du juge
favorisent les deux bras, notamment q177, q186, q189 et q827.

La provenance des citations ne garantit pas leur implication sémantique ni
une grille de complétude commune. Prochain travail prioritaire : critères
atomiques figés par question, puis rejeu des mêmes sorties de modèles dans
les deux moteurs et traitement commun des enveloppes mal formées. Aucune
nouvelle campagne n'est lancée pour obtenir un meilleur score.

[Analyse détaillée](../architecture/hexagonal-split/13-m1-run-metrics.md) et
[preuve agrégée](evidence/m1_api_parity_corrected_diagnosis_20260930.json),
empreinte `cfcb0925ec9d3d43f1aeb6133a955f542baed2e838155815835277717ed458aa`.
Les limites de reconstruction des prompts et de finalisation sont documentées.
PR #580 conservée en brouillon.

## M1 — préenregistrement du rejeu déterministe `m1_frozen_outputs_20260930`

Contrôle hors ligne sur les 98 questions du run #259, sources de code au
commit `534ef86`. Aucun nouveau jugement ni appel d'inférence. Les réponses
brutes du classificateur et du sélecteur, la réponse finale et les scores de
sections sont figés depuis la campagne. Les données complètes nécessaires
sont préparées en lecture seule depuis le clone local inchangé.

Les traces M1 ne conservent pas tous les vecteurs et rangs bruts des recherches.
Le contrôle injecte donc un même pool de chunks à la frontière de sortie du
retriever : identifiants/ordre et scores journalisés, textes et métadonnées
réhydratés. Les scores de chunks journalisés sont arrondis. Il exerce les
vrais traitements de requête, agrégation, sélection, construction du contexte
et génération, ainsi que leur orchestration. Il ne constitue pas un rejeu
intégral des appels SQL, embeddings ou transports/fallbacks fournisseurs.
Le texte enregistré du fallback q222 est injecté comme résultat figé, sans
simuler à nouveau les pannes du fournisseur.

Critère : égalité exacte des projections d'étapes, des requêtes d'inférence,
des contextes, des références et des réponses finales ; consommation complète
des appels enregistrés. Rejeu final avec réseau interdit. Tout écart sera
rapporté, sans modifier les verdicts M1. Les sept scénarios M0b complets et
leurs contrôles négatifs seront exécutés séparément. Les données détaillées
restent privées hors Git ; seuls les agrégats et empreintes seront publiés.

### Résultat du rejeu `m1_frozen_outputs_20260930`

**98/98 paires exactes**, avec 578 étapes et 386 appels simulés par moteur.
Les 96 prompts sélecteur et 96 prompts utilisateur du générateur correspondent
aux messages reconstruits du run #259 ; ses 98 réponses finales sont conservées.
Les deux moteurs ont été réexécutés hors réseau, après préparation locale en
lecture seule. Les cinq mutations volontaires sont détectées (prompt, chunk,
contexte, réponse, appel supplémentaire).

Le premier cas a révélé un écart réel de prompt : départage non déterministe
des acronymes historiques de même priorité (CDI/CDD contre CDD/CDI). Le chargeur
historique a été aligné sur celui du core et testé sur les deux schémas de table.
Après cette correction, le panel complet passe. Cela ne mesure pas la part de
ce défaut dans l'ancien écart de qualité.

Validation : 274 tests ciblés, dont les sept scénarios M0b et leurs contrôles
négatifs, plus quatre tests d'intégrité du panel M1 ; Ruff et contrôle de diff.
Les limites annoncées restent applicables : frontière de retrieval figée,
scores de chunks arrondis, absence de rejeu des transports/fallbacks. Les
scores live précédents sont conservés ; aucun nouvel appel provider n'a été
lancé. La PR peut passer en revue ; la fiabilisation du juge reste distincte.

[Preuve agrégée](evidence/m1_api_parity_frozen_replay_20260930.json), empreinte
`2d24b9bc92a484cd6f3fe03f514ade778db84679f927a5ae85fdad1505bf99c3`.
Archive complète privée, avec sources, conservée hors Git.


## Régulation SQL — préenregistrement `sql_backpressure_20261021`

Comparaison avant/après sur staging, sans redimensionnement PostgreSQL, sans
modification des modèles, prompts, corpus ni `rag_config`. Deux changements :
admission bornée des recherches avant le pool et résolution des sections
Service-Public par couple document/chemin. Les règles de ranking sont conservées.

Contrôles prévus : égalité exacte des tuples SQL avant/après (identifiants,
texte, section, métadonnées, score, rang), tests d'annulation/file/pool, puis
20 réponses HTTPS séquentielles appariées (cinq questions contractuels sur les
quatre ministères : CDI, congés annuels, temps partiel, renouvellement CDD, congé
de formation). Réponses et sources conservées hors Git ; contrôle des erreurs,
présence des sources et des critères factuels, avec revue des écarts. Il s'agit
d'un panel borné sur la vraie API, pas de la campagne historique de 100 questions
ni d'une estimation statistique du score qualité global. Enfin deux vagues à
5 et deux à 10 utilisateurs, succès mesuré jusqu'à la fin SSE et non au HTTP 200.
Résultats négatifs inclus ; aucun changement de paramètres pour améliorer le score.

### Contrôles avant promotion

La référence HTTPS termine 20/20 réponses, avec sources, sur les cinq questions
et quatre ministères. Ce taux mesure la complétion ; ce n'est pas un score
de justesse. Les réponses sont conservées pour revue appariée. Une généralisation
du calendrier scolaire apparaît déjà dans la référence temps partiel MATTE ;
ce point devra être suivi dans le bras corrigé, sans modifier le panel.

Les 63 comparaisons SQL en lecture seule sur le corpus réel sont exactement
égales (sept sources, trois voies, sept formulations pour heading). Le premier
plan optimisé conservait un calcul plein texte sur des sections non référencées.
Après restriction aux IDs réellement utilisés par la source, les sept mesures
Service-Public passent de 711–929 ms à 105–174 ms, sans changement de tuples.
La projection matérialisée est limitée aux colonnes effectivement utilisées.

Tests locaux : 1 483 tests API validés, y compris les scénarios M0b privés ;
les premiers échecs venaient de dépendances de test absentes et de l'archive
privée non indiquée, corrigés dans l'environnement puis rejoués. La première
version est verte en CI ; la version finale doit repasser les contrôles et la
parité avant promotion. Revue indépendante sans blocage fonctionnel.


## Préenregistrement `sql_quality_attribution_20261021`

Suite à la comparaison live précédente (20 cas, réponses variables), isoler
l'intervention SQL `54882aa` -> `9087227` avec la vraie composition API. Les
40 traces historiques sont récupérées, mais leurs textes à 4096 caractères et
listes à 40 éléments ne permettent pas de certifier l'égalité intégrale.

Capture intégrale de 20 cas avec ancien pool/SearchStore, puis replay ancien et
corrigé depuis la même bande HTTP d'inférence (classification, embeddings,
rerank, sélection, génération SSE). SQL/contenus/configuration sont lus réellement
sur staging, avec empreinte avant/après, même rôle/date/code hors intervention.
Critère : capture = replay témoin = replay corrigé, sur chunks complets, sections,
sélections, contextes, prompts et réponse. Refuser appels inconnus, sorties de
bande non consommées et toute modification partagée. Aucun UPDATE rag_config,
aucune modification d'image, schéma, prompt ou dimensionnement.

Répéter deux fois les requêtes HTTP exactement enregistrées pour rerank,
sélecteur et générateur sur les cas 4, 6, 10, 12, 15, 16 et 17. Mesurer les
variations de scores/ordre, décisions après parsing et contenu de réponse ; ne
pas compter les identifiants de réponse ou jetons d'usage comme variation de fond.
Les erreurs/fallback/retry sont conservés ; une capture incomplète ou un statut
HTTP non-2xx est exclu de la preuve de parité sémantique. Le transport observe
les chunks au fil de leur consommation ; la complétion SSE exige le terminal
validé par le vrai ChatGateway, sans assimiler EOF et succès ni drainer le flux.
Ce protocole ne prouve pas une équivalence des délais ou des pannes.
Les critères factuels du panel précédent
restent figés. Les contrôles négatifs doivent détecter une bande modifiée ou un
prompt différent. Ce test causal ciblé ne remplace pas le score qualité goldset ;
il ne peut pas attribuer exhaustivement des sorties historiques tronquées ni
exclure les interactions de timing fournisseur sous charge.

Le premier lancement d'inférences a été refusé par l'approbation automatique
avant exécution. Vérification en lecture seule : les 40 runs historiques ont
utilisé Albert/openweight-large, rerank terminé sans repli. Le protocole est
restreint par garde d'egress à `albert.api.etalab.gouv.fr`, la destination DINUM
déjà configurée et utilisée par staging. Aucun appel Scaleway ni autre domaine
n'est permis dans cette expérience ; une tentative échoue avant le réseau.
Les clés HTTP ne sont jamais sérialisées.

### Résultat partiel — analyse sans nouvelle inférence

**60/60 comparaisons exactes du Retriever complet** : 20 requêtes historiques
traitées × trois vecteurs figés issus du corpus, 129–150 chunks par comparaison.
Textes, scores, métadonnées et ordre sont inclus. Les embeddings historiques
des questions sont absents : ces sondes établissent une équivalence bornée,
pas la restitution exhaustive des retrievers historiques.

Sur les 40 traces, les 20 listes rerankées ont les mêmes identifiants et ordre ;
six paires ne diffèrent que par les scores. Les prompts sélecteur reconstruits
sont identiques dans 20/20 paires, contre 8/20 pour les requêtes générateur.
Les choix de sections diffèrent dans 14/20 paires. Les 40 reconstitutions
concordent avec les projections de contexte et préfixes générateur sauvegardés.
Elles utilisent le corpus courant : un préfixe de 4 096 caractères ne certifie
pas le suffixe historique, et une projection ne contient pas le texte complet.

La reconstitution retrouve le prorata des congés (cas MASA 6) et le délai lié
au passage en CDI (cas MI 15) dans les contextes après dont les réponses les
omettent. Le cas MASA 10 généralise déjà avant le calendrier d'une population
particulière, avec une même requête générateur reconstruite avant/après. Le cas
MSO 16 transforme une règle de prise en compte d'interruptions en interdiction
de renouvellement. Ces écarts suggèrent omissions/confusions de génération,
sans régression SQL reproduite. Les effets de sélection, timing ou batching
ne sont pas tous causalement isolés.

Un candidat de consignes générales de périmètre et couverture est préparé dans
l'archive privée ; il n'est ni appliqué ni validé. Il ne remplace aucune règle
métier et ne peut récupérer une information éliminée par le sélecteur. Aucun
prompt, rag_config, déploiement ou dimensionnement n'a été modifié.

Deux lancements d'inférence ont été refusés avant exécution par l'approbation
automatique, y compris avec Albert comme unique destination. Motif : consentement
humain explicite requis pour la nouvelle transmission de contextes RH au
fournisseur. La question est en attente ; aucun nouvel appel modèle exécuté.
Le harnais exige un opt-in explicite et reste désactivé dans le manifeste.
Le rejeu causal intégral, la répétition des modèles et la validation du candidat
restent donc à faire ; aucun score qualité global n'est annoncé.

Validation locale : 14 tests synthétiques hors réseau, dont requêtes modifiées,
bande altérée/incomplète, multiplicité, destination interdite, absence de clé
HTTP archivée, progressivité, erreur après premier token, abandon et [DONE]
fractionné avec vrai ChatGateway sans EOF. La revue a fait corriger un buffering
initial puis une mauvaise assimilation de la complétion SSE à l'EOF HTTP.

[Preuve agrégée sans contextes RH](evidence/sql_quality_attribution_readonly_20261021.json).
Les traces, contextes, réponses et le candidat de prompt restent hors Git dans
l'archive locale `dat-sql-fix-2026-10-21/attribution`.

### Reprise explicitement autorisée

Le 21 octobre, l’utilisateur autorise explicitement les appels Albert DINUM et
les contextes RH pour la campagne des 20 cas et les répétitions ciblées. Le
protocole reste borné à cette destination ; configuration partagée et PostgreSQL
restent inchangés. La comparaison du candidat emploiera les mêmes contextes,
sans publication du prompt avant validation.

### Préenregistrement du candidat de prompt — contexte figé

Après la capture causale, comparer les prompts courant et candidat sur les
20 contextes complets capturés. Une génération par bras et par cas ; trois
par bras pour les cas 4, 6, 10, 12, 15, 16, 17, soit 34 paires / 68 appels.
Alterner le premier bras selon le cas et la répétition. Seul le message système
rendu change ; modèle, température, date, historique et contexte documentaire
restent identiques et leurs empreintes sont vérifiées avant émission.

Réutiliser les critères factuels figés du panel précédent. Distinguer omission
utile, affirmation non étayée/champ incorrect et simple variation rédactionnelle.
Une consigne n'est retenue que si son effet favorable se reproduit sans créer
de défaut nouveau dans le panel ; ce panel limité n'établit pas un score global.
Aucun juge externe, mutation de prompt partagé ou nouvelle optimisation des
consignes après lecture des réponses. Tous les essais, erreurs et résultats
négatifs sont conservés. Une seule tentative HTTP par essai, même validation SSE
que la vraie API et borne 120/240 secondes ; pas de repli fournisseur.

Le premier essai de capture réel a échoué sur le décodage raw gzip du harnais,
avant toute comparaison SQL. L'essai est archivé, la prise en charge Content-Encoding
corrigée et testée sur JSON/SSE ; la reprise conserve la même intervention SQL.

### Préenregistrement `selector_json_wrapper_quality_20261021`

Défaut concret indépendant du SQL : cinq sorties sélecteur sur 81 examinées
contiennent un JSON complet sous balise Markdown ouverte sans clôture. Le parseur
les rejette et utilise les cinq premiers candidats. Les 76 autres sorties ne
changent pas avec la correction locale, qui retire uniquement cette ouverture
en tête et conserve le décodage JSON strict. Les entrées incomplètes, la prose
finale et les objets multiples restent refusés.

Rejeu en lecture seule des cinq cas touchés : deux variantes du cas MSO16,
historique avant MSO12, historiques après MSO4 et MASA6. Même réponse sélecteur,
mêmes agrégats et configuration ; ancien/nouveau parseur puis vrai ContextBuilder.
Les contextes historiques témoin correspondent aux reconstructions précédentes.
Aucune inférence à cette étape. Le contexte final peut changer, donc une sortie
générateur figée ne permettrait pas de juger la qualité.

Comparer séparément les générations sur ces deux contextes, avec le prompt
système courant constant : trois répétitions par bras et par cas, soit 15paires /
30appels Albert. Alterner premier bras. Seul le dernier message utilisateur
contenant le contexte change ; modèle, température, date et système identiques.
Conserver tous les échecs. Réutiliser les critères factuels figés associés aux
questions originelles, distinguer perte de couverture et simple variation.
N'appliquer aucune modification partagée avant revue des résultats. Cette
correction ne rend pas les choix du modèle ni ses réponses déterministes.

### Extension exploratoire du cas103, sans modification des variantes

La revue aveugle initiale du test parseur observe zéro généralisation nette du
calendrier scolaire dans les trois témoins contre deux dans les trois contextes
corrigés. Les règles centrales sont pourtant présentes dans les deux contextes ;
seul un article thérapeutique périphérique est retiré. Ajouter sept générations
par bras de ce même cas, pour dix par contexte au total. Aucun changement de
prompt, contexte, modèle, température ou critère après lecture. Cette extension
est choisie après observation : conserver et présenter séparément les trois
premiers et les sept suivants, sans test statistique confirmatoire ni nouvelle
optimisation sur ce panel. Le correctif reste non déployé pendant cette analyse.

### Résultat final de l’attribution et des candidats

20/20 captures = replays ancien/corrigé exactement sur les six étapes, contextes,
prompts et réponses ; mêmes empreintes corpus/prompts/config/role avant/après et
entre reprises. L’ancien/nouveau SQL utilise cette fois les vrais embeddings
capturés, pas seulement les trois sondes de corpus. Aucune régression SQL directe
reproduite sur le panel séquentiel.

Les sept triplets d’inférence montrent scores rerank variables6/7 sans changement
d’ordre, choix sélecteur variables4/7, textes générateur variables7/7. Le prorata
MASA figure dans deux réponses sur trois d’une même requête générateur, absent
dans la troisième : omission variable malgré contexte identique.

Le candidat de consignes est écarté : 68/68 générations terminées, mais le
calendrier scolaire MASA est généralisé3/3 dans chaque bras, et des erreurs de
conditions persistent. Revue aveugle indépendante des42réponses ciblées ; aucun
score global ni amélioration uniforme revendiqués. Aucun prompt partagé changé.

Le candidat parseur est implémenté et testé localement. Les cinq replays de
contexte et30/30générations ne montrent pas de perte centrale sur les critères,
mais les réponses restent imparfaites. Le préavisCDI est dans les deux contextes
MSO renouvellement et leurs12réponses. Le signal initial MSO tempspartiel0/3 vs2/3
est suivi de3/7 vs1/7 dans l’extension exploratoire, soit3/10 dans chaque groupe.
Catégories ambiguë/omise distinctes ; extension post-observation, sans conclusion
statistique confirmatoire. Le parseur restaure la sélection, sans établir une
fiabilité factuelle globale. Aucune promotion/déploiement réalisé.

Validation :1475tests API synthétiques et1676tests racine passent (45skips),
165tests ciblés finaux, Ruff/format/4contrats d’import verts. Archive privéeM0b
lue avec accord explicite, checksum vérifié :18tests horsréseau passent, sans
changer la référence. Une transition C5 publique explicite autorise uniquement
le changement de sélection du cas rag-acronym-contract, archive intacte ; les
contre-tests sémantiques atteignent le prompt et la réponse au-delà des pins.
La normalisation n’accepte que des objetsJSON complets sous l’ouverture,
préservant le vieuxfallback sur[]/null/nombres/booléens/chaînes enveloppés.

Staging conserve l’imageSQL a7f43c02 et2pods prêts. Ni PostgreSQL, ni configuration
partagée, ni corpus modifiés. Aucun nouveau test de charge5/10 dans cette analyse.
Les essais interrompus et les résultats négatifs sont conservés horsGit.

[Preuve agrégée du run autorisé](evidence/sql_quality_attribution_live_20261021.json).
Rapport détaillé et réponses/contextes dans l’archive locale privée attribution.


## Run selector_staging_quality_load_20261021 — avant exécution

Demande explicite : déployer le correctif de lecture JSON du sélecteur sur staging,
refaire qualité et charge5/10 puis rechercher la limite jusqu’à50, sans changer
le dimensionnement PostgreSQL. Branches dev/staging actualisées : les correctifs
concurrents de noms de sources et de certificat sont conservés. Le prompt
candidat rejeté dans l’analyse précédente n’est pas adopté.

Référence qualité : nouveau passage HTTPS avant déploiement,20cas, cinqquestions
fois quatreministères, puis même panel après sur le runtime réellement déployé.
Critères factuels précédents conservés et réponses complètes archivées horsGit.
Revue aveugle par paires ; une différence single-shot ne suffit pas à attribuer
une régression, répétitions ciblées si nécessaire. Pas de score goldset100.

Charge : échauffement1, deuxvagues chacune à5,10,20,30,40,50utilisateurs synthétiques
authentifiés via Conversations HTTPS, nouvelleconversation et SSE réel. Succès :
texte,finish,DONE,sans erreur ou échec parsing, réponse complète avant120s.
Deuxvagues ne prouvent pas une charge continue. Stop de la montée si plus de10%
d’échecs, redémarrage/indisponibilité des pods cibles, changement de révision
ou configuration. P95 premiertexte supérieur à60s signalé comme dégradation.
Après récupération vérifiée, répéter au plus unefois le palier dégradé sans
augmenter la charge. Conserver tous les échecs et latences, ne pas retenter
les appels individuels. Observer activité PostgreSQL, files/erreurs API et
CPU/mémoire pods quand disponibles ; ne pas déduire CPU PostgreSQL de l’activité.

Appels Albert et contextes autorisés par l’utilisateur dans ce fil. Aucun
redimensionnement, modification partagée des prompts/rag_config/corpus ou
déploiement de production. Comptes/sessions/conversations synthétiques nettoyés
en fin de campagne. Plan et preuves privées : deliveries/selector-staging-2026-10-21.


## Run staging_stream_admission_50_20261021 — avant exécution

Demande explicite : augmenter l’admission API staging pour viser50 simultanées,
refaire la montée en charge et la qualité, sans redimensionner PostgreSQL.
Changement ciblé du chart staging : API_STREAM_WORKERS8→50 par processus,
avec un seul worker par pod et deux pods. La valeur50 par pod tolère aussi
une distribution inégale des50 clients. Aucun changement du défaut runtime8,
du pool4, de la régulation recherche3/queue64/attente10s, des ressources pods,
du tampon SSE32 ou des prompts/configuration/corpus.

Référence qualité : les20 derniers cas HTTPS du staging435d72fb, même sélecteur
et mêmes critères, seulement si la vérification live initiale confirme les
empreintes des entrées partagées. Garder ces réponses sans reroll. Après la
hausse déployée et vérifiée, mêmes20cas séquentiels, revue aveugle de fidélité
aux documents ; pas de score goldset100 ni de causalité depuis une seule paire.
Sous charge, conserver les réponses et revoir un panel équilibré du plus haut
palier atteint, en distinguant la dégradation technique des erreurs factuelles.

Montée HTTPS Conversations authentifiée : échauffement1 puis deux vagues
à5,10,20,30,40,50, barrière avant flux, échéance globale120s. Succès exige
texte,finish,DONE sans erreur SSE. TTFT>60s est un signal de latence dégradée,
pas un échec technique sous120s. Pas de retry individuel. Audit API après
chaque vague : statuts, événements, lanesSQL, tentatives/replis provider ;
rejets avant pipeline séparés des traces manquantes inattendues.

Arrêt de la montée si plus de10% d’échecs par vague, erreur de laneSQL/étape,
instabilité/redémarrage/pod cible manquant, télémétrie incomplète inexpliquée
ou mémoire mesurée durablement à85% de la limite. Après récupération, au plus
une répétition diagnostique au même palier, sans augmenter. Si l’état sain
ne revient pas ou si les erreursSQL persistent après charge, restaurer8 via
le chart staging. Toute interprétation conserve les échecs et bornes observées.

Snapshots des modules/paramètres/ressources et données partagées avant/après ;
activité PostgreSQL et métriques pods pendant les vagues, sans assimiler activité
et CPU PostgreSQL. Comptes/sessions/conversations synthétiques nettoyés en fin
de campagne. Appels RH Albert et campagne réelle autorisés dans ce fil.
Preuves privées : assistant-rh-infra/deliveries/stream-capacity-50-2026-10-21.
Aucune livraison production ni modification Terraform/PostgreSQL.

Bornes précisées avant toute charge : mémoire API échantillonnée avec les
timestamps metrics-server (scrutation ~2s plus temps des commandes). Trois
observations distinctes à85% de1Gio, ou une à95%, annulent la vague et arrêtent
la montée ; métrique absente = arrêt avant augmentation. Les échantillons
répétés du même timestamp ne prouvent pas une durée de pression mémoire.
Tous les appels hors rejets pré-pipeline doivent avoir leur run API terminal
avant le palier suivant, puis pause5s et contrôle santé. Tout timeout arrête
la montée quel que soit le taux global. Une répétition diagnostique nécessite
tous les runs terminaux,10s de calme et aucune requête API longue/bloquée ;
sinon pas de répétition après60s. Admission nominale100 avec2pods,150 pendant
un surge : ce n’est pas un engagement de débit et le test n’excède pas50clients.


## Run sql_search_capacity_20261021 — avant exécution

Demande explicite : analyser et corriger les échecs SQL à 30, déployer le
correctif staging puis refaire qualité et montée vers 50 sans redimensionner
PostgreSQL. Référence live attendue : staging 3096e3d, admission 50 par processus,
deux pods, pool 4 et recherche 3/file 64/attente 10 s. Les précédents résultats
restent conservés : 40/40 à 20 ; deux essais 18/30 ; aucune mesure à 40/50.

Diagnostic d'abord : plans SQL en lecture seule puis rejeu isolé des mêmes
requêtes et embeddings capturés, sans nouvelle inférence. Mesurer attente
d'admission, acquisition du pool et durée SQL ; comparer les résultats bruts
et fusionnés, sans réduire sources, limites, probes ou critères de pertinence.
Évaluer notamment la rafale de cinq lanes par question et un ordonnancement
plus progressif. Le diagnostic SQL isolé n'est pas une qualification HTTPS.

Après revue et tests : promotion par le circuit dev puis staging, vérification
Flux et code chargé. Référence qualité : les 20 derniers cas staging3096e3d,
dont 19 complets et une expiration génération, seulement si les entrées live
correspondent. Pas de sélection d'une meilleure référence. Mêmes 20 cas après,
revue factuelle aveugle et contrôle des réponses sous le plus haut palier tenté.
Les différences single-shot ne prouvent pas une régression causale ; conserver
les erreurs, fragments et divergences documentaires. Rejeu d'inférences figées
pour isoler l'effet du SQL/ordonnancement, conformance M0b hors réseau si requise.

Charge réelle HTTPS Conversations : échauffement 1, deux vagues à 5/10/20/30/40/50,
barrière avant départ SSE, échéance 120 s, aucune relance individuelle. Succès :
texte + finish + DONE, sans erreur ni étape/lanes manquantes. Arrêt de montée si
plus de 10% d'échecs, erreur SQL/étape, timeout, télémétrie manquante ou instabilité.
TTFT >60 s signalé sans masquer le succès sous 120 s. Après drainage terminal
et 10 s sans requête longue/bloquée, une seule répétition diagnostique au même
palier ; aucun palier supérieur après arrêt. Mémoire : trois observations
distinctes >=85% de 1Gi ou une >=95%, métriques absentes/âgées de plus de 90 s
ou surveillance arrêtée = arrêt. Premier contrôle obligatoire, watchdog 60 s.

Aucun changement partagé de prompts/configuration/corpus, taille PostgreSQL,
stockage, pool ou ressources pods sans justification du correctif. Pas de
production ni Terraform apply. Comptes synthétiques nettoyés. Appels Albert et
contextes RH déjà autorisés dans ce fil. Preuves privées hors Git :
assistant-rh-infra/deliveries/sql-capacity-fix-2026-10-21.

### Diagnostic et validation avant promotion

Rejeu SQL isolé, deux pools identiques au runtime, requêtes et embeddings réels
figés des 20 cas : référence séquentielle 20/20. Ancien fan-out à 30 questions :
26/30, 16 lanes refusées à l'entrée d'une file déjà pleine, aucune erreur de
checkout ou d'exécution SQL. Attente d'admission maximale des succès 8,157 s ;
checkout maximal 75,54 ms, loin de la borne 2 s. Ce diagnostic équilibré et sans
inférence ne reproduit pas exactement la distribution/temporisation HTTPS des
deux précédents essais 18/30 ; il isole le mécanisme de débordement.

Correctif : sémaphore local à chaque appel Retriever.retrieve, une seule lane
SQL active/en attente par question ; questions toujours concurrentes, toutes
les sources et lanes conservées. Aucun changement de requête SQL, classement,
score, limite, probes, politique d'erreur, pool ou borne globale. Le code exact,
chargé dans un processus de diagnostic isolé sans modifier les pods, termine
30/30 puis 50/50 ; chaque résultat fusionné est strictement égal à la référence
séquentielle correspondante. Les 50 terminent en 16,839 s dans ce diagnostic.
Ce chiffre n'est pas une qualification de latence ou capacité HTTPS réelle.

Revue indépendante sans bloquant. Tests ciblés retrieval : 46 passent, incluant
2/30/50 questions concurrentes et cancellation avec lanes locales en attente.
Suite API complète sur PostgreSQL synthétique local, avec archive privée M0b
hors réseau : 1521 passent. Suite racine : 1679 passent, 46 skips. Ruff/format et
quatre contrats d'import passent. Le premier sous-ensemble local avait échoué
en préparation (archive non configurée et sockets sandbox interdits), puis la
suite complète a été exécutée avec archive autorisée et sockets locaux permis.

Preuves privées : benchmark-sequential.json, benchmark-baseline30.json,
benchmark-real30.json et benchmark-real50.json. Les flags de pacing des deux
derniers concernent seulement l'adaptateur de mesure (désactivé) ; le pacing est
dans le code candidat, avec empreinte conservée dans candidate-code.json.


### Résultats staging — sql_search_capacity_20261021

PR #633 squash dev58f7edfe, promotion PR #634 merge staging86707388. CI dev,
rejeu privé M0b dev, CI staging et publication Kapsule réussis ; Flux et les deux
pods disponibles vérifiés avec empreintes du code. PostgreSQL, pool, ressources
pods et données partagées inchangés. Aucune production ni Terraform apply.

Qualité séquentielle : 20/20 complets après, contre 19/20 et une expiration à
120 s avant ; tous les essais sont conservés. Les 140 étapes sont ok, aucun
échec/fallback fournisseur observé. Revue factuelle aveugle de 20 paires, puis
20 paires du premier palier maximal, à 40 : 19 complets et un échec sans réponse,
sans sélection des succès. 220 citations exactes vérifiées. Erreurs documentaires
et différences défavorables persistantes (prorata, portée CDI/renouvellement,
réemploi), avec des améliorations ailleurs. Aucun score global ni régression
causale SQL établie ; résultats SQL figés exactement égaux sur 30 et 50.
Corpus de contrôle parfois divergent/versionné, sans validation du droit actuel.
Sources de contrôle : 27 documents consultés lors de la première revue, capture
intermédiaire enrichie à 28, puis 29 consultés pour la revue sous charge.

HTTPS : échauffement 1/1 ; deux vagues à 5 : 10/10 ; à 10 : 20/20 ; à 20 :
40/40 ; à 30 : 60/60. Premier 40 : 39/40. Arrêt sur erreur de retriever ; unique
répétition diagnostique à 40 après drainage : 37/40, mêmes questions/ministères
par index utilisateur. L'échec initial reste conservé. **50 non testé en HTTPS**.
30 confirmé sans erreur sur deux vagues ; 40 instable. Les journaux identifient une lane chunks DGAFP au premier essai,
puis trois lanes heading Service-Public dans la répétition, database_unavailable. La télémétrie ne distingue pas
admission/checkout/exécution ; les métriques de ces retrievers sont absentes,
le compteur failed_lanes=0 ne prouve donc pas zéro erreur. Pas d’attribution
à Albert. Campagne principale : 170/171 ; répétition : 37/40.

Rafales réelles avec échéance 120 s, aucune relance individuelle ; endurance
non qualifiée. Pics échantillonnés API : 130,96 Mi et 0,415 cœur par pod. PG :
maximum huit requêtes actives, âge maximal 2,808 s sur les deux campagnes,
aucun blocage observé. Pas de métrique CPU/RAM VM PG. Après drainage, un appel
RAG de récupération réussit en 34,501 s avec sept étapes ok. Santé finale et
nettoyage comptes/groupes/conversations des quatre préfixes vérifiés.

Agrégat : docs/evals/evidence/sql_search_capacity_20261021.json.
Rapport privé : assistant-rh-infra/deliveries/sql-capacity-fix-2026-10-21/
rapport-tests-staging.md. Le commit de résultats local est distinct du code
86707388 effectivement déployé ; aucune nouvelle livraison pour ces preuves.


## Run sql_admission40_20261022 — avant exécution (22 octobre 2026)

Demande : corriger les erreurs SQL DGAFP/Service-Public à 40 et refaire la
montée vers 50 avec qualité, sans redimensionner PostgreSQL. Référence staging
86707388 ; résultats précédents conservés : 60/60 à 30, 39/40 puis 37/40 à 40,
aucun 50 HTTPS. Une erreur chunks DGAFP et trois heading Service-Public ; cause
précise admission/checkout/exécution non distinguée dans les traces initiales.

Diagnostic isolé en lecture seule : sept reformulations réelles capturées,
embeddings figés, mesure admission/pool/check/SQL, répartition équilibrée et
asymétrique. Comparer résultats bruts/fusionnés et conserver tous les échecs.
Ne pas attribuer les erreurs à la VM sans preuve. Correctif guidé par les mesures,
puis tests ciblés, conformance hors réseau et revue indépendante avant promotion.

Après livraison vérifiée : même panel qualité 20 cas, référence précédente
20 complets réutilisable uniquement si code et données partagées correspondent.
Montée HTTPS [1,5,5,10,10,20,20,30,30,40,40,50,50], barrière de départ SSE,
échéance 120 s, aucune relance individuelle. Succès texte+finish+DONE et audit
terminal des étapes API. Arrêt sur erreur SQL/étape, timeout, télémétrie manquante,
instabilité ou plus de 10% d'échecs. Mémoire : trois mesures distinctes >=85%
de 1Gi ou une >=95%, métriques manquantes/âgées >90s ou watchdog >60s = arrêt.
Une seule répétition diagnostique au palier arrêté après drainage terminal et
10s sans requête longue/bloquée ; aucun palier supérieur pour cette révision.

Revue factuelle aveugle avant/après et du premier plus haut palier tenté :
20 premières combinaisons question/ministère, tri utilisateur, sans filtre de
succès. Fragments conservés non évaluables, aucun score global ni causalité
sur single-shot. Aucune mutation des prompts/config/corpus ni production ou
Terraform apply. PostgreSQL reste inchangé ; connexions/ressources ne sont pas
augmentées sans cause mesurée. Comptes synthétiques nettoyés en fin de campagne.
Appels Albert et contextes RH déjà autorisés dans ce fil. Preuves privées :
assistant-rh-infra/deliveries/sql-admission-40-2026-10-22.

### Diagnostic et correctif avant livraison — sql_admission40_20261022

Sept reformulations/embeddings déjà capturés, aucune nouvelle inférence pour le
diagnostic. Rejeu isolé des 40 entrées de la dernière répétition : 40/40 et
résultats identiques en séquentiel, répartition équilibrée, 85/15 et un seul
pool. Ce diagnostic SQL seul ne reproduit pas les quatre échecs HTTPS historiques.
En concentrant 50 appels sur un pool avec l'ancien délai 10s : 43/50, sept
expirations d'admission, zéro erreur checkout/check/exécution. Checkout maximal
67,548ms et SQL maximal1497,387ms. L'override30s termine50/50, résultats égaux
à la référence figée ; attente maximale11,673s, checkout65,920ms. Ce sont des
mesures SQL isolées, pas une qualification HTTPS ou de saturation de VM.

Correctif : override explicite API_DB_SEARCH_TIMEOUT_SECONDS=30 dans le chart
staging, défaut applicatif10 et bornage0<val<=30. Pool4, concurrence recherche3,
file64, checkout2s, timeout SQL10s et toutes les requêtes/classements inchangés.
Journaux internes à catégories fixes pour distinguer admission/checkout/check/
annulationSQL, sans texte pilote, DSN ni requête. Un check expiré peut produire
un avertissement spécifique puis connection_error ; ne pas compter ces lignes
comme deux incidents. Les traces historiques ne prouvent pas directement que
chacun des quatre échecs40 était une expiration d'admission : la nouvelle
recette HTTPS et ses catégories doivent confirmer le comportement corrigé.

90tests ciblés avec PostgreSQL synthétique local passent, incluant annulation,
réutilisation, trois recherches et lease réservé, lifespan avec override30.
Revue indépendante sans bloquant ; 31tests supplémentaires indépendants passent
et13sont skips faute de DSN dans son environnement, deux tests packaging passent.
Ruff/format, quatre contrats d'import, Helm lint et sept tests de garde CI passent.
Suite API complète/conformance et suite racine en cours avant promotion.

## M2 — préparation de la recette HTTP du 25 novembre 2026

Sur la base `74d7f29`, exercice de la parité directe ↔ route HTTP sur un
scénario synthétique avec historique et délégation individuelle. Vérification
de l’enveloppe JSON, du résultat structuré, des sources, de l’usage et du run
enregistré dans le store de test. Le serveur TCP de replay confirme la
compatibilité du SDK OpenAI 3.20.0 et de Pydantic AI 2.54.0 avec les réponses
JSON, SSE et l’erreur post-headers. Le panel privé de 98 questions reste à
rejouer sur la candidate.

La collecte live est préparée. La révision déployée, les empreintes du corpus
et de la configuration et la session de recette restent à vérifier depuis un
accès staging fonctionnel. Consigner le label au lancement et les résultats
à la fin de la campagne. [Protocole et état M2](../architecture/hexagonal-split/17-m2-staging-qualification.md)

Le rejeu complémentaire `m0b_http_20261125` passe **7/7 scénarios
enregistrés** via la route JSON avec délégation individuelle. Il couvre les
27 étapes et 23 appels d’inférence enregistrés par voie d’exécution, avec
égalité du résultat structuré entre le core et HTTP. La suite vérifie
l’empreinte de l’archive reconnue et détecte les cinq mutations prévues.
La campagne goldset live reste à lancer depuis le réseau de recette.

Le panel `baseline_v1` de PostgreSQL staging correspond exactement à
l’empreinte M1 `afd6cfc9…`. Il est exporté en lecture seule pour la collecte
HTTP avec 98 questions et les références résolues sur le corpus de la base.
Le clone local est refusé par le contrôle d’empreinte. Ce contrôle porte
sur les entrées du goldset. Le rejeu déterministe des réponses de fournisseurs
requiert toujours l’archive M1. [Recette HTTP](../architecture/hexagonal-split/17-m2-staging-qualification.md)

## M2 — préenregistrement `m1_http_staging_20261125`

Panel M1 de 98 questions, empreinte source `afd6cfc9…` et export HTTP
`2dfa5144…`. L’API Kapsule publie la révision `21aa3e3`, chart
`0.55.1+78870b6dd828`, image `sha256:432d8d3d…`. Deux pods utilisent
ce même digest. Conversations appelle l’API via le réseau privé depuis
la révision `3fe712b7`. Deux requêtes simultanées au maximum et une
délégation #596 neuve par requête. Les comptes de recette ne peuvent
accéder qu’à MATTE et MSO.

Les empreintes initiales de configuration, corpus et modèles sont
`a3f91465…`, `798ae4cb…` et `0ab54f64…`. Collecter les résultats de
transport et le rappel des sources servies. Le jugement M1 requiert un
contexte de génération complet et vérifié, ainsi qu’un rappel de
retrieval comparable. Vérifier les empreintes après la collecte et purger
les identités, sessions et lignes de recette à la fin.

Le contrôle depuis le backend Conversations confirme `/healthz` avec
configuration et base chargées, ainsi qu’un refus HTTP 401 du catalogue
sans délégation. La candidate utilise Albert DINUM pour l’inférence. Le
repli Scaleway est désactivé dans le pod. Le préflight du compte de purge
confirme ses droits en lecture seule.

Le premier lancement a été suspendu avant tout appel d’inférence. La
collecte a repris après l’autorisation explicite pour Albert DINUM et les
traces temporaires.

### Résultat de `m1_http_staging_20261125`

Les **98/98 réponses HTTP valides** sont identiques aux runs persistés.
MATTE : 94/94. MSO : 4/4. Latence médiane **12,63 s**, p95 **38,55 s**.
53 questions servent au moins une référence attendue. Le rappel moyen des
références servies atteint **45,14 %**. Le contrôle PDF retourne 200 pour
l’auteur et 404 pour l’autre compte du même groupe.

La reconstruction de 96 contextes concorde avec les projections et les
préfixes de prompts enregistrés. Deux questions suivent une réponse
directe. La troncature des listes de retrieval empêche le calcul du rappel
comparable à M1. Le jugement de référence reste à réaliser.

La candidate et ses empreintes sont inchangées après la collecte. La purge
supprime 98 runs et 676 traces. Le groupe, les comptes et les sessions de
recette ont été nettoyés, et l’ACL initiale est rétablie.
[Résultats agrégés](evidence/m2_http_goldset_staging_20261125.json)

## M2 — préenregistrement `m1_http_staging_judge_20261125`

Juger les 98 réponses capturées sur l’API `21aa3e3` avec les réponses de
référence M0a #240 et les contextes reconstruits pour les 96 parcours RAG.
Juge souverain M1 `mistral-medium-3.5-128b` sur Scaleway AI, majorité de
trois votes et citations vérifiées selon `gold-passages-v2`. Conserver les
votes dans des fichiers privés et comparer les scores aux bras M1.
Les diagnostics de rappel sont laissés vides car la capture HTTP initiale
conserve un inventaire de retrieval tronqué. Le jugement de cette capture et
la mesure sur une nouvelle capture complète ont des provenances distinctes.

### Résultat de `m1_http_staging_judge_20261125`

Le juge valide **69/98 réponses (70,41 %)**. Les 98 questions ont un
verdict majoritaire et les **294 votes** sont exploitables. Le score dépasse
M1 legacy live (62/98) de 7,14 points et M1 core live et M0a rejugé (60/98
chacun) de 9,18 points. Les diagnostics de retrieval étant absents
des entrées du juge, cette comparaison ne valide pas le gate M1.

## M2 — préenregistrement `m1_http_frozen_recapture_20261125`

Reprendre les 98 questions de M1 sur le code `21aa3e3` et le corpus
dont les empreintes ont été relevées lors de la collecte HTTP. Enregistrer
les sorties de recherche complètes et les appels d’inférence lors d’une
seconde campagne isolée en lecture seule. Deux appels simultanés au plus
vers Albert DINUM. Les runs de la capture sont conservés en mémoire.

Cette nouvelle capture fournit le rappel selon la métrique M1 et les
entrées d’un rejeu exact du moteur direct puis de la route JSON HTTP,
avec contrôle des empreintes et réseau coupé. Elle est datée et
versionnée séparément du rejeu historique de septembre.

Capture interrompue à la demande après **80/98 cas complets**. Les
empreintes staging correspondent à celles du début. Les processus de
capture sont arrêtés et l’ACL initiale est rétablie. Les 18 questions
restantes sont identifiées dans le point de reprise privé. Le rappel
global et le rejeu des 98 cas restent à vérifier après la reprise.

### Résultat de `m1_http_frozen_recapture_20261125`

Les 18 questions manquantes ont été capturées après vérification de
l’image et des empreintes staging. Les 98 cas correspondent au panel
certifié, dont 96 parcours avec retrieval et deux réponses directes.
Le rappel documentaire M1 est de **72,51 %** sur les 98 questions.
**81/98** retrouvent au moins un document attendu. L’écart est de
−0,41 point contre M1 legacy live et core live et de +0,08 point
contre M0a rejugé.

Le test de conformance passe sur **98/98 cas** depuis la sortie du
retriever. Les étapes comparées, réponses, sources, usages et enveloppes
JSON sont exacts. Les empreintes de staging concordent après la reprise,
les runs de capture restent en mémoire et l’ACL initiale est rétablie.
Le score du juge provient de la collecte HTTP initiale. Le rejeu du lot
historique de septembre requiert toujours l’archive M1 #259.
[Bilan #530](evidence/m2_d3_staging_followup_20261125.json)

## M2 — préenregistrement `m1_gate_same_capture_20261125`

Mesurer le rappel et juger les réponses de la même capture
`m1_http_frozen_recapture_20261125` sur l’API `21aa3e3`. Figer les
98 réponses, contextes effectivement utilisés et diagnostics de retrieval
à partir de l’archive `4e84366b…`. Vérifier le panel M1, les références
M0a #240 et l’empreinte des alias documentaires avant le jugement.

Utiliser Scaleway AI `mistral-medium-3.5-128b`, trois votes,
`gold-passages-v2` et le calcul M1 des diagnostics. Comparer au legacy
live #258, au core live #259 et à M0a rejugé #255, avec une baisse
maximale de cinq points sur chacune des deux métriques. Le protocole
porte sur la capture complète dont le rejeu JSON est déjà vérifié.

### Résultat de `m1_gate_same_capture_20261125`

**Gate M1 validé.** **65/98 réponses (66,33 %)** passent le jugement
et les **294 votes** sont exploitables. Le rappel documentaire des mêmes
cas est de **72,51 %**, avec au moins un document attendu retrouvé pour
81 questions. Le corps de la réponse servi est jugé avant le bloc des
sources, avec les contextes et les diagnostics de retrieval de la
même capture.

Face à M1 legacy live, la validation gagne 3,06 points et le rappel
recule de 0,41 point. Face à M1 core live, les écarts sont de
+5,10 et −0,41 point. Face à M0a rejugé, les écarts sont de +5,10
et +0,08 point. Tous respectent la tolérance de cinq points.
[Preuve du gate M1](evidence/m2_m1_gate_same_capture_20261125.json)

## Préenregistrement `api_scw_sans_albert_20261218` (18/12/2026)

Évaluer le moteur API `c529d4d` dans un pod isolé de staging, avec la
configuration et les corpus de staging en lecture seule. La table de questions
étant vide, reprendre les 98 cas du panel privé M1 par ministère, après
vérification de leur empreinte et de celle des références du 25 novembre.
Le moteur historique Streamlit ne couvre pas le câblage de l’API.

Simuler des 503 sur tous les appels Albert, sans clé Albert. Utiliser GPT-OSS
120B pour la classification, la reformulation, la sélection et la génération
en flux, BGE Multilingual Gemma2 pour les embeddings et Qwen3 Embedding 8B
pour le reclassement. Capturer les étapes et le contexte final en mémoire.
Comparer au [panel M1 du 25 novembre](evidence/m2_m1_gate_same_capture_20261125.json)
avec le juge Scaleway Mistral Medium 3.5, trois votes, `gold-passages-v2`,
et les métriques documentaires M1. La référence historique donne 65/98
réponses validées et 72,51 % de rappel. La tolérance M1 est de cinq points.
Le corpus et les réglages ont pu évoluer depuis cette mesure.

### Reprise `api_scw_sans_albert_20261218_retry`

Le cas 229 a échoué à l’étape d’embedding. Après le premier passage,
rejouer une fois à configuration identique les seuls cas sans réponse à
cause d’une erreur technique. Conserver les échecs initiaux séparément.
Ne rejouer ni les refus documentaires ni les réponses jugées insuffisantes.

### Résultats de la bascule Scaleway

Le commit signé `fe77caa` possède le même arbre Git que `c529d4d`. Le pod
de recette a chargé les modules modifiés dans l’image de la v0.15.6, avec
quatre exécutions concurrentes au maximum. Cette mesure couvre le moteur
de l’API en flux. Elle ne couvre ni l’authentification ni le transport
Conversations. [Résultats agrégés](evidence/api_scw_sans_albert_20261218.json)

97/98 exécutions réussies au premier passage. Avec l’erreur comptée à zéro,
le rappel atteint 68,74 % et 77 questions retrouvent un document attendu.
Le cas 229 a abouti lors de sa seule reprise, puis le juge a rejeté sa réponse.
Les 98 exécutions terminées ont toutes utilisé Scaleway pour l’analyse,
l’embedding, le reclassement et la sélection. Le sélecteur a refusé toutes
les sources une fois, déclenchant la réponse prévue en cas de contexte
insuffisant. Les 97 autres générations ont utilisé Scaleway. La durée médiane
des exécutions terminées est de 28,4 s et le 95e centile de 45,6 s.

| Corpus | Réponses validées | Au moins un document attendu | Aucun document attendu retrouvé | Rappel moyen |
| --- | ---: | ---: | ---: | ---: |
| MATTE | 9/12 | 12/12 | 0/12 | 83,23 % |
| Service-Public | 8/14 | 14/14 | 0/14 | 100 % |
| MSO | 2/4 | 4/4 | 0/4 | 67,86 % |
| Manuel | 38/55 | 37/55 | 18/55 | 54,85 % |
| DGAFP | 1/2 | 0/2 | 2/2 | 0 % |
| Synthétique | 9/11 | 11/11 | 0/11 | 100 % |
| **Total** | **67/98** | **78/98** | **20/98** | **69,25 %** |

Les 294 votes sont exploitables. Le taux de validation atteint 68,37 %
(+2,04 points), le taux de succès documentaire 79,59 % et le taux sans
document attendu 20,41 %. Le rappel recule de 3,25 points. Les deux
indicateurs de comparaison restent dans la tolérance annoncée. Les écarts
se concentrent sur les cas manuels et les deux cas DGAFP. Les alias
documentaires ont changé depuis novembre. Cette comparaison historique
ne permet pas d’attribuer l’écart au seul fournisseur.

Aucune des 98 questions autonomes n’a déclenché de reformulation explicite.
Un test complémentaire avec deux messages d’historique et des erreurs 429
simulées a confirmé que Scaleway réintroduit le sujet des congés annuels
dans une relance sur le temps partiel, puis produit une réponse en flux.
