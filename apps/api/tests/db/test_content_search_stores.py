from dataclasses import replace

import pytest
from assistant_rh_api.core.models.retrieval import SearchRequest
from assistant_rh_api.db.content_store import TABLES, ContentStore, LegalArticleStore
from assistant_rh_api.db.search_store import SearchStore
from psycopg import sql

from scripts.conformance.m0b_values import RecordedStore, ReplayStore, Tape

pytestmark = pytest.mark.anyio
DOC = "00000000-0000-0000-0000-000000000001"
SEC1 = "00000000-0000-0000-0000-000000000011"
SEC2 = "00000000-0000-0000-0000-000000000012"
MISSING = "00000000-0000-0000-0000-000000000099"


@pytest.fixture
async def corpus(repository_db):
    async with repository_db.transaction() as connection:
        await connection.execute(
            """
            INSERT INTO public.rag_documents VALUES (%s, 'F1', 'Congés', 'https://example.invalid/guide', 'Synthetic', 'Guide entier', 10)
        """,
            (DOC,),
        )
        # Reverse insertion order; section lookup must break ties by UUID.
        for sid in (SEC2, SEC1):
            await connection.execute(
                """
                INSERT INTO public.rag_sections VALUES (%s, %s, 'Congés', 'Guide > Congés', 'Section synthétique', '[{"number":"1"}]')
            """,
                (sid, DOC),
            )
        for source, (table, id_col, _) in TABLES.items():
            for cid in ("b", "a"):
                await connection.execute(
                    sql.SQL("""
                    INSERT INTO {} ({}, chunk_text, embedding_m3, embedding_bge_scw)
                    VALUES (%s, 'Congés annuels', '[1,0,0]', '[0,1,0]')
                """).format(sql.Identifier("public", table), sql.Identifier(id_col)),
                    (cid,),
                )
            if source == "service_public":
                await connection.execute("UPDATE public.rag_chunks_service_public SET short_id = 'F1', section_path = 'Guide > Congés'")
            elif source != "dgafp":
                await connection.execute(sql.SQL("UPDATE {} SET section_id = %s").format(sql.Identifier("public", table)), (SEC1,))
        await connection.execute(
            "UPDATE public.rag_chunks_dgafp SET number = '1', cid = 'CID', url = 'https://example.invalid/law', full_title = 'Loi'"
        )
    return repository_db


async def test_content_present_absent_dedup_order_and_legal_refs(corpus):
    store = ContentStore(corpus)
    docs = await store.documents((DOC, DOC, MISSING))
    assert len(docs) == 1 and docs[0].markdown == "Guide entier"
    sections = await store.sections((SEC2, SEC1, MISSING, SEC1))
    assert [s.section_id for s in sections] == [SEC1, SEC2]
    assert sections[0].document == docs[0]
    assert sections[0].legal_references[0]["number"] == "1"
    async with corpus.transaction() as connection:
        await connection.execute(
            """
            INSERT INTO public.rag_chunks_dgafp (chunk_id, chunk_text, number, cid, url, full_title)
            VALUES ('CID_r2s', 'Résumé exclu', '1', 'CID', 'https://example.invalid/law', 'Loi')
            """
        )
    refs = await store.references(("1", "1", "absent"))
    assert len(refs) == 1 and refs[0].cid == "CID"
    articles = await LegalArticleStore(corpus).find(("1",))
    assert len(articles) == 1 and articles[0].text == "Congés annuels\n\nCongés annuels"
    chunks = await store.chunks("service_public", ("b", "a", "absent", "a"))
    assert [c.chunk_id for c in chunks] == ["a", "b"]
    assert all(c.section_id == SEC1 for c in chunks)
    assert await store.documents(()) == await store.sections(()) == await store.references(()) == ()
    assert await store.chunks("matte", ()) == ()
    assert await store.documents((MISSING,)) == await store.sections((MISSING,)) == ()


