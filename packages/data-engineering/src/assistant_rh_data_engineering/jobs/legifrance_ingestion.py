from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

cwd = Path.cwd().resolve()
REPO_ROOT = cwd.parent if cwd.name == "scripts" else cwd
PYTHONPATH_ENTRIES = [
    REPO_ROOT,
    REPO_ROOT / "packages/data-engineering/src",
    REPO_ROOT / "packages/shared-config/src",
]
for entry in reversed(PYTHONPATH_ENTRIES):
    entry_str = str(entry)
    if entry_str not in sys.path:
        sys.path.insert(0, entry_str)


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def chunked(items: list[dict[str, Any]], size: int) -> list[list[dict[str, Any]]]:
    if size <= 0:
        return [items]
    return [items[i : i + size] for i in range(0, len(items), size)]


def load_article_config(config_path: Path) -> dict[str, Any]:
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Le fichier article config doit contenir un objet JSON.")
    return payload


def normalize_article_number(value: str) -> str:
    return re.sub(r"[.\s]+", "", (value or "").strip())


def resolve_short_ids(raw_numbers: list[str]) -> list[str]:
    seen: set[str] = set()
    short_ids: list[str] = []
    for raw in raw_numbers:
        article_number = str(raw).strip()
        if not article_number:
            continue
        short_id = normalize_article_number(article_number)
        if short_id in seen:
            continue
        seen.add(short_id)
        short_ids.append(short_id)
    return short_ids


def resolve_short_ids_from_reference_csv(csv_path: Path) -> list[str]:
    import csv

    csv.field_size_limit(10**8)
    with csv_path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        seen: set[str] = set()
        short_ids: list[str] = []
        for row in reader:
            cid = str(row.get("cid") or "").strip()
            if not cid or cid in seen:
                continue
            seen.add(cid)
            short_ids.append(cid)
    return short_ids


