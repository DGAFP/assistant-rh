"""Executable differential conformance with synthetic inputs, not M0b replay."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Mapping
from dataclasses import asdict, fields, is_dataclass, replace
from unittest.mock import Mock

import pytest
from assistant_rh_api.core.errors import DatabaseConflict, DatabaseFailure, DatabaseUnavailable, InferenceFailure
from assistant_rh_api.core.models.context import AggregatedSection
from assistant_rh_api.core.models.inference import Attempt, RankedDocument, Reranking
from assistant_rh_api.core.models.rag_configuration import ContextBuildConfig, ContextMode, SectionAggregationConfig
from assistant_rh_api.core.models.retrieval import Document, LegalReference, RetrievedChunk, Section
from assistant_rh_api.core.pipeline.steps.aggregation import SectionAggregator
from assistant_rh_api.core.pipeline.steps.context_builder import ContextBuilder
from assistant_rh_api.core.pipeline.steps.context_formatting import format_for_prompt
from assistant_rh_api.core.sources import final_sources
from assistant_rh_rag_pipeline import config as legacy_config
from assistant_rh_rag_pipeline import models as legacy_models
from assistant_rh_rag_pipeline.context_builder import ContextBuilder as LegacyBuilder
from assistant_rh_rag_pipeline.section_aggregator import SectionAggregator as LegacyAggregator

pytestmark = pytest.mark.anyio


def plain(value):
    if is_dataclass(value):
        return {field.name: plain(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value


class Content:
    def __init__(self, section_rows=(), document_rows=(), references=()):
        self.section_rows = section_rows
        self.document_rows = document_rows
        self.reference_rows = references
        self.calls = []

    async def sections(self, ids, *, ministry=None):
        self.calls.append(("sections", ids))
        await asyncio.sleep(0)
        return tuple(row for row in self.section_rows if row.section_id in ids)

    async def documents(self, ids, *, ministry=None):
        self.calls.append(("documents", ids))
        await asyncio.sleep(0)
        return tuple(row for row in self.document_rows if row.doc_id in ids)

    async def references(self, numbers):
        self.calls.append(("references", numbers))
        await asyncio.sleep(0)
        return tuple(row for row in self.reference_rows if row.number in numbers)

    async def find(self, numbers, *, identifiers=(), cids=()):
        self.calls.append(("articles", numbers))
        await asyncio.sleep(0)
        return tuple(
            row for row in self.reference_rows
            if row.number in numbers or row.url.rstrip("/").rsplit("/", 1)[-1] in identifiers or row.cid in cids
        )

    async def chunks(self, source, ids):
        raise AssertionError("C4 consumes retrieved chunks, never searches again")


class Reranker:
    def __init__(self, fallback=False):
        self.calls = []
        self.fallback = fallback

    async def rerank(self, query, documents, *, top_k=None):
        self.calls.append((query, documents, top_k))
        await asyncio.sleep(0)
        rows = self.rank(documents, top_k=top_k)
        return Reranking(tuple(RankedDocument(*row) for row in rows), (), self.fallback)

    def rank(self, documents, *, top_k=None):
        if self.fallback:
            return [(i, 1 - i * 0.001) for i in range(len(documents))][:top_k]
        return sorted(((i, (i % 3) / 2) for i in range(len(documents))), key=lambda row: (-row[1], row[0]))[:top_k]


def document_row(doc):
    return {
        "doc_id": doc.doc_id,
        "title": doc.title,
        "source_url": doc.url,
        "publisher": doc.publisher,
        "doc_markdown": doc.markdown,
        "token_count": doc.token_count,
    }


def section_row(section):
    doc = section.document
    return {
        "section_id": section.section_id,
        "heading": section.heading,
        "section_markdown": section.markdown,
        "heading_path": section.heading_path,
        "references_juridiques": plain(section.legal_references),
        "doc_id": section.doc_id,
        "doc_short_id": doc.short_id if doc else None,
        "doc_title": doc.title if doc else None,
        "doc_url": doc.url if doc else None,
        "doc_publisher": doc.publisher if doc else None,
        "doc_token_count": doc.token_count if doc else None,
        "doc_date": doc.updated_date if doc else None,
    }


def corpus():
    doc = Document("doc-a", "short-a", "Guide congés", "https://example.org/guide", "MATTE", "Document intégral " * 30, 120, "2026-01-01")
    sections = (
        Section("s-a", doc.doc_id, "Congés", "Guide > Congés", "Contenu complet " * 150, ({"number": "L1", "label": "Article"},), doc),
        Section("s-b", doc.doc_id, "Renouvellement", "Guide > Contrat", "Section B " * 10, ({"number": "L2"},), doc),
        Section("orphan", "missing-doc", "Orpheline", "", "Section sans document", None, None),
    )
    legal = {"cid": "CID", "number": "L1", "full_title": "Code", "title": "Article", "category": "CODE", "url": "https://example.org/CID"}
    chunks = (
        RetrievedChunk("c-a", "Extrait court", 0.8, "MATTE", {}, "s-a", "albert"),
        RetrievedChunk("c-b", "Extrait B", 0.8, "MATTE", {}, "s-b", "albert"),
        RetrievedChunk("c-a2", "Second extrait", 0.6, "MATTE", {}, "s-a", "albert"),
        RetrievedChunk("CID_0", "Texte authentique", 0.7, "DGAFP", legal, None, "albert"),
        RetrievedChunk("CID_r2s", "Texte authentique", 0.7, "DGAFP", legal, None, "albert"),
        RetrievedChunk("CID_1", "Deuxième partie", 0.7, "DGAFP", legal, None, "albert"),
        RetrievedChunk("CID_r2s", "Autre source", 0.7, "DGAFP (Scaleway)", legal, None, "bge_scaleway"),
        RetrievedChunk(
            "missing",
            "Fallback chunk",
            0.7,
            "Service-Public",
            {"source_document_id": "short-sp", "doc_title": "Fiche", "doc_url": "https://example.org/sp"},
            "missing-section",
            "albert",
        ),
        RetrievedChunk("orphan-c", "Extrait orphelin", 0.1, "MATTE", {}, "orphan", "albert"),
    )
    return chunks, Content(sections, (doc,), (LegalReference("L1", "CID", "https://example.org/CID", "Code"),))


@pytest.mark.parametrize(
    "enabled,query,input_k,top_k,fallback",
    [
        (False, "question", 20, 20, False),
        (True, None, 20, 20, False),
        (True, "question", 2, 3, False),
        (True, "question", 20, 4, False),
        (True, "question", 20, 20, True),
    ],
)
async def test_aggregation_matches_retained_runtime(enabled, query, input_k, top_k, fallback):
    chunks, store = corpus()
    before = plain(chunks)
    config = SectionAggregationConfig(enable_section_reranker=enabled, rerank_input_k=input_k, section_rerank_top_k=top_k)
    reranker = Reranker(fallback)
    legacy = LegacyAggregator(legacy_config.SectionAggregationConfig(**asdict(config)), dsn="unused")
    legacy._fetch_sections = Mock(return_value={row.section_id: section_row(row) for row in store.section_rows})
    legacy._reranker = Mock()
    legacy._reranker.rerank.side_effect = lambda query, texts, top_k: reranker.rank(texts, top_k=top_k)
    expected = legacy.aggregate_with_diagnostics([legacy_models.RetrievedChunk(**plain(c)) for c in chunks], query)
    actual = await SectionAggregator(config, store, reranker).aggregate_with_diagnostics(chunks, query)
    assert plain(actual.sections) == plain(expected.sections)
    for name in plain(expected.diagnostics):
        assert plain(getattr(actual.diagnostics, name)) == plain(getattr(expected.diagnostics, name))
    assert actual.diagnostics.reranker_fallback == fallback
    assert plain(chunks) == before
    assert store.calls == [("sections", ("s-a", "s-b", "missing-section", "orphan"))]
    if reranker.calls:
        assert list(reranker.calls[0][1]) == legacy._reranker.rerank.call_args.args[1]
        assert len(reranker.calls[0][1]) <= max(input_k, top_k)


@pytest.mark.parametrize("mode", [ContextMode.STANDARD, ContextMode.WIDE])
@pytest.mark.parametrize(
    "case", ["full", "budget", "missing", "empty-document", "zero-tokens", "unknown-tokens", "ties", "triangulation", "refs-cap", "no-refs-budget"]
)
async def test_context_matches_retained_runtime(mode, case):
    chunks, store = corpus()
    sections = list(await SectionAggregator(SectionAggregationConfig(enable_section_reranker=False), store, Reranker()).aggregate(chunks))
    kwargs = {"context_mode": mode}
    if case == "budget":
        kwargs.update(token_budget=4, token_budget_wide=5, triangulation_sections=0)
    if case == "missing":
        store.document_rows = ()
    if case == "empty-document":
        store.document_rows = (replace(store.document_rows[0], markdown=""),)
    if case == "zero-tokens":
        store.document_rows = (replace(store.document_rows[0], token_count=0),)
    if case == "unknown-tokens":
        sections = [replace(s, metadata={**s.metadata, "doc_token_count": 0}) for s in sections]
    if case == "ties":
        sections = [replace(s, score=0.5) for s in sections]
    if case == "triangulation":
        kwargs.update(max_sections=1, max_sections_wide=1, max_full_docs=0, max_full_docs_wide=0, token_budget=10, token_budget_wide=10)
    if case == "refs-cap":
        kwargs.update(legal_refs_budget=1, legal_refs_budget_wide=1)
    if case == "no-refs-budget":
        kwargs.update(legal_refs_budget=0, legal_refs_budget_wide=0)
    config = ContextBuildConfig(**kwargs)
    values = asdict(config)
    values["context_mode"] = legacy_config.ContextMode(mode.value)
    legacy = LegacyBuilder(legacy_config.ContextBuildConfig(**values), dsn="unused")
    docs = {row.doc_id: document_row(row) for row in store.document_rows}
    refs = {row.number: {"cid": row.cid, "url": row.url, "title": row.title} for row in store.reference_rows if row.cid}
    legacy._load_full_document = Mock(side_effect=lambda doc_id: copy.deepcopy(docs.get(doc_id)))
    legacy._resolve_cids = Mock(side_effect=lambda numbers: {n: copy.deepcopy(refs[n]) for n in numbers if n in refs})
    legacy_sections = [
        legacy_models.AggregatedSection(
            **{
                **plain(s),
                "chunks": [legacy_models.RetrievedChunk(**plain(c)) for c in s.chunks],
            }
        )
        for s in sections
    ]
    before = plain(sections)
    expected = legacy.build(legacy_sections)
    actual = await ContextBuilder(config, store).build(sections)
    assert plain(actual.items) == plain(expected)
    assert plain(actual.resolved_refs) == legacy.last_resolved_refs
    assert format_for_prompt(actual.items) == legacy.format_for_prompt(expected)
    assert actual.diagnostics.tokens_used == sum(item.token_estimate for item in actual.items)
    assert plain(sections) == before
    assert [call[1][0] for call in store.calls if call[0] == "documents"] == [call.args[0] for call in legacy._load_full_document.call_args_list]


@pytest.mark.parametrize("refs", [[{"number": "L1"}], '[{"number":"L1"}]', "[broken json", {"code": "L1"}, [], None])
async def test_legal_reference_formats_and_metadata_immutability(refs):
    section = AggregatedSection(
        "s", "Section", "Texte", (), 0.5, publisher="MATTE", references_juridiques=refs, metadata={"doc_title": "Guide", "nested": {"values": [1]}}
    )
    _, store = corpus()
    legacy = LegacyBuilder(legacy_config.ContextBuildConfig(), dsn="unused")
    legacy._resolve_cids = Mock(return_value={"L1": {"cid": "CID", "url": "https://example.org/CID", "title": "Code"}})
    before = plain(section)
    expected = legacy.build([legacy_models.AggregatedSection(**plain(section))])
    actual = await ContextBuilder(ContextBuildConfig(), store).build((section,))
    assert plain(actual.items) == plain(expected)
    assert plain(section) == before
    with pytest.raises(TypeError):
        actual.items[0].metadata["nested"]["values"][0] = 2


@pytest.mark.parametrize("error_type", [DatabaseUnavailable, DatabaseConflict, DatabaseFailure])
@pytest.mark.parametrize("operation", ["sections", "documents", "references"])
async def test_content_failures_preserve_fallback_and_report_safe_code(error_type, operation):
    chunks, store = corpus()
    config = SectionAggregationConfig(enable_section_reranker=False)
    sections = await SectionAggregator(config, store, Reranker()).aggregate(chunks)

    async def fail(*args, **kwargs):
        raise error_type() from RuntimeError("sensitive-dsn-sentinel")

    setattr(store, operation, fail)
    if operation == "sections":
        actual = await SectionAggregator(config, store, Reranker()).aggregate_with_diagnostics(chunks)
        assert actual.diagnostics.store_errors == (error_type.code,)
        assert next(s for s in actual.sections if s.section_id == "s-a").markdown == chunks[0].text
    else:
        actual = await ContextBuilder(ContextBuildConfig(), store).build(sections)
        assert error_type.code in actual.diagnostics.store_errors
        if operation == "documents":
            assert not any(item.metadata.get("is_doc_entire") for item in actual.items)
        else:
            assert actual.resolved_refs == {}
    assert "sensitive-dsn-sentinel" not in repr(actual)


@pytest.mark.parametrize("error", [ValueError("bug"), asyncio.CancelledError()])
@pytest.mark.parametrize("operation", ["sections", "documents", "references", "rerank"])
async def test_bugs_and_cancellation_propagate(error, operation):
    chunks, store = corpus()
    reranker = Reranker()
    sections = await SectionAggregator(SectionAggregationConfig(enable_section_reranker=False), store, reranker).aggregate(chunks)

    async def fail(*args, **kwargs):
        raise error

    setattr(reranker if operation == "rerank" else store, operation, fail)
    with pytest.raises(type(error)):
        if operation in {"sections", "rerank"}:
            await SectionAggregator(SectionAggregationConfig(), store, reranker).aggregate(chunks, "question")
        else:
            await ContextBuilder(ContextBuildConfig(), store).build(sections)


async def test_rerank_failure_keeps_aggregate_scores_and_top_k():
    chunks, store = corpus()
    attempt = Attempt("albert", "rerank", "timeout")
    reranker = Reranker()

    async def fail(*args, **kwargs):
        raise InferenceFailure((attempt,))

    reranker.rerank = fail
    config = SectionAggregationConfig(section_rerank_top_k=2)
    expected = await SectionAggregator(replace(config, enable_section_reranker=False), store, reranker).aggregate(chunks)
    result = await SectionAggregator(config, store, reranker).aggregate_with_diagnostics(chunks, "question")
    assert result.sections == expected[:2]
    assert result.diagnostics.reranker_error == "inference_failure"
    assert result.diagnostics.reranker_attempts == (attempt,)
    assert all(row["rerank_score"] is None for row in result.diagnostics.chunks_after_rerank)


async def test_concurrent_builds_and_empty_call_do_not_share_references():
    store = Content(references=(LegalReference("A", "CID-A", "url-a", "A"), LegalReference("B", "CID-B", "url-b", "B")))
    builder = ContextBuilder(ContextBuildConfig(), store)
    sections = [AggregatedSection(name, name, name, (), 0.5, references_juridiques=({"number": name},)) for name in ("A", "B")]
    before = plain(sections)
    a, b = await asyncio.gather(builder.build((sections[0],)), builder.build((sections[1],)))
    assert set(a.resolved_refs) == {"A"}
    assert set(b.resolved_refs) == {"B"}
    empty = await builder.build(())
    assert empty.items == () and empty.resolved_refs == {}
    assert set(a.resolved_refs) == {"A"}
    assert plain(sections) == before


async def test_empty_aggregation_does_not_call_ports():
    store = Content()
    reranker = Reranker()
    result = await SectionAggregator(SectionAggregationConfig(), store, reranker).aggregate_with_diagnostics((), "question")
    assert result.sections == ()
    assert result.diagnostics.reranker_status == "skipped_no_chunks"
    assert store.calls == reranker.calls == []


async def test_primary_references_get_budget_before_higher_scored_triangulation():
    # Selector order can differ from score order. Only two items fit the cap;
    # diversity then adds a higher-scored secondary publisher outside the budget.
    sections = (
        AggregatedSection("top", "Top", "text", (), 1, publisher="DGAFP"),
        AggregatedSection("primary", "Primary", "text", (), 0.2, publisher="DGAFP", references_juridiques=({"number": "A"},)),
        AggregatedSection("tri", "Tri", "text", (), 0.8, publisher="MATTE", references_juridiques=({"number": "B"},)),
    )
    refs_budget = legacy_models.estimate_tokens(LegacyBuilder._format_references([{"number": "A"}]))
    config = ContextBuildConfig(max_sections=2, legal_refs_budget=refs_budget, token_budget=2)
    result = await ContextBuilder(config, Content()).build(sections)
    assert [item.section_id for item in result.items] == ["top", "tri", "primary"]
    assert result.items[1].metadata["is_triangulation"] is True
    assert "References juridiques" not in result.items[1].content
    assert "References juridiques" in result.items[2].content
    assert result.diagnostics.tokens_used > config.token_budget
    assert result.diagnostics.reference_tokens == refs_budget


@pytest.mark.parametrize(
    ("question", "markdown"),
    [
        ("Quel texte appliquer ?", "Selon les articles **L. 332‑2 et L. 332‑4 du CGFP**, voici la règle."),
        ("Quel texte appliquer ?", "Les articles L. 332‑2 et L. 332‑4 du CGFP prévoient cette règle."),
        ("Que prévoit l’article L.332-4 du code général de la fonction publique ?", "Voir le guide."),
    ],
)
async def test_cgfp_article_is_served_from_a_qualified_citation(question, markdown):
    cid = "LEGIARTI000000000004"
    url = "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000000000014"
    expected = LegalReference("L332-4", cid, url, "Code général de la fonction publique", "Texte officiel de l’article.")
    other = replace(expected, cid="LEGIARTI000000000005", title="Code du travail")
    store = Content(references=(expected, other))
    section = AggregatedSection("guide", "Guide", markdown, (), 0.5, publisher="MATTE", metadata={"doc_short_id": "guide"})

    result = await ContextBuilder(ContextBuildConfig(), store, article_store=store).build((section,), question=question)

    assert result.items[1].content == expected.text
    assert [source.doc_ref for source in final_sources(result.items)] == ["guide", url.rsplit("/", 1)[-1]]
    assert final_sources(result.items)[1].url == url
    assert result.diagnostics.reference_tokens == result.items[1].token_estimate


@pytest.mark.parametrize(
    ("markdown", "url_suffix", "duplicate", "refs_budget"),
    [
        ("Article L.332-4 du Code du travail.", "", False, 500),
        ("Selon l'article L.332-4.", "", False, 500),
        ("Article L.332-4 du CGFP.", "?signature=secret", False, 500),
        ("Article L.332-4 du CGFP.", "", True, 500),
        ("Article L.332-4 du CGFP.", "", False, 1),
    ],
)
async def test_cgfp_articles_require_an_unambiguous_public_reference_within_budget(markdown, url_suffix, duplicate, refs_budget):
    url = "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000000000004"
    ref = LegalReference("L332-4", "LEGIARTI000000000004", url + url_suffix, "Code général de la fonction publique", "Texte officiel de l’article.")
    references = (ref, replace(ref, cid="LEGIARTI000000000005", url=url.replace("004", "005"))) if duplicate else (ref,)
    section = AggregatedSection("guide", "Guide", markdown, (), 0.5)

    store = Content(references=references)
    result = await ContextBuilder(ContextBuildConfig(legal_refs_budget=refs_budget), store, article_store=store).build((section,))

    assert [item.content for item in result.items] == [markdown]


async def test_legal_citations_distinguish_texts_with_the_same_article_number():
    decree = LegalReference("4 bis", "LEGIARTI000000000083", "https://www.legifrance.gouv.fr/loda/article_lc/LEGIARTI000000000183",
                            "Décret n° 86-83 du 17 janvier 1986", "Article 4 bis du décret 86-83.")
    other_decree = replace(decree, cid="LEGIARTI000000000678", url=decree.url.replace("183", "678"), title="Décret n° 2024-678 du 4 juillet 2024")
    historical = replace(decree, cid="LEGIARTI000000000084", url=decree.url.replace("183", "184"), in_force=False)
    section = AggregatedSection(
        "guide", "Guide", "Article 4 bis du décret n°86‑83 et article 4 bis du décret n°2024-678.", (), 0.5,
        metadata={"doc_short_id": "guide"},
    )

    store = Content(references=(historical, other_decree, decree))
    result = await ContextBuilder(ContextBuildConfig(), store, article_store=store).build((section,))

    assert [source.doc_ref for source in final_sources(result.items)] == ["guide", decree.url.rsplit("/", 1)[-1], other_decree.url.rsplit("/", 1)[-1]]


async def test_legal_citation_uses_the_explicit_text_after_the_article():
    article = LegalReference("4", "LEGIARTI000000000010", "https://www.legifrance.gouv.fr/loda/article_lc/LEGIARTI000000000010",
                             "Décret n° 86-83", "Texte du premier décret.")
    other = replace(article, cid="LEGIARTI000000000020", url=article.url.replace("010", "020"), title="Décret n° 2024-678")
    markdown = "Décret n° 86-83 : 4 jours au maximum. Le décret n° 86-83 et l’article 4 du décret n° 2024-678 s’appliquent."
    section = AggregatedSection("guide", "Guide", markdown, (), 0.5, metadata={"doc_short_id": "guide"})

    store = Content(references=(article, other))
    result = await ContextBuilder(ContextBuildConfig(), store, article_store=store).build((section,))

    assert [source.doc_ref for source in final_sources(result.items)] == ["guide", other.cid]


@pytest.mark.parametrize("markdown", [
    "Le décret n° 86-83 est cité en annexe. Article 4 du contrat.",
    "Décret n° 86-83, article 4 du contrat.",
    "Le décret n° 86-83 renvoie au contrat : article 4.",
    "Le décret n° 86-83 renvoie au contrat. Son article 4 fixe le préavis.",
    "Article 4 du décret n° 86-83-1.",
])
async def test_article_is_not_attributed_to_a_nearby_or_similarly_numbered_text(markdown):
    article = LegalReference("4", "LEGIARTI000000000010", "https://www.legifrance.gouv.fr/loda/article_lc/LEGIARTI000000000010",
                             "Décret n° 86-83", "Texte du décret.")
    section = AggregatedSection("guide", "Guide", markdown, (), 0.5)

    store = Content(references=(article,))
    result = await ContextBuilder(ContextBuildConfig(), store, article_store=store).build((section,))

    assert [item.content for item in result.items] == [markdown]


async def test_request_by_version_preserves_both_versions_of_the_same_article():
    cid, current_id, previous_id = "LEGIARTI000000000001", "LEGIARTI000000000010", "LEGIARTI000000000011"
    prefix = "https://www.legifrance.gouv.fr/loda/article_lc/"
    current = AggregatedSection("current", "Version actuelle", "Texte actuel.", (), 0.9,
                                metadata={"cid": cid, "doc_url": prefix + current_id})
    previous = LegalReference("4", cid, prefix + previous_id, "Décret n° 86-83", "Texte historique.", False)
    store = Content(references=(previous, replace(previous, url=prefix + current_id, text=current.markdown, in_force=True)))
    builder = ContextBuilder(ContextBuildConfig(), store, article_store=store)

    result = await builder.build((current,), question=f"Comparez {current_id} et {previous_id}.")
    unknown = await builder.build((current,), question=f"Que dit {cid} ?")

    assert [source.doc_ref for source in final_sources(result.items)] == [cid, previous_id]
    assert [source.doc_ref for source in final_sources(unknown.items)] == [cid]


async def test_request_by_version_alone_keeps_only_that_version_of_the_article():
    cid = "LEGIARTI000000000001"
    prefix = "https://www.legifrance.gouv.fr/loda/article_lc/"
    old_version = LegalReference("4", cid, prefix + "LEGIARTI000000000011", "Décret n° 86-83", "Texte historique.", False)
    current_url = prefix + "LEGIARTI000000000010"
    current = AggregatedSection("current", "Version actuelle", "Texte actuel.", (), 0.9, metadata={"cid": cid, "doc_url": current_url})
    guide = AggregatedSection("guide", "Guide", "Texte de la fiche.", (), 0.5)
    store = Content(references=(old_version, replace(old_version, url=current_url, text=current.markdown, in_force=True)))
    builder = ContextBuilder(ContextBuildConfig(), store, article_store=store)

    result = await builder.build((current, guide), question=f"Que dit la version {old_version.url.rsplit('/', 1)[-1]} ?")

    assert [item.content for item in result.items] == [guide.markdown, old_version.text]
    assert [source.url for source in final_sources(result.items) if source.url] == [old_version.url]


async def test_structured_cid_resolves_the_current_version_instead_of_the_original_version():
    cid = "LEGIARTI000000000001"
    prefix = "https://www.legifrance.gouv.fr/loda/article_lc/"
    current = LegalReference("4", cid, prefix + "LEGIARTI000000000010", "Décret n° 86-83", "Texte actuel.")
    original = replace(current, url=prefix + cid, text="Texte d’origine.", in_force=False)
    guide = AggregatedSection("guide", "Guide", "Texte de la fiche.", (), 0.5, references_juridiques=({"cid": cid, "number": "4"},))
    store = Content(references=(original, current))
    builder = ContextBuilder(ContextBuildConfig(), store, article_store=store)

    result = await builder.build((guide,))

    assert [source.url for source in final_sources(result.items) if source.url] == [current.url]
    assert result.items[0].references_juridiques[0]["url"] == current.url


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("version_phrase", [
    "dans la version {}",
    "dans la version `{}`",
    ", version {}",
    "({})",
    "dans sa version https://www.legifrance.gouv.fr/loda/article_lc/{}",
])
async def test_explicit_version_blocks_current_version_from_retrieval_and_a_guide(indexed, version_phrase):
    current_id, previous_id = "LEGIARTI000000000010", "LEGIARTI000000000011"
    prefix = "https://www.legifrance.gouv.fr/loda/article_lc/"
    title = "Décret n° 86-83"
    current = LegalReference("4", current_id, prefix + current_id, title, "Texte actuel.")
    previous = replace(current, url=prefix + previous_id, text="Texte historique.", in_force=False)
    retrieved = AggregatedSection(
        "current", "Version actuelle", current.text, (), 0.9,
        metadata={"cid": current.cid, "doc_url": current.url, "number": current.number, "full_title": title},
    )
    guide = AggregatedSection("guide", "Guide", "Voir l’article 4 du décret n° 86-83.", (), 0.5)
    store = Content(references=(current, previous) if indexed else (current,))
    builder = ContextBuilder(ContextBuildConfig(), store, article_store=store)

    question = f"Que disait l’article 4 du décret n° 86-83 {version_phrase.format(previous_id)} ?"
    result = await builder.build((retrieved, guide), question=question)

    assert [source.url for source in final_sources(result.items) if source.url] == ([previous.url] if indexed else [])
    assert [item.content for item in result.items] == [guide.markdown, *([previous.text] if indexed else [])]


@pytest.mark.parametrize(("right_version", "short_title", "expected"), [
    (True, False, True),
    (False, False, False),
    (True, True, False),
])
async def test_dated_citation_keeps_the_supplied_title(right_version, short_title, expected):
    prefix = "https://www.legifrance.gouv.fr/loda/article_lc/"
    title = "Arrêté du 27 mai 2011 relatif aux horaires de travail"
    right = LegalReference("1", "LEGIARTI000000000011", prefix + "LEGIARTI000000000011", title, "Texte attendu.")
    other = replace(right, url=prefix + "LEGIARTI000000000012", title="Arrêté du 27 mai 2011 relatif aux modalités de recrutement")
    store = Content(references=(other, right) if right_version else (other,))
    heading = "Arrêté du 27 mai 2011" if short_title else title
    result = await ContextBuilder(ContextBuildConfig(), store, article_store=store).build((), question=f"Article 1er de l’{heading}")

    assert [source.url for source in final_sources(result.items)] == ([right.url] if expected else [])


@pytest.mark.parametrize("question", [
    "Article 2 du Code général des impôts, annexe II",
    "Article 2 du Code général des impôts,annexe II, que prévoit-il ?",
    "Code général des impôts, annexe II : article 2",
])
async def test_citation_preserves_an_annex_after_a_comma(question):
    prefix = "https://www.legifrance.gouv.fr/codes/article_lc/"
    code = LegalReference("2", "LEGIARTI000000000013", prefix + "LEGIARTI000000000013", "Code général des impôts", "Texte du code.")
    annex = replace(code, url=prefix + "LEGIARTI000000000014", title=code.title + ", annexe II", text="Texte de l’annexe.")

    for catalogue, expected in (((code, annex), [annex.url]), ((code,), [])):
        store = Content(references=catalogue)
        result = await ContextBuilder(ContextBuildConfig(), store, article_store=store).build((), question=question)

        assert [source.url for source in final_sources(result.items)] == expected



async def test_numbered_decree_and_its_annex_require_distinct_sources():
    prefix = "https://www.legifrance.gouv.fr/loda/article_lc/"
    decree = LegalReference("2", "LEGIARTI000000000013", prefix + "LEGIARTI000000000013", "Décret n° 86-83 du 17 janvier 1986", "Texte du décret.")
    annex = replace(decree, url=prefix + "LEGIARTI000000000014", title=decree.title + ", annexe II", text="Texte de l’annexe.")
    store = Content(references=(decree, annex))
    builder = ContextBuilder(ContextBuildConfig(), store, article_store=store)

    for question, expected_url in (
        ("Article 2 du décret n° 86-83, annexe II", annex.url),
        ("Article 2 du décret n° 86-83", decree.url),
    ):
        result = await builder.build((), question=question)
        assert [source.url for source in final_sources(result.items)] == [expected_url]


async def test_article_replaces_lowest_ranked_section_when_the_context_is_full():
    url = "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000000000014"
    article = LegalReference("L332-4", "LEGIARTI000000000004", url, "Code général de la fonction publique", "Texte de l’article.")
    config = ContextBuildConfig()
    guides = tuple(AggregatedSection(str(n), "Guide", "Extrait.", (), 1 / (n + 1)) for n in range(config.max_sections))
    citing_guide = replace(guides[-1], markdown="Selon l’article L. 332-4 du CGFP, le contrat est écrit.")
    store = Content(references=(article,))
    builder = ContextBuilder(config, store, article_store=store)

    result = await builder.build((*guides[:-1], citing_guide))

    assert len(result.items) == config.max_sections
    assert [item.section_id for item in result.items[-3:]] == [guides[-3].section_id, citing_guide.section_id, None]
    assert final_sources(result.items)[-1].url == url


async def test_structured_citation_does_not_resolve_to_a_different_named_text():
    article = LegalReference("4", "LEGIARTI000000000010", "https://www.legifrance.gouv.fr/loda/article_lc/LEGIARTI000000000010",
                             "Décret n° 86-83", "Texte d’un autre décret.")
    refs = ({"number": "4", "decret_number": "2024-678"},)
    section = AggregatedSection("guide", "Guide", "Texte de la fiche.", (), 0.5, references_juridiques=refs)

    store = Content(references=(article,))
    result = await ContextBuilder(ContextBuildConfig(), store, article_store=store).build((section,))

    assert len(result.items) == 1 and result.items[0].references_juridiques == refs


@pytest.mark.parametrize(
    ("question", "references", "number", "title", "identifier", "route"),
    [
        ("Article L.135-6 A du CGFP", (), "L135-6 A", "Code général de la fonction publique", "LEGIARTI000000000301", "codes/article_lc"),
        ("Article R. 123-4 du code du travail", (), "R. 123-4", "Code du travail", "LEGIARTI000000000302", "codes/article_lc"),
        ("Article 1er de l’arrêté du 27 mai 2011", (), "1", "Arrêté du 27 mai 2011", "LEGIARTI000000000303", "loda/article_lc"),
        ("Question", ({"decret_number": "86-83", "number": "4"},), "4", "Décret n°86-83", "LEGIARTI000000000304", "loda/article_lc"),
        ("Que dit JORFARTI000000000305 ?", (), "4", "Loi n° 2022-16", "JORFARTI000000000305", "jorf/article_jo"),
        ("Question", ({"url": "https://www.legifrance.gouv.fr/loda/article_lc/LEGIARTI000000000306"},), "2",
         "Ordonnance n° 2021-1574", "LEGIARTI000000000306", "loda/article_lc"),
        ("Question", ({"titre": "Code de l’éducation", "complement": "Article L. 123-4"},), "L123-4",
         "Code de l’éducation", "LEGIARTI000000000307", "codes/article_lc"),
    ],
)
async def test_legal_article_formats(question, references, number, title, identifier, route):
    url = f"https://www.legifrance.gouv.fr/{route}/{identifier}"
    # The official URL can identify a version even when the index holds a different CID.
    ref = LegalReference(number, "LEGIARTI000000001000", url, title, "Texte officiel de l’article.", not identifier.startswith("JORFARTI"))
    section = AggregatedSection("guide", "Guide", "Texte de la fiche.", (), 0.5, references_juridiques=references)

    store = Content(references=(ref,))
    result = await ContextBuilder(ContextBuildConfig(), store, article_store=store).build((section,), question=question)

    assert [source.url for source in final_sources(result.items) if source.access == "public"] == [url]


async def test_concurrent_aggregation_diagnostics_and_scores_are_isolated():
    chunks, store = corpus()
    step = SectionAggregator(SectionAggregationConfig(), store, Reranker())
    before = plain(chunks)
    ranked, skipped = await asyncio.gather(
        step.aggregate_with_diagnostics(chunks, "question"),
        step.aggregate_with_diagnostics(chunks[:1], None),
    )
    assert ranked.diagnostics.reranker_status == "completed"
    assert skipped.diagnostics.reranker_status == "skipped_no_query"
    assert skipped.sections[0].score == 0.5 * 0.8 + 0.3 * 0.8 + 0.2
    assert plain(chunks) == before
    with pytest.raises(TypeError):
        ranked.diagnostics.chunks_after_rerank[0]["doc_id"] = "other-request"


@pytest.mark.parametrize(
    "reference,section_id,expected",
    [
        ("00000000-0000-0000-0000-000000000001", None, "00000000-0000-0000-0000-000000000001"),
        ("00000000000000000000000000000001", None, ""),
        ("00000000-0000-0000-0000-000000000001", "missing", ""),
    ],
)
async def test_scoped_aggregation_keeps_only_verified_document_associations(reference, section_id, expected):
    chunk = RetrievedChunk("a", "Approved excerpt", 0.7, "MATTE", {"source_document_id": reference}, section_id, "albert")
    aggregator = SectionAggregator(SectionAggregationConfig(enable_section_reranker=False), Content(), Reranker())
    sections = (await aggregator.aggregate_with_diagnostics((chunk,), ministry="matte")).sections
    assert sections[0].metadata["doc_id"] == expected


async def test_scoped_aggregation_uses_canonical_document_of_standalone_excerpt():
    doc_id = "00000000-0000-0000-0000-000000000001"
    chunk = RetrievedChunk("a", "Approved excerpt", 0.7, "MASA", {"doc_id": doc_id}, None, "albert")
    aggregator = SectionAggregator(SectionAggregationConfig(enable_section_reranker=False), Content(), Reranker())
    result = await aggregator.aggregate_with_diagnostics((chunk,), ministry="masa")
    assert result.sections[0].metadata["doc_id"] == doc_id