async def test_legal_reference_lookup_accepts_version_ids_and_provides_validity(repository_db):
    current = "LEGIARTI000000000010"
    former = "JORFARTI000000000011"
    async with repository_db.transaction() as connection:
        await connection.execute(
            """
            INSERT INTO public.rag_chunks_dgafp (chunk_id, chunk_text, number, cid, url, full_title, status, start_date, end_date)
            VALUES
                ('current', 'Texte en vigueur', '4 bis', 'LEGIARTI000000000001',
                 'https://www.legifrance.gouv.fr/loda/article_lc/' || %s, 'Décret n° 86-83', 'VIGUEUR', CURRENT_DATE - 1, NULL),
                ('former', 'Texte abrogé', '4 bis', 'LEGIARTI000000000001',
                 'https://www.legifrance.gouv.fr/jorf/article_jo/' || %s || '/', 'Décret n° 86-83', 'ABROGE', CURRENT_DATE - 7, CURRENT_DATE - 1)
            """,
            (current, former),
        )
    store = LegalArticleStore(repository_db)

    expected = {"Texte en vigueur": True, "Texte abrogé": False}
    assert {ref.text: ref.in_force for ref in await store.find(("4 bis",))} == expected
    records = []
    recorder = RecordedStore("articles", store, records)
    by_cid = await recorder.find((), cids=("LEGIARTI000000000001",))
    assert {ref.text: ref.in_force for ref in by_cid} == expected
    official = await recorder.find((), identifiers=(former,))
    assert len(official) == 1 and official[0].text == "Texte abrogé"
    tape = Tape(records)
    replay = ReplayStore("articles", tape)
    assert await replay.find((), cids=("LEGIARTI000000000001",)) == by_cid
    assert await replay.find((), identifiers=(former,)) == official
    tape.assert_consumed()


@pytest.mark.parametrize("source", list(TABLES))
@pytest.mark.parametrize("mode", ["vector", "lexical", "heading"])
async def test_search_raw_lanes_and_deterministic_ties(corpus, source, mode):
    request = SearchRequest(source, mode, query="congés", embedding=(1.0, 0.0, 0.0))
    results = await SearchStore(corpus).search(request)
    if source == "dgafp" and mode == "heading":
        assert results == ()
    else:
        assert [c.chunk_id for c in results] == ["a", "b"]
        assert [c.rank for c in results] == [1, 2]
        assert results[0].score == results[1].score
        assert [c.chunk_id for c in await SearchStore(corpus).search(replace(request, limit=1))] == ["a"]
    if mode != "vector":
        assert await SearchStore(corpus).search(replace(request, query="introuvable")) == ()


async def test_vector_provider_columns_and_transaction_local_probes(corpus):
    store = SearchStore(corpus)
    request = SearchRequest("matte", "vector", embedding=(0.0, 1.0, 0.0), probes=17)
    assert (await store.search(request))[0].score == 0.0
    assert (await store.search(replace(request, embedding_model="bge_scaleway")))[0].score == 1.0
    assert (await store.search(replace(request, probes=0)))[0].score == 0.0
    async with corpus.transaction() as connection:
        cursor = await connection.execute("SHOW ivfflat.probes")
        assert (await cursor.fetchone())[0] == "1"


async def test_legacy_and_partial_service_public_relations(corpus, repository_dsn):
    import psycopg
    from assistant_rh_rag_pipeline.config import CHUNK_TABLES, RetrievalConfig
    from assistant_rh_rag_pipeline.retriever import Retriever

    def legacy_sections():
        # Fresh resolver in each schema state: exercise both legacy SQL branches.
        legacy = Retriever(RetrievalConfig(), dsn=repository_dsn)
        section = legacy._section_select_sql(CHUNK_TABLES["service_public"])
        with psycopg.connect(repository_dsn) as connection:
            return [
                (row[0], str(row[1]))
                for row in connection.execute(f"SELECT t.hash_id {section} FROM public.rag_chunks_service_public t ORDER BY t.hash_id")
            ]

    store = SearchStore(corpus)
    request = SearchRequest("service_public", "heading", query="congés")
    assert all(c.section_id == SEC1 for c in await store.search(request))
    assert legacy_sections() == [("a", SEC1), ("b", SEC1)]
    try:
        async with corpus.transaction() as connection:
            await connection.execute("ALTER TABLE public.rag_chunks_service_public ADD COLUMN section_id UUID")
            await connection.execute("UPDATE public.rag_chunks_service_public SET section_id = %s WHERE hash_id = 'b'", (SEC2,))
        assert [c.section_id for c in await store.search(request)] == [SEC1, SEC2]
        assert legacy_sections() == [("a", SEC1), ("b", SEC2)]
    finally:
        async with corpus.transaction() as connection:
            await connection.execute("ALTER TABLE public.rag_chunks_service_public DROP COLUMN section_id")


