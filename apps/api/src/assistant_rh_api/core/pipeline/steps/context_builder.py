"""C4 context budget, whole documents, triangulation and legal references."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any, Dict, List, Set, cast

from assistant_rh_api.core.errors import DatabaseConflict, DatabaseFailure, DatabaseUnavailable
from assistant_rh_api.core.models.context import AggregatedSection, ContextBuildDiagnostics, ContextBuildResult, ContextItem, estimate_tokens
from assistant_rh_api.core.models.rag_configuration import ContextBuildConfig
from assistant_rh_api.core.models.retrieval import LegalReference
from assistant_rh_api.core.pipeline.steps.legal_references import (
    ArticleCitation,
    article_id_from_url,
    cited_articles,
    normalize_number,
    number_variants,
    resolve_article,
    structured_articles,
)
from assistant_rh_api.core.ports.retrieval import ContentStorePort


def thaw(value: Any) -> Any:
    """Render immutable JSON with the historical dict/list representation."""
    if isinstance(value, Mapping):
        return {key: thaw(child) for key, child in value.items()}
    if isinstance(value, (tuple, list)):
        return [thaw(child) for child in value]
    return value


class ContextBuilder:
    """
    Build the final context for the LLM generator from ranked sections.

    Strategy:
      1. If the top document is small (< ``doc_entire_threshold`` tokens),
         include **all its sections** up to ``max_full_docs``.
      2. Fill remaining budget with the highest-scored individual sections.
      3. **Triangulation**: always inject at least ``triangulation_sections``
         sections from publishers *other* than the top one.
      4. Append legal references cited inside the selected sections.
    """

    def __init__(self, config: ContextBuildConfig, content_store: ContentStorePort):
        self.config = config
        self.content_store = content_store

    async def build(self, sections: Sequence[AggregatedSection], *, ministry: str | None = None, question: str = "") -> ContextBuildResult:
        sections = tuple(sections)
        if not sections:
            return ContextBuildResult((), {}, ContextBuildDiagnostics(token_budget=self.config.get_token_budget()))
        store_errors: list[str] = []

        budget = self.config.get_token_budget()
        max_full_docs = self.config.get_max_full_docs()
        doc_threshold = self.config.get_doc_entire_threshold()
        max_sections = self.config.get_max_sections()
        refs_budget = self.config.get_legal_refs_budget()

        selected: List[ContextItem] = []
        used_ids: Set[str] = set()
        tokens_used = 0
        full_doc_count = 0

        # Group by document (only sections that have a document_id). Sections
        # without a document_id are picked up by the Step-2 loop directly.
        by_doc: Dict[str, List[AggregatedSection]] = defaultdict(list)
        for s in sections:
            if s.document_id:
                by_doc[str(s.document_id)].append(s)

        # Sort doc groups by best section score (descending); compute the max
        # once and reuse it (used both for sort and for the inner gate).
        doc_max_score: Dict[str, float] = {doc_id: max((s.score or 0.0) for s in secs) for doc_id, secs in by_doc.items()}
        sorted_docs = sorted(by_doc.items(), key=lambda kv: doc_max_score[kv[0]], reverse=True)

        def _section_key(s: AggregatedSection) -> str:
            # Unique-and-stable across both loops. `id(s)` is fine because the
            # input list is stable for the lifetime of this build().
            return s.section_id or s.heading or f"_obj_{id(s)}"

        # Step 1 – doc-entire for small documents. We always include qualifying
        # small docs (within budget and the max_full_docs cap); the original
        # legifrance-q2 ordering bug is fixed by the score-sort at the end of
        # Step 2 below, not by suppressing doc-entires here.
        for doc_id, doc_sections in sorted_docs:
            if full_doc_count >= max_full_docs:
                break
            doc_token_count = cast(int, doc_sections[0].metadata.get("doc_token_count", 0) or 0)
            if doc_token_count <= 0 or doc_token_count > doc_threshold:
                continue
            if tokens_used + doc_token_count > budget:
                continue

            doc_row = await self._load_full_document(doc_id, store_errors, ministry)
            if not doc_row or not doc_row.get("doc_markdown"):
                continue

            item = self._full_doc_to_item(doc_row, doc_sections)
            item = replace(item, metadata={**item.metadata, "is_doc_entire": True})
            # ContextItem.score on a doc-entire reflects the best section score
            # of its constituents, so the post-Step-2 sort places it correctly.
            item = replace(item, score=doc_max_score[doc_id])
            selected.append(item)
            for s in doc_sections:
                used_ids.add(_section_key(s))
            tokens_used += item.token_estimate
            full_doc_count += 1

        # Step 2 – fill with top individual sections (from selector/reranker order)
        for s in sections:
            key = _section_key(s)
            if key in used_ids:
                continue
            item = self._section_to_item(s)
            if tokens_used + item.token_estimate > budget:
                continue
            if len(selected) >= max_sections:
                break
            selected.append(item)
            used_ids.add(key)
            tokens_used += item.token_estimate

        # The sort key puts highest-scoring items first; on exact score ties,
        # standalone chunks beat doc-entires (promotion intent from review
        # finding #7) and Python's stable sort preserves retrieval order for
        # the remaining ties.
        def _sort_key(item):
            return (-(item.score or 0.0), 1 if item.metadata.get("is_doc_entire") else 0)

        # Determine the "primary publisher" for triangulation BEFORE appending —
        # use the highest-scored section in the input rather than `selected[0]`
        # so triangulation depends on the data, not on insertion ordering.
        primary_publisher = None
        if sections:
            top_section = max(sections, key=lambda s: s.score or 0.0)
            primary_publisher = top_section.publisher

        # Step 3 – triangulation (ignores budget to guarantee publisher diversity)
        tri_added = 0
        for s in sections:
            if tri_added >= self.config.triangulation_sections:
                break
            if s.publisher == primary_publisher:
                continue
            key = _section_key(s)
            if key in used_ids:
                continue
            item = self._section_to_item(s)
            item = replace(item, metadata={**item.metadata, "is_triangulation": True})
            selected.append(item)
            used_ids.add(key)
            tokens_used += item.token_estimate
            tri_added += 1

        # Single sort at the very end so triangulation items participate in the
        # final ordering — the LLM always sees the strongest evidence first,
        # regardless of which step contributed each item.
        selected.sort(key=_sort_key)

        # Step 4 – resolve legal references from rag_chunks_dgafp and inject
        refs_tokens = 0
        entries = tuple(ref for item in selected for ref in self._reference_entries(item.references_juridiques))
        all_ref_numbers = tuple(dict.fromkeys(str(ref["number"]) for ref in entries if ref.get("number")))
        citations = ()
        if refs_budget > 0:
            citations = tuple(dict.fromkeys((
                *(citation for text in (question, *(item.content for item in selected)) for citation in cited_articles(text)),
                *(citation for entry in entries for citation in structured_articles(entry)),
            )))
        numbers = tuple(dict.fromkeys((*all_ref_numbers, *(number for c in citations if c.number for number in number_variants(c.number)))))
        identifiers = tuple(dict.fromkeys(c.identifier for c in citations if c.identifier))
        references = await self._load_references(numbers, identifiers, store_errors)
        by_number: dict[str, list[LegalReference]] = defaultdict(list)
        for ref in references:
            by_number[normalize_number(ref.number)].append(ref)
        resolved = {
            citation: article
            for citation in citations
            if (article := resolve_article(citation, references if citation.identifier else by_number.get(citation.number, ()))) is not None
        }
        cid_map = {
            number: self._reference_metadata(matches[0])
            for number in dict.fromkeys(str(ref["number"]) for ref in entries if ref.get("number") and not structured_articles(ref))
            if len(matches := [ref for ref in by_number.get(normalize_number(number), ()) if ref.cid and ref.in_force]) == 1
        }

        # Allocate the legal-refs budget primary-content-first: triangulation
        # items are publisher-diversity fillers and must not consume refs_budget
        # ahead of the answer-bearing primary sources, even when they outscore
        # them. Stable sort preserves the score order within each group, so the
        # prompt order (``selected``) is untouched — only the refs pass reorders.
        refs_order = sorted(range(len(selected)), key=lambda index: bool(selected[index].metadata.get("is_triangulation")))
        for index in refs_order:
            item = selected[index]
            if item.references_juridiques and refs_tokens < refs_budget:
                item = self._enrich_refs_with_cid(item, cid_map, resolved)
                selected[index] = item
                ref_text = self._format_references(item.references_juridiques)
                ref_tokens = estimate_tokens(ref_text)
                if refs_tokens + ref_tokens <= refs_budget:
                    selected[index] = replace(
                        item,
                        content=item.content + f"\n\n---\nReferences juridiques :\n{ref_text}",
                        token_estimate=item.token_estimate + ref_tokens,
                    )
                    tokens_used += ref_tokens
                    refs_tokens += ref_tokens

        # Serve the exact article alongside the guide that cited it.
        served_cids = {item.metadata.get("cid") for item in selected}
        served_urls = {item.document_url for item in selected}
        for ref in dict.fromkeys(resolved.values()):
            if len(selected) >= max_sections:
                break
            ref_tokens = estimate_tokens(ref.text)
            if (
                ref.cid in served_cids
                or ref.url in served_urls
                or not ref.text.strip()
                or refs_tokens + ref_tokens > refs_budget
                or tokens_used + ref_tokens > budget
            ):
                continue
            number = ref.number.strip()
            heading = f"Article {number}" if number else f"Article {article_id_from_url(ref.url)}"
            selected.append(
                ContextItem(
                    section_id=None,
                    heading=heading,
                    content=ref.text,
                    score=0.0,
                    publisher="Légifrance",
                    document_title=f"{heading} - {ref.title}" if ref.title else heading,
                    document_url=ref.url,
                    token_estimate=ref_tokens,
                    metadata={"number": number, "cid": ref.cid, "full_title": ref.title},
                )
            )
            served_cids.add(ref.cid)
            served_urls.add(ref.url)
            cid_map.setdefault(number or ref.cid, self._reference_metadata(ref))
            tokens_used += ref_tokens
            refs_tokens += ref_tokens

        return ContextBuildResult(
            tuple(selected),
            cid_map,
            ContextBuildDiagnostics(tokens_used, budget, full_doc_count, tri_added, refs_tokens, tuple(store_errors)),
        )

    async def _load_full_document(self, doc_id: str, errors: list[str], ministry: str | None) -> dict | None:
        try:
            documents = await self.content_store.documents((doc_id,), ministry=ministry)
        except (DatabaseUnavailable, DatabaseFailure, DatabaseConflict) as exc:
            errors.append(exc.code)
            return None
        doc = next((doc for doc in documents if doc.doc_id == doc_id), None)
        if doc is None:
            return None
        return {
            "doc_id": doc.doc_id,
            "title": doc.title,
            "source_url": doc.url,
            "publisher": doc.publisher,
            "doc_markdown": doc.markdown,
            "token_count": doc.token_count,
        }

    def _full_doc_to_item(self, doc_row: dict, matched_sections: List[AggregatedSection]) -> ContextItem:
        """Convert a rag_documents row into a single ContextItem with the full document content."""
        best_score = max((s.score for s in matched_sections), default=0.0)
        all_refs = []
        for s in matched_sections:
            if s.references_juridiques:
                all_refs.append(s.references_juridiques)
        return ContextItem(
            section_id=None,
            heading=doc_row.get("title", ""),
            content=doc_row.get("doc_markdown", ""),
            score=best_score,
            publisher=doc_row.get("publisher", ""),
            document_title=doc_row.get("title", ""),
            document_url=doc_row.get("source_url"),
            references_juridiques=all_refs[0] if all_refs else None,
            token_estimate=doc_row.get("token_count") or estimate_tokens(doc_row.get("doc_markdown", "")),
            metadata={
                "doc_id": str(doc_row.get("doc_id", "")),
                "doc_title": doc_row.get("title", ""),
                "doc_url": doc_row.get("source_url"),
                "doc_publisher": doc_row.get("publisher", ""),
                "doc_token_count": doc_row.get("token_count", 0),
            },
        )

    def _section_to_item(self, s: AggregatedSection) -> ContextItem:
        return ContextItem(
            section_id=s.section_id,
            heading=s.heading,
            content=s.markdown,
            score=s.score,
            publisher=s.publisher,
            document_title=cast(str | None, s.metadata.get("doc_title", "")),
            document_url=cast(str | None, s.metadata.get("doc_url")),
            references_juridiques=s.references_juridiques,
            token_estimate=s.token_estimate,
            metadata=s.metadata,
        )

    @staticmethod
    def _reference_entries(value: Any) -> tuple[dict, ...]:
        refs = thaw(value)
        if isinstance(refs, str):
            try:
                refs = json.loads(refs)
            except ValueError:
                return ()
        return tuple(ref for ref in refs if isinstance(ref, dict)) if isinstance(refs, list) else ((refs,) if isinstance(refs, dict) else ())

    async def _load_references(self, numbers: tuple[str, ...], identifiers: tuple[str, ...], errors: list[str]) -> tuple[LegalReference, ...]:
        if not numbers and not identifiers:
            return ()
        try:
            return await self.content_store.references(numbers, identifiers=identifiers)
        except (DatabaseUnavailable, DatabaseFailure, DatabaseConflict) as exc:
            errors.append(exc.code)
            return ()

    @staticmethod
    def _reference_metadata(article: LegalReference) -> dict[str, str]:
        return {"cid": article.cid, "url": article.url, "title": article.title}

    @staticmethod
    def _enrich_refs_with_cid(
        item: ContextItem, cid_map: Dict[str, Dict[str, str]], resolved: dict[ArticleCitation, LegalReference],
    ) -> ContextItem:
        """Add cid/url to references_juridiques entries if found in cid_map."""
        refs = thaw(item.references_juridiques)
        if not refs:
            return item
        if isinstance(refs, str):
            try:
                refs = json.loads(refs)
            except (ValueError, json.JSONDecodeError):
                return item
        if isinstance(refs, list):
            for r in refs:
                if not isinstance(r, dict):
                    continue
                citations = structured_articles(r)
                if citations:
                    articles = {resolved[citation] for citation in citations if citation in resolved}
                    match = ContextBuilder._reference_metadata(articles.pop()) if len(articles) == 1 else None
                else:
                    match = cid_map.get(r.get("number"))
                if match is None:
                    continue
                if any(r.get(key) and r[key] != match[key] for key in ("cid", "url", "title")):
                    continue
                r.update({key: value for key, value in match.items() if not r.get(key)})
            return replace(item, references_juridiques=tuple(refs))
        return item

    @staticmethod
    def _format_references(refs) -> str:
        refs = thaw(refs)
        if isinstance(refs, str):
            return refs
        if isinstance(refs, dict):
            lines = []
            for key, val in refs.items():
                lines.append(f"- {key}: {val}")
            return "\n".join(lines)
        if isinstance(refs, list):
            return "\n".join(f"- {r}" for r in refs)
        return str(refs)