def load_artifacts(
    lake_root: Path,
    short_ids: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    silver_documents_dir = lake_root / "silver" / "documents"
    silver_sections_dir = lake_root / "silver" / "sections"
    gold_chunks_dir = lake_root / "gold" / "chunks"

    documents: list[dict[str, Any]] = []
    sections: list[dict[str, Any]] = []
    chunks: list[dict[str, Any]] = []

    if short_ids:
        for short_id in short_ids:
            document_path = silver_documents_dir / f"{short_id}.document.json"
            sections_path = silver_sections_dir / f"{short_id}.sections.jsonl"
            chunks_path = gold_chunks_dir / f"{short_id}.chunks.jsonl"
            try:
                documents.append(read_json(document_path))
            except FileNotFoundError:
                pass
            sections.extend(read_jsonl(sections_path))
            chunks.extend(read_jsonl(chunks_path))
        return documents, sections, chunks

    for document_path in sorted(silver_documents_dir.glob("*.document.json")):
        documents.append(read_json(document_path))
    for sections_path in sorted(silver_sections_dir.glob("*.sections.jsonl")):
        sections.extend(read_jsonl(sections_path))
    for chunks_path in sorted(gold_chunks_dir.glob("*.chunks.jsonl")):
        chunks.extend(read_jsonl(chunks_path))

    return documents, sections, chunks


def dedupe_chunk_ids(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: dict[str, int] = {}
    output: list[dict[str, Any]] = []
    for row in chunks:
        item = dict(row)
        chunk_id = str(item.get("chunk_id") or item.get("hash_id") or "").strip()
        if not chunk_id:
            seed = "|".join(
                [
                    str(item.get("short_id", "")),
                    str(item.get("qa_id", "")),
                    str(item.get("role", "")),
                    str(item.get("chunk_index", "")),
                    str(item.get("text", "")),
                ]
            )
            chunk_id = "sha1:" + hashlib.sha1(seed.encode("utf-8")).hexdigest()

        occurrence = seen.get(chunk_id, 0)
        if occurrence:
            unique_seed = "|".join(
                [
                    chunk_id,
                    str(item.get("short_id", "")),
                    str(item.get("section_path", "")),
                    str(item.get("qa_id", "")),
                    str(item.get("chunk_index", "")),
                    str(occurrence),
                ]
            )
            unique_id = "sha1:" + hashlib.sha1(unique_seed.encode("utf-8")).hexdigest()
            item["chunk_id"] = unique_id
            item["hash_id"] = unique_id
        else:
            item["chunk_id"] = chunk_id
            item["hash_id"] = chunk_id

        seen[chunk_id] = occurrence + 1
        output.append(item)
    return output


def _group_artifacts_by_uid(
    documents: list[dict[str, Any]],
    sections: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Regroupe les artefacts chargés par uid (short_id en upper).

    Les sections sont rattachées via ``doc_id -> uid`` ; les chunks portent
    ``short_id`` (textes) ou ``cid`` (articles). Sert au chemin delta, qui
    ré-ingère document par document.
    """
    docs_by_uid: dict[str, dict[str, Any]] = {}
    docid_to_uid: dict[str, str] = {}
    for document in documents:
        uid = str(document.get("short_id") or "").strip().upper()
        if not uid:
            continue
        docs_by_uid[uid] = document
        doc_id = str(document.get("doc_id") or "")
        if doc_id:
            docid_to_uid[doc_id] = uid

    sections_by_uid: dict[str, list[dict[str, Any]]] = {uid: [] for uid in docs_by_uid}
    for section in sections:
        uid = docid_to_uid.get(str(section.get("doc_id") or ""))
        if uid is not None:
            sections_by_uid[uid].append(section)

    chunks_by_uid: dict[str, list[dict[str, Any]]] = {uid: [] for uid in docs_by_uid}
    for chunk in chunks:
        uid = str(chunk.get("short_id") or chunk.get("cid") or "").strip().upper()
        if uid in chunks_by_uid:
            chunks_by_uid[uid].append(chunk)

    return {
        uid: {
            "document": docs_by_uid[uid],
            "sections": sections_by_uid.get(uid, []),
            "chunks": chunks_by_uid.get(uid, []),
        }
        for uid in docs_by_uid
    }


# Résolution d'ownership PISTE (getArticle) des articles corpus hors TOC :
# borne le nombre d'appels API par run — l'excédent reste flagged (fail-closed).
_RESOLVE_OWNERSHIP_CAP = 200


def ingest_delta(
    writer: Any,
    grist: Any,
    piste: Any,
    documents: list[dict[str, Any]],
    sections: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    *,
    source: str = "legifrance",
    requested: set[str] | None = None,
    dry_run: bool = False,
    writeback_enabled: bool = True,
    grist_table_id: str | None = None,
    target_env: str = "prod",
    toc_date_millis: int | None = None,
    max_auto_stale: int | None = None,
    live_materializer: Any | None = None,
) -> dict[str, Any]:
    """Ingestion delta-aware Légifrance (E2.3-b v2, #289).

    Chaque ligne Grist Légifrance = un **texte suivi** dont les articles sont
    dérivés de sa TOC PISTE (``legi/tableMatieres`` pour le code,
    ``lawDecree`` pour les décrets/arrêtés). Hors ``dry_run`` : ré-ingère
    new/changed article par article (atomique, table legacy dgafp — l'unique
    surface servie), cascade les abrogés/retirés/stale **attribuables**, et
    écrit le statut en Grist, **agrégé par texte suivi**.
    """
    import time as _time

    import requests as _requests

    from assistant_rh_data_engineering.legifrance.live import (
        canonical_article_from_response,
        canonicalize_toc_from_silver,
        replace_toc_article,
        silver_version_index,
    )
    from assistant_rh_data_engineering.legifrance.piste import PisteError
    from assistant_rh_data_engineering.legifrance.piste import article_parent_text_uids as _article_parent_text_uids
    from assistant_rh_data_engineering.legifrance.reconcile import (
        DEFAULT_MAX_AUTO_STALE,
        STATUT_ERREUR,
        STATUT_INGERE,
        STATUT_REEL_INGERE,
        STATUT_REEL_NON_TROUVE,
        STATUT_SUPPRIME,
        build_legifrance_plan,
        build_writeback_fields,
        plan_summary,
        select_legifrance_rows,
        writeback_fiches,
    )

    records = grist.list_records(grist_table_id)
    selection = select_legifrance_rows(records)

    toc_by_text: dict[str, Any] = {}
    date_millis = toc_date_millis if toc_date_millis is not None else int(_time.time() * 1000)
    for row in selection.followed_rows:
        if row.limbo:
            continue
        try:
            toc_by_text[row.uid] = piste.text_articles(row.uid, date_millis, kind=row.kind)
        except _requests.RequestException as exc:
            if row.active:
                raise PisteError(f"TOC PISTE ({row.kind} {row.uid}) en échec: {exc}") from exc
            # Texte abrogé dont la TOC ne répond plus : ses articles resteront
            # inattribuables (flagged), jamais cascadés à l'aveugle.
            print(f"[warn] TOC PISTE indisponible pour le texte abrogé {row.uid}: articles laissés en flagged. ({exc})")

    # Une clé historique de dump n'est pas une preuve d'identité. Les mappings
    # getArticle vérifiés peuvent préciser la TOC ; JORFARTI reste un CID valide.
    # Résoudre AVANT d'étendre --uid : le remplaçant déjà en Silver doit rester
    # inclus même si un précédent run a échoué après sync, avant l'insert DB.
    toc_by_text = canonicalize_toc_from_silver(toc_by_text, documents)

    if requested is not None:
        # Un --uid ciblant un alias de version doit embarquer son cid chronique
        # (et inversement) : sinon un run ciblé cascaderait l'ancienne identité
        # SANS ingérer son remplaçant (trou de couverture le temps d'un run).
        expanded = {str(uid).strip().upper() for uid in requested}
        for articles in toc_by_text.values():
            for article in articles:
                aliases = {str(alias).strip().upper() for alias in (getattr(article, "alias_ids", ()) or ()) if alias}
                aliases.add(str(article.cid).strip().upper())
                version_id = str(getattr(article, "version_id", "") or "").strip().upper()
                if version_id:
                    aliases.add(version_id)
                if aliases & expanded:
                    expanded.update(aliases)
        requested = expanded

    materialized_by_uid: dict[str, set[str]] = {}
    for document in documents:
        uid = str(document.get("short_id") or "").strip().upper()
        versions, _ = silver_version_index([document])
        materialized_by_uid.setdefault(uid, set()).update(versions)
    active_texts = {row.uid for row in selection.followed_rows if row.active}

    # Un --uid canonique LEGIARTI peut cibler une entrée TOC encore exposée sous
    # un JORFARTI provisoire. Le CID demandé n'existe alors dans aucun alias TOC :
    # il faut résoudre getArticle AVANT le filtre ciblé, puis réutiliser cette
    # réponse pendant la matérialisation (un seul appel API).
    prefetched_live_responses: dict[str, dict[str, Any]] = {}
    requested_resolution_failures: dict[str, str] = {}
    if requested is not None:
        known_aliases: set[str] = set()
        provisional_by_version: dict[str, list[Any]] = {}
        for text_uid, articles in toc_by_text.items():
            if text_uid not in active_texts:
                continue
            for article in articles:
                if str(article.etat or "").strip().upper() != "VIGUEUR":
                    continue
                version_id = str(article.version_id or article.cid).strip().upper()
                aliases = {str(alias).strip().upper() for alias in (*article.alias_ids, article.cid, version_id) if alias}
                known_aliases.update(aliases)
                if str(article.cid).strip().upper().startswith("JORFARTI"):
                    provisional_by_version.setdefault(version_id, []).append(article)

        for requested_uid in sorted(requested - known_aliases) if provisional_by_version else ():
            if not requested_uid.startswith("LEGIARTI"):
                continue
            try:
                response = piste.get_article(requested_uid)
                response_article = response.get("article") or response
                if not isinstance(response_article, dict):
                    raise RuntimeError(f"getArticle({requested_uid}) sans objet 'article'.")
                response_version = str(response_article.get("id") or "").strip().upper()
                for expected_article in provisional_by_version.get(response_version, []):
                    canonical = canonical_article_from_response(expected_article, response, as_of_millis=date_millis)
                    canonical_aliases = {str(alias).strip().upper() for alias in (*canonical.alias_ids, canonical.cid, canonical.version_id) if alias}
                    if requested_uid not in canonical_aliases:
                        continue
                    requested.update(canonical_aliases)
                    prefetched_live_responses[response_version] = response
                    break
            except Exception as exc:  # noqa: BLE001 — protège le --uid d'une suppression sans remplaçant
                requested_resolution_failures[requested_uid] = str(exc)
                print(f"[warn] résolution PISTE du --uid {requested_uid} en échec: {exc}")

    live_candidates: dict[str, Any] = {}
    for text_uid, articles in toc_by_text.items():
        if text_uid not in active_texts:
            continue
        for article in articles:
            if str(article.etat or "").strip().upper() != "VIGUEUR":
                continue
            version_id = str(article.version_id or article.cid).strip().upper()
            aliases = {str(alias).strip().upper() for alias in (*article.alias_ids, article.cid, version_id) if alias}
            if requested is not None and not (aliases & requested):
                continue
            # La bonne version sous une ancienne clé ne suffit pas : il faut
            # matérialiser le CID officiel avant de supprimer son alias.
            if version_id not in materialized_by_uid.get(str(article.cid).strip().upper(), set()):
                live_candidates[version_id] = article

    detected_missing_toc_versions = tuple(sorted(live_candidates))
    materialized_live_versions: list[str] = []
    materialized_live_uids: set[str] = set()
    failed_live_versions: list[str] = list(requested_resolution_failures)
    materialization_failures: dict[str, str] = dict(requested_resolution_failures)
    live_object_storage: dict[str, str] | None = None
    # Le job CLI fournit toujours le matérialiseur. Le paramètre reste optionnel
    # pour les appels de fonctions pures/tests et pour préserver la compatibilité
    # des intégrateurs internes : sans lui, le plan expose simplement le pending.
    if live_materializer is not None:
        for version_id, expected_article in sorted(live_candidates.items()):
            failure_uid = str(expected_article.cid).strip().upper()
            try:
                response = prefetched_live_responses.get(version_id) or piste.get_article(version_id)
                canonical = canonical_article_from_response(expected_article, response, as_of_millis=date_millis)
                failure_uid = canonical.cid
                if requested is not None:
                    canonical_aliases = {str(alias).strip().upper() for alias in (*canonical.alias_ids, canonical.cid, canonical.version_id) if alias}
                    if canonical_aliases & requested:
                        requested.update(canonical_aliases)
                # L'identité getArticle est déjà validée et doit participer au
                # plan même si une projection bronze/silver/gold échoue ensuite :
                # les aliases JORF/LEGI restent alors dans le même périmètre de
                # failure gating et de writeback.
                toc_by_text = replace_toc_article(toc_by_text, canonical)
                if not dry_run:
                    bundle = live_materializer.materialize(expected_article, response, as_of_millis=date_millis)
                    canonical = bundle.article

                    # Le lake chargé contient encore l'ancienne projection du
                    # même CID chronique. La remplacer en mémoire évite de livrer
                    # à Postgres les deux générations de sections/chunks et de
                    # gonfler nb_chunks (voire de conserver des chunks retirés).
                    canonical_uid = str(canonical.cid).strip().upper()
                    replaced_doc_ids = {
                        str(document.get("doc_id") or "")
                        for document in documents
                        if str(document.get("short_id") or "").strip().upper() == canonical_uid
                    }
                    documents[:] = [document for document in documents if str(document.get("short_id") or "").strip().upper() != canonical_uid]
                    sections[:] = [section for section in sections if str(section.get("doc_id") or "") not in replaced_doc_ids]
                    chunks[:] = [chunk for chunk in chunks if str(chunk.get("short_id") or chunk.get("cid") or "").strip().upper() != canonical_uid]
                    documents.append(bundle.document)
                    sections.extend(bundle.sections)
                    chunks.extend(bundle.chunks)
                    materialized_live_versions.append(canonical.version_id)
                    materialized_live_uids.add(canonical_uid)
            except Exception as exc:  # noqa: BLE001 — échec isolé par article, aucune cascade de son texte
                failed_live_versions.append(version_id)
                materialization_failures[failure_uid] = str(exc)
                print(f"[warn] matérialisation PISTE de {version_id} en échec: {exc}")
        if materialized_live_versions and not dry_run:
            # L'artefact doit être durable avant toute mutation Postgres : le job
            # est stateless et le prochain cron doit pouvoir le rejouer.
            live_object_storage = live_materializer.sync()

    silver_checksums = {
        str(document.get("short_id") or "").strip().upper(): str(document.get("checksum") or "") for document in documents if document.get("short_id")
    }
    silver_version_ids, verified_version_cids = silver_version_index(documents)
    corpus = writer.list_legifrance_corpus(source)
    # max_auto_stale : None = défaut du module ; 0 = garde désactivé (migration délibérée).
    effective_max_stale = DEFAULT_MAX_AUTO_STALE if max_auto_stale is None else (max_auto_stale if max_auto_stale > 0 else None)

    # Ownership vérifiable (revue #307 ter) : sonde GARDE LEVÉ (sinon les stale
    # rétrogradés pollueraient la liste) pour isoler les articles corpus hors
    # de toutes les TOCs (anciennes versions non listées), puis résolution un à
    # un via PISTE getArticle → texte parent. Parent suivi et non ambigu =
    # attribuable (stale autoritaire scopé) ; sinon, ou en cas d'erreur :
    # flagged (fail-closed). Jamais d'attribution par titre (non unique).
    probe = build_legifrance_plan(
        selection,
        toc_by_text,
        silver_checksums,
        corpus,
        requested=requested,
        max_auto_stale=None,
        silver_version_ids=silver_version_ids,
    )
    unresolved = sorted(probe.plan.flagged_removals)
    extra_attributions: dict[str, str] = {}
    # Chronique de remplacement (article.cid) d'une ancienne version hors TOC :
    # permet à la réconciliation de reconnaître la migration d'identité et de
    # l'exclure du garde anti-purge (P2 bis revue #317).
    extra_chroniques: dict[str, str] = {}
    if unresolved:
        if len(unresolved) > _RESOLVE_OWNERSHIP_CAP:
            print(
                f"[warn] {len(unresolved)} articles hors TOC (> cap {_RESOLVE_OWNERSHIP_CAP}) : "
                f"seuls les {_RESOLVE_OWNERSHIP_CAP} premiers sont résolus via PISTE, le reste reste flagged."
            )
        followed_uids = set(probe.followed_record_ids)
        for uid in unresolved[:_RESOLVE_OWNERSHIP_CAP]:
            try:
                payload = piste.get_article(uid)
            except Exception as exc:  # noqa: BLE001 — fail-closed : l'article reste flagged
                print(f"[warn] résolution PISTE de {uid} en échec (reste flagged): {exc}")
                continue
            parents = {parent for parent in _article_parent_text_uids(payload) if parent in followed_uids}
            if len(parents) != 1:
                continue
            owner = next(iter(parents))
            extra_attributions[uid] = owner
            # article.cid = chronique de remplacement. On ne l'apparie QUE si elle
            # appartient bien à la TOC du texte suivi propriétaire (validation).
            article_cid = str((payload.get("article") or payload or {}).get("cid") or "").strip().upper()
            owner_toc_cids = {str(article.cid).strip().upper() for article in toc_by_text.get(owner, ())}
            if article_cid and article_cid in owner_toc_cids:
                extra_chroniques[uid] = article_cid

    lf_plan = build_legifrance_plan(
        selection,
        toc_by_text,
        silver_checksums,
        corpus,
        requested=requested,
        max_auto_stale=effective_max_stale,
        extra_attributions=extra_attributions or None,
        extra_chroniques=extra_chroniques or None,
        silver_version_ids=silver_version_ids,
        force_ingest=materialized_live_uids,
        verified_version_cids=verified_version_cids,
    )
    plan = lf_plan.plan

    summary: dict[str, Any] = {
        "status": "ok",
        "mode": "delta",
        "dry_run": dry_run,
        "source": source,
        "manifest_rows": len(selection.rows),
        "corpus_documents": len(corpus),
        "plan": plan_summary(lf_plan, detected_missing_toc_versions=detected_missing_toc_versions),
        "live_materialization": {
            "detected": len(detected_missing_toc_versions),
            "materialized": len(materialized_live_versions),
            "failed": len(materialization_failures),
            "versions": sorted(materialized_live_versions),
            "failed_versions": sorted(failed_live_versions),
            "object_storage": live_object_storage,
        },
    }
    if dry_run:
        summary["applied"] = {"ingested": 0, "skipped": 0, "deleted": 0, "failed": 0}
        if materialization_failures:
            summary["status"] = "partial"
            summary["failed"] = materialization_failures
        return summary

    bundles = _group_artifacts_by_uid(documents, sections, chunks)

    writebacks: list[tuple[int, dict[str, Any]]] = []

    # Migration d'identité version→chronique (fix swap #307). Un article
    # recodifié arrive sous son cid CHRONIQUE (to_ingest) avec un contenu
    # BYTE-IDENTIQUE à son ancienne version encore en base (auto_removals/stale) :
    # même (source, checksum). La contrainte uq_rag_documents_source_checksum
    # interdit alors d'INSÉRER la chronique tant que le jumeau version occupe la
    # clé — l'ingest échoue en boucle et la suppression du stale reste différée
    # (deadlock du swap). On supprime donc le jumeau stale JUSTE AVANT d'insérer
    # sa chronique (out-avant-in ciblé, même run). Le re-embedding est assumé
    # (backfill séparé), conformément au design v2. Ambiguïté (≥2 stale au même
    # checksum) = on ne devine pas : pas de migration, la collision remonte en
    # échec (fail-closed).
    removal_reasons = {removal.uid: removal.reason for removal in plan.removals}
    stale_twin_by_checksum: dict[str, str] = {}
    ambiguous_checksums: set[str] = set()
    for stale_uid in plan.auto_removals:
        if removal_reasons.get(stale_uid) != "stale":
            continue
        csum = str((corpus.get(stale_uid) or {}).get("checksum") or "")
        if not csum:
            continue
        existing = stale_twin_by_checksum.get(csum)
        if existing is not None and existing != stale_uid:
            ambiguous_checksums.add(csum)
        else:
            stale_twin_by_checksum[csum] = stale_uid
    migrated_out: set[str] = set()
    identity_cascade = {"chunks": 0, "sections": 0, "documents": 0}

    ingested: list[str] = []
    ingested_chunks: dict[str, int] = {}
    failures: dict[str, str] = dict(materialization_failures)
    for uid in plan.to_ingest:
        bundle = bundles.get(uid)
        if bundle is None:
            failures[uid] = "artefact silver/gold absent du lake"
            continue
        has_legacy_chunks = any("legacy" in (chunk.get("_targets") or ["legacy", "modern"]) for chunk in bundle["chunks"])
        missing_parts = ["sections"] if not bundle["sections"] else []
        if not has_legacy_chunks:
            missing_parts.append("chunks legacy")
        if missing_parts:
            failures[uid] = f"artefact silver/gold incomplet: {', '.join(missing_parts)} absent(s)"
            continue
        try:
            csum = str(silver_checksums.get(uid) or "")
            twin = stale_twin_by_checksum.get(csum) if csum and csum not in ambiguous_checksums else None
            if twin is not None and (twin == uid or twin in migrated_out):
                twin = None
            # Migration d'identité ATOMIQUE : le jumeau version bloquerait l'INSERT
            # sur (source, checksum) ; on le cascade DANS LA MÊME TRANSACTION que
            # l'ingest de la chronique. Si l'INSERT échoue, le rollback restaure le
            # jumeau (jamais de trou) et migrated_out n'est PAS peuplé.
            counts = writer.ingest_article_bundle(
                bundle["document"],
                bundle["sections"],
                bundle["chunks"],
                cascade_cids=[twin] if twin else None,
                cascade_source=source,
            )
            nb_chunks = int(counts.get("chunks") or 0)
            if nb_chunks <= 0:
                raise RuntimeError(f"bundle {uid} ingéré sans aucun chunk legacy")
            ingested.append(uid)
            ingested_chunks[uid] = nb_chunks
            if twin is not None:
                migrated_out.add(twin)
                mig = counts.get("migrated") or {}
                for key in identity_cascade:
                    identity_cascade[key] += int(mig.get(key) or 0)
        except Exception as exc:  # noqa: BLE001 — erreur par article, le run continue
            failures[uid] = str(exc)

    skipped = list(plan.unchanged)

    # Suppressions différées (revue #307) : ne jamais cascader un stale si des
    # remplacements attendus sont absents/en échec — le swap doit rester
    # in-avant-out dans le même run. Scopé PAR texte suivi (revue v2) : l'échec
    # d'un article du texte A ne gèle pas indéfiniment la cascade du texte B.
    # Les jumeaux déjà cascadés par la migration d'identité (out-avant-in) sont
    # retirés des suppressions restantes : leur remplaçant chronique est ingéré.
    planned_removals = [uid for uid in plan.auto_removals if uid not in migrated_out]
    unsafe_uids = set(failures) | set(lf_plan.pending)
    unsafe_texts = {text_uid for text_uid, arts in lf_plan.followed_articles.items() if unsafe_uids & arts}

    def _stale_deferred(uid: str) -> bool:
        if removal_reasons.get(uid) != "stale":
            return False
        owners = [text_uid for text_uid, arts in lf_plan.followed_articles.items() if uid in arts]
        if not owners:
            # Stale autoritaire sans texte propriétaire : ne devrait pas exister
            # (inattribuable = flagged) — par sûreté, différer si quoi que ce
            # soit est instable.
            return bool(unsafe_uids)
        return any(text_uid in unsafe_texts for text_uid in owners)

    deferred_removals = [uid for uid in planned_removals if _stale_deferred(uid)]
    deferred_removal_set = set(deferred_removals)
    removals = [uid for uid in planned_removals if uid not in deferred_removal_set]
    if deferred_removals:
        print(
            f"[warn] {len(deferred_removals)} suppressions stale différées: "
            "des remplacements attendus sont absents ou en échec dans le même périmètre."
        )
    cascade: dict[str, int] = {"chunks": 0, "sections": 0, "documents": 0}
    # Les cascades de la migration d'identité (jumeaux stale retirés avant leur
    # remplaçant) comptent dans le total supprimé.
    for key in cascade:
        cascade[key] += int(identity_cascade.get(key) or 0)
    if removals:
        counts = writer.delete_articles_cascade(removals, source=source)
        for key in cascade:
            cascade[key] += int(counts.get(key) or 0)

    # Writeback AGRÉGÉ par texte suivi : 1 ligne Grist ↔ les articles de sa TOC.
    rows_by_uid = {row.uid: row for row in selection.followed_rows}
    removal_set = set(removals)
    for text_uid, record_id in lf_plan.followed_record_ids.items():
        if not writeback_enabled:
            continue
        row = rows_by_uid.get(text_uid)
        if row is None or row.limbo:
            continue
        arts = lf_plan.followed_articles.get(text_uid, frozenset())
        art_failed = sorted(uid for uid in failures if uid in arts)
        if requested is not None:
            # Un plan --uid ne voit qu'un sous-ensemble du texte: il ne peut pas
            # recalculer honnêtement nb_chunks/statut_reel/ingere_{env} agrégés.
            # On ne remonte qu'une éventuelle erreur canonique.
            if art_failed:
                fields = build_writeback_fields(
                    statut=STATUT_ERREUR,
                    erreur=f"{len(art_failed)} articles en échec (ex: {', '.join(art_failed[:5])})",
                    env=target_env,
                )
                if fields:
                    writebacks.append((record_id, fields))
            continue

        post_apply_chunks = {
            uid: int(corpus.get(uid, {}).get("nb_chunks") or 0) for uid in arts if int(corpus.get(uid, {}).get("nb_chunks") or 0) > 0
        }
        for uid, count in ingested_chunks.items():
            if uid in arts and count > 0:
                post_apply_chunks[uid] = count
        # Retirer les supprimés ET les jumeaux version migrés (leur count est
        # remplacé par celui de la chronique ingérée — sinon double comptage).
        for uid in removal_set | migrated_out:
            post_apply_chunks.pop(uid, None)
        present = bool(post_apply_chunks)
        nb_chunks_total = sum(post_apply_chunks.values())

        if row.abrogated:
            statut = STATUT_SUPPRIME
            erreur = ""
            already_terminal = str(row.fields.get("statut") or "").strip().lower() == STATUT_SUPPRIME
            touched = bool(art_failed) or any(uid in arts for uid in removal_set) or any(uid in arts for uid in ingested)
            if already_terminal and not touched and not present:
                # Acquittement déjà fait et rien n'a bougé : ne pas bumper
                # derniere_ingestion chaque nuit (idempotence, cf. E2.3-a).
                continue
        elif art_failed:
            statut = STATUT_ERREUR
            erreur = f"{len(art_failed)} articles en échec (ex: {', '.join(art_failed[:5])})"
        else:
            statut = STATUT_INGERE
            erreur = ""
        writebacks.append(
            (
                record_id,
                build_writeback_fields(
                    statut=statut,
                    statut_reel=STATUT_REEL_INGERE if present else STATUT_REEL_NON_TROUVE,
                    nb_chunks=nb_chunks_total,
                    erreur=erreur,
                    env=target_env,
                    corpus_present=present,
                ),
            )
        )

    writeback_fiches(grist, writebacks, table_id=grist_table_id)

    summary["applied"] = {
        "ingested": len(ingested),
        "skipped": len(skipped),
        "deleted": len(removals) + len(migrated_out),
        "identity_migrations": len(migrated_out),
        "failed": len(failures),
    }
    summary["ingested"] = sorted(ingested)
    summary["deleted"] = sorted(removals)
    summary["identity_migrations"] = sorted(migrated_out)
    summary["deferred_removals"] = sorted(deferred_removals)
    summary["failed"] = failures
    summary["cascade"] = cascade
    if failures:
        summary["status"] = "partial"
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=("Job d'ingestion Légifrance: relit les artefacts silver/gold et applique les UPSERTs en base."))
    parser.add_argument(
        "--lake-root",
        default="data/lake/legifrance",
        help="Racine locale des artefacts bronze/silver/gold.",
    )
    parser.add_argument(
        "--article-config",
        default="config/legifrance_articles.json",
        help="JSON listant les articles à ingérer.",
    )
    parser.add_argument(
        "--article-number",
        dest="article_numbers",
        action="append",
        help="Article à ingérer, ex: R.331-7. Peut être répété.",
    )
    parser.add_argument(
        "--reference-csv",
        help="Export CSV de référence rag_chunks_dgafp pour charger les artefacts générés en mode migration.",
    )
    parser.add_argument(
        "--load-all-artifacts",
        action="store_true",
        help="Ignore la résolution par short_id et ingère tous les artefacts présents dans le lake root.",
    )
    parser.add_argument(
        "--target-env",
        choices=["staging", "prod"],
        default="prod",
        help=(
            "Environnement cible : préfixe Object Storage (si --from-object-storage) et routage du "
            "writeback Grist en mode --delta (prod = statut canonique + ingere_prod ; staging = ingere_staging seul)."
        ),
    )
    parser.add_argument(
        "--delta",
        action="store_true",
        help=(
            "Ingestion delta-aware (socle #288, modèle texte-suivi v2) : chaque ligne Grist Légifrance = un texte "
            "suivi dont les articles sont dérivés de sa TOC PISTE (tableMatieres/lawDecree, identité = cid chronique). "
            "Ne (ré)ingère que le new/changed, cascade les abrogés/retirés/stale ATTRIBUABLES, writeback Grist agrégé "
            "par texte. Sans ce flag : upsert-all (compat)."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Calcule et imprime le plan de réconciliation delta sans aucune écriture (Postgres ni Grist). Implique --delta.",
    )
    parser.add_argument(
        "--uid",
        dest="uids",
        action="append",
        help="Mode delta : restreint la réconciliation à cet uid (CID chronique LEGIARTI). Peut être répété.",
    )
    parser.add_argument(
        "--skip-grist-writeback",
        action="store_true",
        help="Mode delta : n'écrit pas le statut d'ingestion en retour dans Grist.",
    )
    parser.add_argument(
        "--grist-table-id",
        default=None,
        help="Table Grist du référentiel (défaut : variable d'environnement GRIST_TABLE_ID).",
    )
    parser.add_argument(
        "--max-auto-stale",
        type=int,
        default=None,
        help=(
            "Mode delta : au-delà de ce nombre de documents stale, la suppression auto est refusée et les stale "
            "basculent en flagged (revue opérateur). Défaut : 50. 0 = désactive le garde (nettoyage délibéré)."
        ),
    )
    parser.add_argument(
        "--schema",
        default="public",
        help="Schéma Postgres cible.",
    )
    parser.add_argument(
        "--dsn-env",
        default="SCW_POSTGRES_DSN",
        help="Variable d'environnement DSN utilisée par ce job d'ingestion.",
    )
    parser.add_argument(
        "--dsn",
        help="DSN Postgres cible. Prioritaire sur --dsn-env.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=1000,
        help="Taille des lots UPSERT.",
    )
    parser.add_argument(
        "--from-object-storage",
        action="store_true",
        help="Télécharge silver/gold depuis les buckets Scaleway avant ingestion.",
    )
    parser.add_argument(
        "--skip-documents",
        action="store_true",
        help="N'ingère pas rag_documents.",
    )
    parser.add_argument(
        "--skip-sections",
        action="store_true",
        help="N'ingère pas rag_sections.",
    )
    parser.add_argument(
        "--skip-chunks",
        action="store_true",
        help="N'ingère ni rag_chunks_dgafp ni rag_chunks_legifrance.",
    )
    parser.add_argument(
        "--legacy-table-name",
        default="rag_chunks_dgafp",
        help="Table legacy cible des chunks.",
    )
    parser.add_argument(
        "--modern-table-name",
        default="rag_chunks_legifrance",
        help="Table canonique cible des chunks.",
    )
    return parser


def main() -> int:
    from assistant_rh_data_engineering.legifrance.db import LegifranceDbWriter
    from assistant_rh_data_engineering.utils.object_storage import (
        ObjectStorageConfig,
        ScalewayObjectStorageSync,
    )

    load_dotenv(REPO_ROOT / ".env")
    args = build_parser().parse_args()
    delta = args.delta or args.dry_run
    if delta and (args.skip_documents or args.skip_sections or args.skip_chunks):
        raise SystemExit("--skip-documents/--skip-sections/--skip-chunks incompatibles avec --delta (le delta ré-ingère des bundles complets).")

    article_config_path = REPO_ROOT / args.article_config
    article_config = load_article_config(article_config_path)
    reference_csv = args.reference_csv or article_config.get("reference_csv_path")
    # En delta, le manifest vient de Grist+PISTE : on charge tout le lake
    # (tolérant), jamais la sélection config.
    load_all_artifacts = bool(delta or args.load_all_artifacts or article_config.get("legacy_texts_path"))
    raw_numbers = list(article_config.get("article_numbers", [])) + list(args.article_numbers or [])
    if reference_csv:
        reference_csv_path = (REPO_ROOT / reference_csv).resolve() if not Path(reference_csv).is_absolute() else Path(reference_csv)
        short_ids = resolve_short_ids_from_reference_csv(reference_csv_path)
    else:
        reference_csv_path = None
        short_ids = resolve_short_ids(raw_numbers)
    if not short_ids and not load_all_artifacts:
        raise SystemExit("Aucun article à ingérer.")

    lake_root = REPO_ROOT / args.lake_root
    syncer = None
    if args.from_object_storage:
        syncer = ScalewayObjectStorageSync(ObjectStorageConfig.from_env())
        syncer.download_medallion_root(
            lake_root,
            args.target_env,
            source_name="legifrance",
            include_layers=("silver", "gold"),
        )

    documents, sections, chunks = load_artifacts(
        lake_root,
        None if load_all_artifacts else short_ids,
    )
    chunks = dedupe_chunk_ids(chunks)
    dsn = args.dsn or os.getenv(args.dsn_env)
    if not dsn:
        raise SystemExit(f"Aucun DSN trouvé pour l'ingestion. Passe --dsn ou définis {args.dsn_env}.")
    writer = LegifranceDbWriter(
        schema=args.schema,
        dsn=dsn,
        legacy_table_name=args.legacy_table_name,
        modern_table_name=args.modern_table_name,
    )

    if delta:
        from assistant_rh_data_engineering.legifrance import LegifrancePipeline, LegifrancePipelineConfig
        from assistant_rh_data_engineering.legifrance.config import LakePaths
        from assistant_rh_data_engineering.legifrance.live import LegifranceLiveMaterializer
        from assistant_rh_data_engineering.legifrance.piste import PisteClient, PisteError
        from assistant_rh_data_engineering.utils.grist import GristClient, GristError

        try:
            grist = GristClient()
            piste = PisteClient()
            if args.dry_run:
                # Sentinelle read-only : active la résolution getArticle sans
                # construire de repositories ni écrire un seul artefact.
                live_materializer: Any = object()
            else:
                live_config = LegifrancePipelineConfig(paths=LakePaths(root_dir=lake_root))
                live_config.embeddings.enable_m3 = False
                live_config.embeddings.enable_bge_scaleway = False
                live_config.gold.export_parquet = False
                live_config.gold.export_npy = False
                live_materializer = LegifranceLiveMaterializer(
                    LegifrancePipeline(live_config),
                    object_storage=syncer,
                    target_env=args.target_env,
                )
            summary = ingest_delta(
                writer,
                grist,
                piste,
                documents,
                sections,
                chunks,
                source="legifrance",
                # Un run ciblé --uid ne réconcilie/supprime QUE le sous-ensemble
                # demandé ; un run complet voit tout le corpus.
                requested=({str(uid).strip().upper() for uid in args.uids} if args.uids else None),
                dry_run=args.dry_run,
                writeback_enabled=not (args.dry_run or args.skip_grist_writeback),
                grist_table_id=args.grist_table_id,
                target_env=args.target_env,
                max_auto_stale=args.max_auto_stale,
                live_materializer=live_materializer,
            )
        except (GristError, PisteError) as exc:
            # Config/fetch/contrat Grist ou PISTE en échec : message opérateur
            # propre, aucun plan destructif n'a été appliqué.
            raise SystemExit(f"Échec Grist/PISTE en mode --delta (aucune écriture corpus): {exc}") from exc
        summary["schema"] = args.schema
        summary["target_env"] = args.target_env
        summary["lake_root"] = str(lake_root)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 1 if summary.get("failed") else 0

    ingested = {"documents": 0, "sections": 0, "legacy_chunks": 0, "modern_chunks": 0}
    if not args.skip_documents:
        for batch in chunked(documents, args.batch_size):
            ingested["documents"] += writer.upsert_documents(batch)
    if not args.skip_sections:
        for batch in chunked(sections, args.batch_size):
            ingested["sections"] += writer.upsert_sections(batch)
    if not args.skip_chunks:
        for batch in chunked(chunks, args.batch_size):
            ingested["legacy_chunks"] += writer.upsert_legacy_chunks(batch)
            ingested["modern_chunks"] += writer.upsert_modern_chunks(batch)

    print(
        json.dumps(
            {
                "status": "ok",
                "schema": args.schema,
                "dsn_env": args.dsn_env,
                "target_env": args.target_env,
                "lake_root": str(lake_root),
                "short_ids": short_ids,
                "reference_csv_path": str(reference_csv_path) if reference_csv_path else None,
                "legacy_table_name": args.legacy_table_name,
                "modern_table_name": args.modern_table_name,
                "loaded": {
                    "documents": len(documents),
                    "sections": len(sections),
                    "chunks": len(chunks),
                },
                "ingested": ingested,
                "from_object_storage": args.from_object_storage,
                "load_all_artifacts": load_all_artifacts,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