async def test_legacy_section_markdown_column(corpus):
    try:
        async with corpus.transaction() as connection:
            await connection.execute("ALTER TABLE public.rag_sections RENAME COLUMN section_markdown TO markdown_content")
        assert (await ContentStore(corpus).sections((SEC1,)))[0].markdown == "Section synthétique"
    finally:
        async with corpus.transaction() as connection:
            await connection.execute("ALTER TABLE public.rag_sections RENAME COLUMN markdown_content TO section_markdown")


async def test_document_metadata_survives_an_unresolved_legacy_section(corpus):
    async with corpus.transaction() as connection:
        await connection.execute("UPDATE public.rag_chunks_service_public SET section_path = 'Missing section'")
    store = SearchStore(corpus)
    for mode in ("vector", "lexical"):
        chunks = await store.search(SearchRequest("service_public", mode, query="congés", embedding=(1.0, 0.0, 0.0)))
        assert chunks[0].section_id is None
        assert chunks[0].metadata["doc_title"] == "Congés"
        assert chunks[0].metadata["doc_url"] == "https://example.invalid/guide"
        assert chunks[0].metadata["doc_id"] == DOC
        assert chunks[0].metadata["doc_short_id"] == "F1"


async def test_document_date_available_for_context_rendering(corpus):
    try:
        async with corpus.transaction() as connection:
            await connection.execute("ALTER TABLE public.rag_documents ADD COLUMN last_updated_date DATE")
            await connection.execute("UPDATE public.rag_documents SET last_updated_date = '2026-09-01'")
        store = ContentStore(corpus)
        assert (await store.documents((DOC,)))[0].updated_date == "2026-09-01"
        assert (await store.sections((SEC1,)))[0].document.updated_date == "2026-09-01"
    finally:
        async with corpus.transaction() as connection:
            await connection.execute("ALTER TABLE public.rag_documents DROP COLUMN last_updated_date")


async def test_search_input_cannot_inject_sql(corpus):
    store = SearchStore(corpus)
    with pytest.raises(ValueError, match="source"):
        await store.search(SearchRequest("matte; DROP TABLE rag_config", "lexical"))
    with pytest.raises(ValueError):
        await store.search(SearchRequest("matte", "vector", embedding=(float("nan"),)))
    with pytest.raises(ValueError):
        await store.search(SearchRequest("matte", "lexical", limit=-1))
    assert await store.search(SearchRequest("matte", "lexical", query="'; DROP TABLE rag_config; --")) == ()
    async with corpus.transaction() as connection:
        assert await (await connection.execute("SELECT count(*) FROM public.rag_config")).fetchone() == (1,)


async def test_hybrid_candidates_keep_each_lane_rank_and_score(corpus):
    store = SearchStore(corpus)
    request = SearchRequest("matte", "vector", query="congés", embedding=(1.0, 0.0, 0.0), limit=1)
    vector, lexical = await store.hybrid_candidates(request)
    assert vector == await store.search(request)
    assert lexical == await store.search(replace(request, mode="lexical"))
    assert vector[0].rank == lexical[0].rank == 1
    assert vector[0].score == 1.0
    assert lexical[0].score != vector[0].score


