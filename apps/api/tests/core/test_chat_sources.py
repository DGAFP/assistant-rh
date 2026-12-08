from dataclasses import replace

import pytest
from assistant_rh_api.core.models.context import ContextItem
from assistant_rh_api.core.sources import SOURCES_MARKER, AnswerStream, final_sources, with_sources


def item(**changes):
    return replace(
        ContextItem(
            "s", "Section", "Content", 0.8, "MATTE", "Guide", "https://storage.invalid/file?signed=secret", metadata={"doc_short_id": "guide"}
        ),
        **changes,
    )


def test_sources_are_ordered_final_documents_and_never_internal_capability_urls():
    internal = item()
    public = item(
        document_title="Fiche publique",
        document_url="https://www.service-public.gouv.fr/particuliers/vosdroits/F1",
        publisher="Service-Public",
        metadata={"doc_short_id": "fiche"},
    )
    sources = final_sources((internal, public, internal))
    assert [s.doc_ref for s in sources] == ["guide", "fiche"]
    assert [s.access for s in sources] == ["authenticated", "public"]
    assert sources[0].url == "" and sources[1].url == public.document_url
    content = with_sources("Réponse", sources)
    assert content == "Réponse" + SOURCES_MARKER + (
        "1. Guide — MATTE\n2. [Fiche publique](https://www.service-public.gouv.fr/particuliers/vosdroits/F1) — Service-Public"
    )
    assert with_sources("Refus", ()) == "Refus"


def test_full_document_and_section_use_same_canonical_reference():
    document_id = "00000000-0000-0000-0000-000000000001"
    sources = final_sources(
        (item(metadata={"doc_id": document_id, "doc_short_id": "short"}), item(section_id=None, metadata={"doc_id": document_id}))
    )
    assert len(sources) == 1 and sources[0].doc_ref == document_id and sources[0].document_id == document_id


@pytest.mark.parametrize("hostname", ["www.legifrance.gouv.fr", "legifrance.gouv.fr"])
def test_legifrance_uses_article_name_and_canonical_source_type(hostname):
    source = final_sources(
        (
            item(
                document_title="PISTE",
                document_url=f"https://{hostname}/codes/article_lc/LEGIARTI123",
                publisher="DGAFP (Scaleway)",
                metadata={"cid": "LEGIARTI123", "full_title": "Code général de la fonction publique", "number": "L332-1"},
            ),
        )
    )[0]
    assert source.publisher == "Légifrance"
    assert source.title == "Article L332-1 - Code général de la fonction publique"
    assert source.doc_ref == "LEGIARTI123"
    assert source.access == "public"


@pytest.mark.parametrize("hostname", ["www.service-public.fr", "www.service-public.gouv.fr"])
def test_service_public_uses_fiche_name_and_canonical_source_type(hostname):
    source = final_sources(
        (
            item(
                document_title="Congés annuels d'un agent contractuel",
                document_url=f"https://{hostname}/particuliers/vosdroits/F1",
                publisher="Service-Public (Scaleway)",
            ),
        )
    )[0]
    assert source.publisher == "Service-Public"
    assert source.title == "Congés annuels d'un agent contractuel"


@pytest.mark.parametrize("number", ["L332-1", "1"])
@pytest.mark.parametrize("template", ["Article {} — Code général de la fonction publique", "{} - Code général de la fonction publique"])
def test_legifrance_normalizes_an_existing_article_name(number, template):
    title = template.format(number)
    source = final_sources(
        (
            item(
                document_title=title,
                document_url="https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI123",
                metadata={"number": number},
            ),
        )
    )[0]
    assert source.title == f"Article {number} - Code général de la fonction publique"


@pytest.mark.parametrize("number", ["1-3", "Article 1-3", "article 1-3"])
@pytest.mark.parametrize("title", ["Décret du 17 janvier 1986", "Article 1-3 — Décret du 17 janvier 1986"])
def test_legifrance_normalizes_legacy_article_numbers_without_repeating_the_prefix(number, title):
    source = final_sources(
        (
            item(
                document_title="PISTE",
                document_url="https://www.legifrance.gouv.fr/loda/article_lc/LEGIARTI123",
                metadata={"number": number, "full_title": title},
            ),
        )
    )[0]
    assert source.title == "Article 1-3 - Décret du 17 janvier 1986"


@pytest.mark.parametrize("title", ["Article L332-1", "L332-1"])
def test_legifrance_keeps_the_number_without_a_dangling_separator_when_no_legal_title_is_available(title):
    source = final_sources(
        (item(document_title=title, document_url="https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI123", metadata={"number": "L332-1"}),)
    )[0]
    assert source.title == "Article L332-1"


