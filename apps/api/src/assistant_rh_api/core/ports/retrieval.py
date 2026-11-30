"""Retrieval boundaries; adapters own I/O and lifecycle state."""

from typing import Protocol

from assistant_rh_api.core.models.retrieval import Document, LegalReference, RawChunk, SearchRequest, Section


class SearchPort(Protocol):
    async def search(self, request: SearchRequest) -> tuple[RawChunk, ...]: ...

    async def hybrid_candidates(self, request: SearchRequest) -> tuple[tuple[RawChunk, ...], tuple[RawChunk, ...]]:
        """Return vector and lexical lanes from the same storage snapshot."""
        ...


class ContentStorePort(Protocol):
    async def documents(self, ids: tuple[str, ...], *, ministry: str | None = None) -> tuple[Document, ...]: ...
    async def sections(self, ids: tuple[str, ...], *, ministry: str | None = None) -> tuple[Section, ...]: ...
    async def references(self, numbers: tuple[str, ...]) -> tuple[LegalReference, ...]: ...
    async def chunks(self, source: str, ids: tuple[str, ...]) -> tuple[RawChunk, ...]: ...


class ArticleStorePort(Protocol):
    async def find(
        self, numbers: tuple[str, ...], *, identifiers: tuple[str, ...] = (), cids: tuple[str, ...] = (),
    ) -> tuple[LegalReference, ...]: ...