@pytest.mark.parametrize("mode", ["semantic", "lexical", "hybrid"])
@pytest.mark.parametrize("ministry", [None, "matte", "mso", "mi", "masa"])
async def test_core_stage_exact_legacy_parity_on_synthetic_postgres(corpus, repository_dsn, mode, ministry):
    """Execute both real SQL paths; compare every chunk field and full precision.

    This is a supplemental differential fixture, not a replay of M0b outputs.
    """
    from types import SimpleNamespace

    import anyio
    from assistant_rh_api.core.models.inference import Embedding
    from assistant_rh_api.core.models.rag_configuration import RetrievalConfig, SearchMode
    from assistant_rh_api.core.pipeline.steps.retrieval import Retriever
    from assistant_rh_rag_pipeline.config import RetrievalConfig as LegacyConfig
    from assistant_rh_rag_pipeline.config import SearchMode as LegacyMode
    from assistant_rh_rag_pipeline.retriever import Retriever as LegacyRetriever

    # Different vector/lexical order, ties, absent lanes, R2 duplicates and
    # section-backed metadata. Only synthetic content in the guarded test DB.
    async with corpus.transaction() as connection:
        # The two pipelines must agree on valid corpus membership. Keep the
        # ambiguous public section paths and their UUID tie-break in the fixture.
        if ministry is not None:
            private_doc = "00000000-0000-0000-0000-000000000003"
            private_section = "00000000-0000-0000-0000-000000000013"
            await connection.execute("UPDATE public.rag_documents SET source = 'service_public' WHERE doc_id = %s", (DOC,))
            await connection.execute(
                """INSERT INTO public.rag_documents (doc_id, short_id, title, source_url, source)
                   VALUES (%s, 'F2', 'Congés', 'https://example.invalid/guide', %s)""",
                (private_doc, ministry),
            )
            await connection.execute(
                """INSERT INTO public.rag_sections (section_id, doc_id, heading, heading_path, section_markdown)
                   VALUES (%s, %s, 'Congés', 'Guide > Congés', 'Section synthétique')""",
                (private_section, private_doc),
            )
            await connection.execute(sql.SQL("UPDATE {} SET section_id = %s").format(sql.Identifier(TABLES[ministry][0])), (private_section,))
        await connection.execute("""
            INSERT INTO public.rag_chunks_dgafp(chunk_id, chunk_text, cid, embedding_m3, embedding_bge_scw)
            VALUES ('CID_0', 'congés annuels', 'CID', '[1,0,0]', '[0,1,0]'),
                   ('CID_r2s', 'congés annuels', 'CID', '[1,0,0]', '[0,1,0]'),
                   ('CID_1', 'mobilité congés', 'CID', '[0.9,0.1,0]', '[0.1,0.9,0]'),
                   ('vector-only', 'mobilité', 'OTHER', '[1,0,0]', '[0,1,0]'),
                   ('lexical-only', 'congés congés congés', 'LEX', NULL, NULL)
        """)
    tables = [ministry, "service_public", "dgafp"] if ministry else ["matte", "service_public", "dgafp", "rgrh"]
    legacy = LegacyRetriever(LegacyConfig(search_mode=LegacyMode(mode), tables=tables, initial_top_k=3, alpha=0.3), dsn=repository_dsn)
    legacy._embedder = SimpleNamespace(embed_query=lambda query: [1.0, 0.0, 0.0], last_model_used="albert")
    legacy_chunks = await anyio.to_thread.run_sync(
        lambda: legacy.retrieve("congés", force_hybrid_tables={"dgafp"}, strict_table_errors=ministry is not None)
    )

    class Embeddings:
        async def embed(self, text):
            return Embedding((1.0, 0.0, 0.0), "albert", "albert", ())

    store = SearchStore(corpus)
    result = await Retriever(store, {"albert": Embeddings()}, store.sources).retrieve(
        "congés",
        RetrievalConfig(search_mode=SearchMode(mode), initial_top_k=3, alpha=0.3),
        selected_ministry=ministry,
        force_hybrid_tables=frozenset({"dgafp"}),
    )

    def projection(chunk):
        return (
            chunk.chunk_id,
            chunk.text,
            chunk.score,
            chunk.table_source,
            dict(chunk.metadata),
            str(chunk.section_id) if chunk.section_id else None,
            chunk.embedding_model_used,
        )

    assert [projection(chunk) for chunk in result.chunks] == [projection(chunk) for chunk in legacy_chunks]