def test_unsafe_public_url_does_not_override_the_source_type():
    source = final_sources((item(document_url="https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI123?signature=private"),))[0]
    assert source.publisher == "MATTE"
    assert source.access == "authenticated"


@pytest.mark.parametrize("has_sources", [False, True])
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_generated_sources_are_replaced_by_served_context_only(has_sources, newline):
    sources = final_sources((item(),)) if has_sources else ()
    body = "Réponse\n\nDeuxième paragraphe."
    generated = (body + SOURCES_MARKER + "1. [Invented](https://www.legifrance.gouv.fr/fake)" + SOURCES_MARKER + "2. Invented again").replace(
        "\n", newline
    )
    answer = with_sources(generated, sources)
    assert answer == (body + SOURCES_MARKER + "1. Guide — MATTE" if has_sources else body)
    assert with_sources(answer, sources) == answer


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_leading_generated_sources_are_removed_after_provider_whitespace_trimming(newline):
    generated = (SOURCES_MARKER + "1. [Invented](https://www.legifrance.gouv.fr/fake)").replace("\n", newline).strip()
    assert with_sources(generated, ()) == ""
    assert with_sources(generated, final_sources((item(),))) == SOURCES_MARKER + "1. Guide — MATTE"


def test_source_metadata_cannot_inject_markdown_links_or_signed_public_urls():
    sources = final_sources(
        (item(document_title="[evil](javascript:alert)\n<script>", document_url="https://www.service-public.fr/path?signature=secret"),)
    )
    markdown = with_sources("Réponse", sources)
    assert sources[0].url == "" and "<script>" not in markdown and "[evil](" not in markdown


@pytest.mark.parametrize("field", ["document_title", "full_title", "title", "heading", "publisher"])
def test_private_urls_in_source_labels_are_redacted_before_presentation(field):
    public_url = "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI123"
    label = f"Guide https://storage.invalid/file?X-Amz-Signature=PRIVATECAPABILITY et {public_url}"
    changes = {"document_title": "", "metadata": {"doc_short_id": "guide"}}
    if field in ("full_title", "title"):
        changes["metadata"][field] = label
    else:
        changes[field] = label
    sources = final_sources((item(**changes),))
    source = sources[0]
    assert source.doc_ref == "guide"
    assert (source.publisher if field == "publisher" else source.title) == f"Guide [lien privé retiré] et {public_url}"
    answer = with_sources("Réponse", sources)
    assert "PRIVATECAPABILITY" not in answer
    assert public_url.replace("_", r"\_") in answer  # Labels remain escaped Markdown text.


def test_unknown_source_reference_is_stable_and_nonempty():
    unknown = item(metadata={})
    assert final_sources((unknown,))[0].doc_ref == final_sources((unknown,))[0].doc_ref
    assert final_sources((unknown,))[0].doc_ref.startswith("source-")


@pytest.mark.parametrize(
    "url",
    [
        "https://storage.invalid/PRIVATE_CAPABILITY?X-Amz-Signature=token",
        "https://www.service-public.fr/F1?signature=PRIVATE_CAPABILITY",
        "https://www.legifrance.gouv.fr/path#PRIVATE_CAPABILITY",
        "https://user:PRIVATE_CAPABILITY@www.service-public.fr/F1",
        "http://internal/PRIVATE_CAPABILITY",
        "s3://private/PRIVATE_CAPABILITY",
        "//storage.invalid/PRIVATE_CAPABILITY",
        "storage.invalid/file?X-Amz-Signature=PRIVATE_CAPABILITY",
        "storage.invalid:8443/file?signature=PRIVATE_CAPABILITY",
        "127.0.0.1/private/PRIVATE_CAPABILITY",
        "https://[::1]/PRIVATE_CAPABILITY",
        "https://storage.invalid/file(PRIVATE_CAPABILITY).pdf",
        "https://storage.invalid/file((PRIVATE_CAPABILITY)).pdf",
    ],
)
@pytest.mark.parametrize("template", ["Voir {}.", "[guide]({})", "<{}>", '<a href="{}">guide</a>', "[guide]: {}", "`{}`"])
@pytest.mark.parametrize("has_sources", [False, True])
def test_generated_links_follow_the_same_allowlist_even_without_sources(url, template, has_sources):
    answer = with_sources(template.format(url), final_sources((item(),)) if has_sources else ())
    assert "PRIVATE_CAPABILITY" not in answer
    assert "lien privé retiré" in answer


@pytest.mark.parametrize(
    "url",
    [
        "https://www.service-public.gouv.fr/particuliers/vosdroits/F1",
        "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI123",
        "https://www.service-public.fr/F1(foo(bar))",
    ],
)
def test_generated_public_links_and_surrounding_text_are_preserved(url):
    answer = f"Voir [la référence]({url}), puis <{url}> ou {url}."
    assert with_sources(answer, ()) == answer


