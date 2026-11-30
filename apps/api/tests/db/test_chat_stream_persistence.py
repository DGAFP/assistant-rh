"""SSE terminal and disconnect guarantees against an actual local transaction."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from assistant_rh_api.db.content_store import LegalArticleStore
from assistant_rh_api.db.run_store import ChatRunStore
from assistant_rh_api.handlers.app import create_app
from assistant_rh_api.handlers.chat_stream import StreamSettings

from apps.api.tests.auth_fakes import service
from apps.api.tests.chat_fakes import Content, Runtime
from apps.api.tests.db.test_network_failure import proxied_database
from apps.api.tests.handlers.test_chat_stream import BODY, Exchange, StreamLLM

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("citation", [
    "guide", "current", "historical", "unindexed_version", "compare", "compare_current", "ambiguous", "dated", "annex",
])
async def test_exact_legifrance_source_is_persisted_and_returned(repository_db, monkeypatch, citation, streaming):
    article = "LEGIARTI000000000010"
    old_article = "JORFARTI000000000011"
    other_article = "LEGIARTI000000000012"
    code_url = "https://www.legifrance.gouv.fr/loda/article_lc/"
    old_url = "https://www.legifrance.gouv.fr/jorf/article_jo/" + old_article
    dated_article = "LEGIARTI000000000020"
    annex_article = "LEGIARTI000000000022"
    annex_url = f"https://www.legifrance.gouv.fr/codes/article_lc/{annex_article}"
    async with repository_db.transaction() as connection:
        await connection.execute(
            """
            INSERT INTO public.rag_chunks_dgafp (chunk_id, chunk_text, number, cid, url, full_title, status, start_date, end_date)
            VALUES
                ('current', 'Texte actuel', '4 bis', 'LEGIARTI000000000001', %s,
                 'Décret n° 86-83 du 17 janvier 1986', 'VIGUEUR', CURRENT_DATE - 1, NULL),
                ('old', 'Texte historique', '4 bis', 'LEGIARTI000000000001', %s,
                 'Décret n° 86-83 du 17 janvier 1986', 'ABROGE', CURRENT_DATE - 7, CURRENT_DATE - 1),
                ('other', 'Texte d’un autre décret', '4 bis', 'LEGIARTI000000000002', %s,
                 'Décret n° 2024-678 du 4 juillet 2024', 'VIGUEUR', CURRENT_DATE - 1, NULL),
                ('future', 'Texte futur', '4 bis', 'LEGIARTI000000000001', %s,
                 'Décret n° 86-83 du 17 janvier 1986', 'VIGUEUR_DIFF', CURRENT_DATE + 7, NULL)
            """,
            (code_url + article, old_url, code_url + other_article, code_url + "LEGIARTI000000000013"),
        )
        if citation in ("dated", "annex"):
            await connection.execute(
                """
                INSERT INTO public.rag_chunks_dgafp (chunk_id, chunk_text, number, cid, url, full_title, status)
                VALUES
                    ('dated', 'Texte demandé', '1', %s, %s, 'Arrêté du 27 mai 2011 relatif aux horaires de travail', 'VIGUEUR'),
                    ('same-date', 'Autre texte', '1', 'LEGIARTI000000000021', %s,
                     'Arrêté du 27 mai 2011 relatif aux modalités de recrutement', 'VIGUEUR'),
                    ('annex', 'Texte de l’annexe', '2', %s, %s, 'Code général des impôts, annexe II', 'VIGUEUR'),
                    ('main-code', 'Texte du code', '2', 'LEGIARTI000000000023', %s, 'Code général des impôts', 'VIGUEUR')
                """,
                (
                    dated_article, code_url + dated_article, code_url + "LEGIARTI000000000021",
                    annex_article, annex_url, "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000000000023",
                ),
            )
        if citation == "ambiguous":
            await connection.execute(
                """
                INSERT INTO public.rag_chunks_dgafp (chunk_id, chunk_text, number, cid, url, full_title, status)
                VALUES ('duplicate', 'Texte concurrent', '4 bis', 'LEGIARTI000000000003', %s,
                        'Décret n° 86-83 du 17 janvier 1986', 'VIGUEUR')
                """,
                (code_url + "LEGIARTI000000000014",),
            )

    catalogue = LegalArticleStore(repository_db)
    store = ChatRunStore(repository_db)

    async def find(self, numbers, *, identifiers=(), cids=()):
        return await catalogue.find(numbers, identifiers=identifiers, cids=cids)

    monkeypatch.setattr(Content, "find", find)
    runtime = Runtime(runs=store)
    if citation == "guide":
        search = runtime.search.search

        async def search_with_citation(request):
            return tuple(replace(chunk, text="Selon l’article 4 bis du décret n° 2024‑678.") for chunk in await search(request))

        monkeypatch.setattr(runtime.search, "search", search_with_citation)

    question, expected_public = {
        "guide": ("Quelle est la règle ?", [(other_article, code_url + other_article)]),
        "current": ("Que prévoit l’article 4 bis du décret n° 86‑83 ?", [(article, code_url + article)]),
        "historical": (f"Article 4 bis du décret n° 86‑83 dans la version {old_article} ?", [(old_article, old_url)]),
        "unindexed_version": ("Article 4 bis du décret n° 86‑83 dans la version LEGIARTI000000000015 ?", []),
        "compare": (
            f"Comparez l’article 4 bis du décret n° 86‑83 dans la version {article} et {old_article}.",
            [(article, code_url + article), (old_article, old_url)],
        ),
        "compare_current": (
            f"Comparez l’article 4 bis du décret n° 86‑83 et la version {old_article}.",
            [(old_article, old_url), (article, code_url + article)],
        ),
        "ambiguous": ("Que prévoit l’article 4 bis du décret n° 86‑83 ?", []),
        "dated": ("Article 1er de l’arrêté du 27 mai 2011 relatif aux horaires de travail", [(dated_article, code_url + dated_article)]),
        "annex": ("Article 2 du Code général des impôts, annexe II", [(annex_article, annex_url)]),
    }[citation]
    auth = service()
    issued = await auth.login("beta", "password", "local")
    app = create_app(auth_service=auth, chat_service=runtime.service, stream_settings=StreamSettings(ping_seconds=0.01))

    async def check_persistence(message):
        body = message.get("body", b"")
        if b'"finish_reason":"stop"' not in body:
            return
        payload = json.loads(body.removeprefix(b"data: "))
        extension = payload["x_assistant_rh"]
        assert extension["sources"][0]["doc_ref"] == "guide-matte"
        public = [(source["doc_ref"], source["url"]) for source in extension["sources"] if source["access"] == "public"]
        assert public == expected_public
        run = await store.get(extension["turn_id"])
        assert run is not None and run.status == "completed"
        assert [(source.doc_ref, source.url) for source in run.sources if source.access == "public"] == expected_public
        committed.append(run.turn_id)

    committed = []
    body = {**BODY, "stream": streaming, "messages": [{"role": "user", "content": question}]}
    try:
        exchange = Exchange(app, issued, body, send_hook=check_persistence)
        await exchange.finish()
        assert exchange.messages[0]["status"] == 200 and len(committed) == 1
        assert (b"[DONE]" in exchange.body) is streaming
        for _, expected_url in expected_public:
            assert expected_url.encode() in exchange.body
    finally:
        await app.state.stream_workers.aclose()


@pytest.mark.parametrize("mode", ["success", "disconnect", "rollback"])
async def test_stream_persistence_is_atomic_and_precedes_terminal(repository_db, mode):
    auth = service()
    issued = await auth.login("beta", "password", "local")
    store = ChatRunStore(repository_db)

    class Store:
        async def finalize(self, run):
            if mode == "rollback" and run.status == "completed":
                run = replace(run, sources=run.sources * 2)
            await store.finalize(run)

    runtime = Runtime(runs=Store())
    runtime.llm = StreamLLM()
    if mode == "disconnect":
        runtime.llm.stream_release = asyncio.Event()
    app = create_app(auth_service=auth, chat_service=runtime.service, stream_settings=StreamSettings(ping_seconds=0.01))
    committed = []

    async def check_before_send(message):
        body = message.get("body", b"")
        if b'"finish_reason":"stop"' in body:
            payload = json.loads(body.removeprefix(b"data: "))
            run = await store.get(payload["x_assistant_rh"]["turn_id"])
            assert run.status == "completed" and len(run.events) == 7 and len(run.sources) == 1
            committed.append(run)
        if b"[DONE]" in body:
            assert committed

    exchange = Exchange(app, issued, send_hook=check_before_send)
    if mode == "disconnect":
        await exchange.until(b'"content":"R')
        await exchange.disconnect()
    else:
        await exchange.finish()
    async with repository_db.transaction(read_only=True) as connection:
        rows = await (await connection.execute("SELECT turn_id FROM public.chat_runs")).fetchall()
    assert len(rows) == 1
    run = await store.get(rows[0][0])
    assert run.status == {"success": "completed", "disconnect": "cancelled", "rollback": "failed"}[mode]
    assert run.answer
    assert (b"[DONE]" in exchange.body) is (mode == "success")
    assert await store.sources(run.turn_id, "other", ministries=("matte",)) == ()
    assert bool(await store.sources(run.turn_id, "beta", ministries=("matte",))) is (mode == "success")
    assert not app.state.stream_workers.active


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("shutdown", [False, True])
async def test_lost_commit_response_releases_requests_without_retry(repository_db, repository_dsn, streaming, shutdown, caplog):
    auth = service()
    issued = await auth.login("beta", "password", "local")
    async with proxied_database(repository_dsn, timeout_seconds=0.5) as (database, proxy):
        transaction = database.transaction
        writes = []

        @asynccontextmanager
        async def lose_commit_response():
            async with transaction() as connection:
                yield connection
                # Lose only COMMIT's reply, after all real INSERTs completed.
                proxy.drop_responses = True

        database.transaction = lose_commit_response
        store = ChatRunStore(database)

        class Store:
            async def finalize(self, run):
                writes.append(run)
                await store.finalize(run)

        runtime = Runtime(runs=Store())
        runtime.llm = StreamLLM()
        runtime.service._finalization_timeout = 0.25
        app = create_app(auth_service=auth, chat_service=runtime.service, environ={}, stream_settings=StreamSettings(ping_seconds=0.01))
        exchange = Exchange(app, issued, {**BODY, "stream": streaming})
        closing = None
        try:
            await asyncio.wait_for(proxy.response_dropped.wait(), 2)
            # Observe the committed result through an independent connection.
            saved = await ChatRunStore(repository_db).get(writes[0].turn_id)
            assert saved.status == "completed" and saved.sources and saved.events
            if shutdown:
                closing = asyncio.gather(app.state.stream_workers.aclose(), app.state.non_stream_requests.aclose())
                done, _ = await asyncio.wait({closing}, timeout=1)
                assert closing in done, "shutdown must not wait indefinitely for the missing COMMIT reply"
                await closing
            await exchange.finish()
            assert [run.status for run in writes] == ["completed"]
            assert "finalization timed out" in caplog.text
            assert not app.state.stream_workers.active and not app.state.non_stream_requests.active
            assert b"[DONE]" not in exchange.body and b'"finish_reason":"stop"' not in exchange.body
            if streaming:
                if not shutdown:
                    assert b'"code":"stream_error"' in exchange.body
            else:
                assert exchange.messages[0]["status"] == 500
            assert database.statistics()["returns_bad"] == 1
            proxy.drop_responses = False
            database.transaction = transaction
            assert (await store.get(saved.turn_id)).status == "completed"
        finally:
            proxy.drop_responses = False
            await proxy.close()
            await asyncio.gather(exchange.task, return_exceptions=True)
            if closing is not None:
                await closing