async def test_missing_lexical_column_is_partial_or_scoped_failure_without_text_fallback(corpus):
    from assistant_rh_api.core.errors import DatabaseFailure
    from assistant_rh_api.core.models.inference import Embedding
    from assistant_rh_api.core.models.rag_configuration import RetrievalConfig
    from assistant_rh_api.core.pipeline.steps.retrieval import Retriever, ScopedRetrievalError

    class Embeddings:
        async def embed(self, text):
            return Embedding((1.0, 0.0, 0.0), "albert", "albert", ())

    store = SearchStore(corpus)
    try:
        async with corpus.transaction() as connection:
            await connection.execute("ALTER TABLE public.rag_chunks_dgafp RENAME COLUMN chunk_text_tsv TO unavailable_tsv")
        with pytest.raises(DatabaseFailure):
            await store.hybrid_candidates(SearchRequest("dgafp", "vector", query="congés", embedding=(1.0, 0.0, 0.0)))
        retriever = Retriever(store, {"albert": Embeddings()}, store.sources)
        result = await retriever.retrieve("congés", RetrievalConfig(), force_hybrid_tables=frozenset({"dgafp"}))
        assert result.failures and all(c.table_source != "DGAFP" for c in result.chunks)
        with pytest.raises(ScopedRetrievalError):
            await retriever.retrieve("congés", RetrievalConfig(), selected_ministry="mso")
    finally:
        async with corpus.transaction() as connection:
            await connection.execute("ALTER TABLE public.rag_chunks_dgafp RENAME COLUMN unavailable_tsv TO chunk_text_tsv")


@pytest.mark.parametrize("direct_section", [False, True])
async def test_heading_batch_resolution_matches_historical_full_rows(corpus, direct_section):
    from assistant_rh_api.db.content_store import columns, metadata_expression, section_expression
    from assistant_rh_api.db.search_catalog import search_catalog
    from assistant_rh_api.db.search_store import TSQUERY, _query

    try:
        async with corpus.transaction() as connection:
            if direct_section:
                await connection.execute("ALTER TABLE public.rag_chunks_service_public ADD COLUMN section_id UUID")
                await connection.execute("UPDATE public.rag_chunks_service_public SET section_id = %s WHERE hash_id = 'b'", (MISSING,))
            await connection.execute("""
                INSERT INTO public.rag_chunks_service_public(hash_id, chunk_text, short_id, section_path)
                VALUES ('fallback', 'Fallback', 'F1', 'Other > Congés'),
                       ('null-path', 'Null', 'F1', NULL), ('null-document', 'Null', NULL, 'Guide > Congés'),
                       ('absent-path', 'Absent', 'F1', 'Missing'), ('absent-document', 'Absent', 'missing', 'Guide > Congés'),
                       ('duplicate-key', 'Repeated path', 'F1', 'Guide > Congés')
            """)
            # An exact match wins over a lower-UUID heading-only match. Duplicate
            # document short_ids retain the resolver's existing UUID tie-break.
            await connection.execute("""
                INSERT INTO public.rag_documents(doc_id, short_id, title) VALUES
                    ('00000000-0000-0000-0000-000000000002', 'F1', 'Autre congés');
                INSERT INTO public.rag_sections(section_id, doc_id, heading, heading_path) VALUES
                    ('00000000-0000-0000-0000-000000000010', '00000000-0000-0000-0000-000000000001', 'Congés', 'Elsewhere'),
                    ('00000000-0000-0000-0000-000000000013', '00000000-0000-0000-0000-000000000002', 'Congés', 'Guide > Congés');
            """)
        spec = next(t for t in search_catalog() if t.source.key == "service_public")
        async with corpus.transaction(read_only=True) as connection:
            existing = await columns(connection, spec.source.name)
            historical = sql.SQL("""
                WITH parsed AS (SELECT {query} AS q), candidates AS (
                    SELECT t.hash_id AS chunk_id, t.chunk_text, {section} AS section_id, {meta} AS metadata
                    FROM public.rag_chunks_service_public t
                )
                SELECT c.chunk_id::text, c.chunk_text, c.section_id,
                    c.metadata || jsonb_build_object('heading', s.heading, 'heading_path', s.heading_path,
                        'doc_title', d.title, 'doc_url', d.source_url, 'doc_short_id', d.short_id,
                        'source_name', d.title, 'source_document_id', d.short_id),
                    ts_rank_cd(to_tsvector('french', concat_ws(' ', d.title, s.heading, s.heading_path)), parsed.q) AS score,
                    ROW_NUMBER() OVER (ORDER BY ts_rank_cd(to_tsvector('french', concat_ws(' ', d.title, s.heading, s.heading_path)), parsed.q) DESC,
                        c.chunk_id, c.section_id) AS rank
                FROM candidates c JOIN public.rag_sections s ON s.section_id = c.section_id
                LEFT JOIN public.rag_documents d ON d.doc_id = s.doc_id CROSS JOIN parsed
                WHERE to_tsvector('french', concat_ws(' ', d.title, s.heading, s.heading_path)) @@ parsed.q
                ORDER BY score DESC, c.chunk_id, c.section_id LIMIT %s
            """).format(query=TSQUERY, section=section_expression(existing), meta=metadata_expression(existing))
            for query in ("congés", "guide", "autre", "introuvable", "de la et"):
                for limit in (1, 30):
                    request = SearchRequest("service_public", "heading", query=query, limit=limit)
                    statement, params = _query(request, spec, existing)
                    expected = await (await connection.execute(historical, params)).fetchall()
                    actual = await (await connection.execute(statement, params)).fetchall()
                    assert actual == expected
    finally:
        if direct_section:
            async with corpus.transaction() as connection:
                await connection.execute("ALTER TABLE public.rag_chunks_service_public DROP COLUMN section_id")