def test_adjacent_private_link_cannot_borrow_a_public_hostname():
    answer = "[public](https://www.service-public.fr/F1),[interne](https://storage.invalid/PRIVATE_CAPABILITY)"
    assert "PRIVATE_CAPABILITY" not in with_sources(answer, ())


@pytest.mark.parametrize("separator", ["", ",", "; "])
@pytest.mark.parametrize("private_index", [None, 0, 1])
def test_adjacent_links_are_redacted_individually(separator, private_index):
    urls = ["https://www.service-public.fr/F1", "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI123"]
    expected_urls = urls.copy()
    if private_index is not None:
        urls[private_index] = "storage.invalid/file?X-Amz-Signature=PRIVATE_CAPABILITY"
        expected_urls[private_index] = "[lien privé retiré]"
    answer = separator.join(f"[{index}]({url})" for index, url in enumerate(urls))
    expected = separator.join(f"[{index}]({url})" for index, url in enumerate(expected_urls))
    assert with_sources(answer, ()) == expected


def test_filenames_versions_and_normal_prose_are_not_links():
    answer = "Lire config.json et guide.pdf avec Python 3.12. Le délai est de 2.5 jours."
    assert with_sources(answer, ()) == answer


@pytest.mark.parametrize(
    "text",
    [
        "Réponse sans lien.\r\n\r\nSuite.\rFin.",
        "Voir [guide](https://storage.invalid/file?signature=PRIVATE) et la suite.",
        "Lire storage.invalid/file?signature=PRIVATE et `guide.pdf`.",
        "[public](https://www.service-public.fr/F1),[interne](s3://private/PRIVATE)",
        "[public](https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI123).",
        "Réponse" + SOURCES_MARKER + "1. Invented source",
        SOURCES_MARKER.strip("\n") + "\n1. Invented source",
        "Réponse" + SOURCES_MARKER.replace("\n", "\r\n") + "1. Invented source",
        "Réponse" + SOURCES_MARKER.replace("\n", "\r") + "1. Invented source",
        "Réponse\n---\n**Sources :**\nThis is not the reserved marker.",
        "Réponse" + SOURCES_MARKER[:-1],
    ],
)
def test_stream_answer_policy_matches_whole_answer_at_every_split(text):
    expected = with_sources(text, ())
    for split in range(len(text) + 1):
        answer = AnswerStream()
        actual = answer.feed(text[:split]) + answer.feed(text[split:]) + answer.feed("", final=True)
        assert actual == expected, split
    answer = AnswerStream()
    assert "".join(answer.feed(character) for character in text) + answer.feed("", final=True) == expected


def test_stream_emits_completed_text_but_holds_unfinished_url_and_sources_marker():
    answer = AnswerStream()
    assert answer.feed("Réponse ") == "Réponse "
    assert answer.feed("https://www.service-public.fr/F1") == ""
    assert answer.feed("?signature=PRIVATE") == ""
    assert answer.feed(" ensuite ") == "[lien privé retiré] ensuite "
    assert answer.feed("\n\n---\n**Sources :**") == ""
    assert answer.feed("\n1. Invented source") == ""
    assert answer.feed("", final=True) == ""


def test_final_sources_includes_cited_cgfp_legislative_legal_references():
    fiche = item(
        document_title="Congés annuels d'un agent contractuel",
        document_url="https://www.service-public.gouv.fr/particuliers/vosdroits/F1",
        publisher="Service-Public",
        metadata={"doc_short_id": "fiche-sp"},
        references_juridiques=(
            {
                "number": "L512-1",
                "cid": "LEGIARTI000044421001",
                "url": "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000044421001",
                "title": "Code général de la fonction publique",
            },
            {
                "number": "L512-2",
                "cid": "LEGIARTI000044421002",
                "url": "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000044421002",
                "title": "Code général de la fonction publique",
            },
            {
                "number": "L512-3",
                "cid": "LEGIARTI000044421003",
                "url": "https://private.invalid/codes/article_lc/LEGIARTI000044421003",
                "title": "Code général de la fonction publique",
            },
        ),
    )
    answer = "En application de l'article L. 512-1 du CGFP, l'agent bénéficie de congés. Voir aussi L. 512-3."
    sources = final_sources((fiche,), answer=answer)
    assert [s.doc_ref for s in sources] == ["fiche-sp", "LEGIARTI000044421001"]
    assert sources[1].publisher == "Légifrance"
    assert sources[1].title == "Article L512-1 - Code général de la fonction publique"
    assert sources[1].url == "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000044421001"
    assert sources[1].access == "public"