@pytest.mark.parametrize("mode", ["vector", "lexical", "heading"])
async def test_scoped_search_hydrates_legacy_ids_only_in_the_searched_corpus(corpus, mode):
    public_doc = "00000000-0000-0000-0000-000000000091"
    public_section = "00000000-0000-0000-0000-000000000092"
    async with corpus.transaction() as connection:
        await connection.execute(
            """INSERT INTO public.rag_documents (doc_id, short_id, title, source)
               VALUES (%s, 'F1', 'Guide public', ' Service_Public ')""",
            (public_doc,),
        )
        await connection.execute(
            """INSERT INTO public.rag_sections (section_id, doc_id, heading, heading_path, section_markdown)
               VALUES (%s, %s, 'Congés', 'Guide > Congés', 'Section publique')""",
            (public_section, public_doc),
        )

    request = SearchRequest("service_public", mode, query="congés", embedding=(1.0, 0.0, 0.0), scoped=True)
    chunks = await SearchStore(corpus).search(request)
    assert len(chunks) == 2
    assert {chunk.section_id for chunk in chunks} == {public_section}
    assert {chunk.metadata["doc_id"] for chunk in chunks} == {public_doc}
    assert {chunk.metadata["doc_title"] for chunk in chunks} == {"Guide public"}


async def test_scoped_hybrid_search_and_hydration_require_the_document_corpus(corpus):
    async with corpus.transaction() as connection:
        await connection.execute("UPDATE public.rag_documents SET source = 'mso' WHERE doc_id = %s", (DOC,))
    matte_request = SearchRequest("matte", "vector", query="congés", embedding=(1.0, 0.0, 0.0), scoped=True)
    store = SearchStore(corpus)
    assert await store.hybrid_candidates(matte_request) == ((), ())
    assert await store.search(replace(matte_request, mode="heading")) == ()
    assert len(await store.search(replace(matte_request, source="mso"))) == 2

    content = ContentStore(corpus)
    assert await content.sections((SEC1,), ministry="matte") == ()
    assert await content.documents((DOC,), ministry="matte") == ()
    assert await content.sections((SEC1,), ministry="unknown") == ()
    assert (await content.sections((SEC1,), ministry="mso"))[0].document.doc_id == DOC
    assert (await content.documents((DOC,), ministry="mso"))[0].doc_id == DOC


async def test_scoped_search_checks_canonical_document_links_on_standalone_chunks(corpus):
    async with corpus.transaction() as connection:
        await connection.execute("ALTER TABLE public.rag_chunks_matte ADD COLUMN source_document_id UUID")
        await connection.execute("UPDATE public.rag_documents SET source = 'mso' WHERE doc_id = %s", (DOC,))
        await connection.execute("UPDATE public.rag_chunks_matte SET section_id = NULL, source_document_id = %s WHERE hash_id = 'a'", (DOC,))
        await connection.execute("UPDATE public.rag_chunks_matte SET section_id = NULL WHERE hash_id = 'b'")
    try:
        request = SearchRequest("matte", "vector", query="congés", embedding=(1.0, 0.0, 0.0), scoped=True)
        vector, lexical = await SearchStore(corpus).hybrid_candidates(request)
        assert [chunk.chunk_id for chunk in vector] == [chunk.chunk_id for chunk in lexical] == ["b"]
    finally:
        async with corpus.transaction() as connection:
            await connection.execute("ALTER TABLE public.rag_chunks_matte DROP COLUMN source_document_id")


async def test_legacy_document_resolution_requires_a_unique_or_explicit_identity(corpus):
    first_doc = "00000000-0000-0000-0000-000000000091"
    second_doc = "00000000-0000-0000-0000-000000000093"
    sections = ("00000000-0000-0000-0000-000000000092", "00000000-0000-0000-0000-000000000094")
    async with corpus.transaction() as connection:
        for doc, section, title in zip((first_doc, second_doc), sections, ("Premier guide", "Second guide")):
            await connection.execute(
                "INSERT INTO public.rag_documents (doc_id, short_id, title, source) VALUES (%s, 'F1', %s, 'service_public')",
                (doc, title),
            )
            await connection.execute(
                """INSERT INTO public.rag_sections (section_id, doc_id, heading, heading_path)
                   VALUES (%s, %s, 'Congés', 'Guide > Congés')""",
                (section, doc),
            )
        await connection.execute("ALTER TABLE public.rag_chunks_service_public ADD COLUMN source_document_id UUID")
        await connection.execute("UPDATE public.rag_chunks_service_public SET source_document_id = %s WHERE hash_id = 'b'", (second_doc,))
    try:
        store = SearchStore(corpus)
        request = SearchRequest("service_public", "vector", query="congés", embedding=(1.0, 0.0, 0.0), scoped=True)
        for mode in ("vector", "lexical"):
            unresolved, verified = await store.search(replace(request, mode=mode))
            assert unresolved.section_id is None and "doc_id" not in unresolved.metadata
            assert verified.section_id == sections[1]
            assert verified.metadata["doc_id"] == second_doc
        heading = await store.search(replace(request, mode="heading"))
        assert [(chunk.chunk_id, chunk.section_id) for chunk in heading] == [("b", sections[1])]
    finally:
        async with corpus.transaction() as connection:
            await connection.execute("ALTER TABLE public.rag_chunks_service_public DROP COLUMN source_document_id")


async def test_scoped_heading_checks_document_agreement_before_selecting_top_result(corpus):
    wrong_parent = "00000000-0000-0000-0000-000000000095"
    async with corpus.transaction() as connection:
        await connection.execute("INSERT INTO public.rag_documents (doc_id, source) VALUES (%s, 'matte')", (wrong_parent,))
        await connection.execute("ALTER TABLE public.rag_chunks_matte ADD COLUMN source_document_id UUID")
        await connection.execute("UPDATE public.rag_chunks_matte SET source_document_id = %s WHERE hash_id = 'a'", (wrong_parent,))
    try:
        request = SearchRequest("matte", "heading", query="congés", limit=1, scoped=True)
        chunks = await SearchStore(corpus).search(request)
        assert [(chunk.chunk_id, chunk.section_id, chunk.rank) for chunk in chunks] == [("b", SEC1, 1)]
    finally:
        async with corpus.transaction() as connection:
            await connection.execute("ALTER TABLE public.rag_chunks_matte DROP COLUMN source_document_id")