def test_final_sources_deduplicates_legal_reference_already_in_direct_items():
    direct_legifrance = item(
        document_title="PISTE",
        document_url="https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000044421001",
        publisher="DGAFP",
        metadata={"cid": "LEGIARTI000044421001", "full_title": "Code général de la fonction publique", "number": "L512-1"},
    )
    fiche = item(
        document_title="Fiche SP",
        document_url="https://www.service-public.gouv.fr/particuliers/vosdroits/F1",
        publisher="Service-Public",
        metadata={"doc_short_id": "fiche-sp"},
        references_juridiques=(
            {
                "number": "L512-1",
                "cid": "LEGIARTI000044421001",
                "url": "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000044421001",
                "title": "Code général de la fonction publique",
            },
        ),
    )
    sources = final_sources((direct_legifrance, fiche), answer="Selon l'article L512-1 du CGFP.")
    assert [s.doc_ref for s in sources] == ["LEGIARTI000044421001", "fiche-sp"]


def test_final_sources_deduplicates_uuid_direct_item_and_avoids_short_code_false_positives():
    direct_legifrance = item(
        document_title="PISTE",
        document_url="https://legifrance.gouv.fr/codes/article_lc/LEGIARTI000044421001/",
        publisher="DGAFP",
        metadata={
            "doc_id": "00000000-0000-0000-0000-000000000042",
            "cid": "LEGIARTI000044421001",
            "full_title": "Code général de la fonction publique",
            "number": "L512-1",
        },
    )
    fiche = item(
        document_title="Fiche SP",
        document_url="https://www.service-public.gouv.fr/particuliers/vosdroits/F1",
        publisher="Service-Public",
        metadata={"doc_short_id": "fiche-sp"},
        references_juridiques=(
            {
                "number": "L512-1",
                "cid": "LEGIARTI000044421001",
                "url": "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000044421001",
                "title": "Code général de la fonction publique",
            },
            {
                "number": "A1",
                "cid": "LEGIARTI000099999999",
                "url": "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000099999999",
                "title": "Code quelconque",
            },
            {
                "number": "L512-1 bis",
                "cid": "LEGIARTI000044421099",
                "url": "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000044421099",
                "title": "Code général de la fonction publique",
            },
        ),
    )
    sources = final_sources((direct_legifrance, fiche), answer="Selon L. 512\u20111 et L. 512-1 bis, l'agent a 1 mois de délai.")
    assert [s.doc_ref for s in sources] == ["00000000-0000-0000-0000-000000000042", "fiche-sp", "LEGIARTI000044421099"]


def test_final_sources_includes_service_public_titre_only_legifrance_references():
    fiche = item(
        document_title="Recrutement d'un contractuel",
        document_url="https://www.service-public.gouv.fr/particuliers/vosdroits/F14012",
        publisher="Service-Public",
        metadata={"doc_short_id": "F14012"},
        references_juridiques=(
            {
                "url": "https://www.legifrance.gouv.fr/codes/section_lc/LEGITEXT000044416551/LEGISCTA000044421542/",
                "type": "Texte de référence",
                "titre": "Code général de la fonction publique : articles L311-1 à L311-3",
                "complement": "Conditions générales d'accès",
            },
            {
                "url": "https://www.legifrance.gouv.fr/loda/id/JORFTEXT000000699956/",
                "type": "Texte de référence",
                "titre": "Décret n° 86-83 du 17 janvier 1986 relatif aux agents contractuels de l'État",
            },
            {
                "url": "https://www.legifrance.gouv.fr/codes/article_lc/LEGIARTI000044426799/",
                "type": "Texte de référence",
                "titre": "Code général de la fonction publique : article L999-9",
            },
            {
                "url": "https://www.legifrance.gouv.fr/codes/section_lc/LEGITEXT000044416551/LEGISCTA000044429999/",
                "type": "Texte de référence",
                "titre": "Code général de la fonction publique : articles L311-1 à L312-5",
            },
            {
                "url": "https://www.legifrance.gouv.fr/loda/id/JORFTEXT000099999999/",
                "type": "Texte de référence",
                "titre": "Décret n° 2025-01 du 2 janvier 2025",
            },
        ),
    )
    answer = "En application de l'article L.\xa0311-2 du CGFP et du décret n°86-83, applicable au 2025-01-15 (et non L311-4)."
    sources = final_sources((fiche,), answer=answer)
    assert [s.publisher for s in sources] == ["Service-Public", "Légifrance", "Légifrance"]
    assert sources[1].doc_ref == "LEGISCTA000044421542"
    assert sources[1].title == "Code général de la fonction publique : articles L311-1 à L311-3"
    assert "86-83" in sources[2].title
