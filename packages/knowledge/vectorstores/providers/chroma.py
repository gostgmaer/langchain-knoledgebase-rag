# Optional backend: needs the `chroma` extra (`uv sync --extra chroma`).
from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.domain.models.document import Document
from packages.domain.models.document_chunk import DocumentChunk
from packages.domain.models.embedding import Embedding
from packages.knowledge.vectorstores.base import BaseVectorStore
from packages.knowledge.vectorstores.providers.pgvector import retrievable_document
from packages.knowledge.vectorstores.schema import (
    SearchFilter,
    SearchOptions,
    SearchResult,
)

if TYPE_CHECKING:
    import chromadb
    from chromadb.api.models.Collection import Collection

# Chroma cannot filter by who may read a document, so more is fetched until enough of it is allowed.
_MAX_CANDIDATES = 5000


class ChromaVectorStore(BaseVectorStore):
    """
    ChromaDB Vector Store implementation.
    """

    def __init__(
        self,
        client: chromadb.ClientAPI,
        collection_name: str,
        session: AsyncSession,
    ) -> None:

        self.client = client
        self.session = session

        self.collection: Collection = (
            self.client.get_or_create_collection(
                name=collection_name,
                metadata={
                    "hnsw:space": "cosine",
                },
            )
        )

    async def _readable(self, metadatas: list, filters: SearchFilter) -> set[str]:
        """Which of these chunks' documents the caller may see: the same rules as PostgresVectorStore."""
        ids = {UUID(m["document_id"]) for m in metadatas if m and m.get("document_id")}
        if not ids:
            return set()
        rows = await self.session.scalars(
            select(Document.id).where(
                Document.id.in_(ids), Document.tenant_id == filters.tenant_id, retrievable_document(filters)
            )
        )
        return {str(document_id) for document_id in rows}

    async def similarity_search(
        self,
        query_embedding: list[float],
        *,
        filters: SearchFilter,
        options: SearchOptions | None = None,
    ) -> list[SearchResult]:

        options = options or SearchOptions()

        conditions: list[dict[str, object]] = [
            {"tenant_id": str(filters.tenant_id)},
            {"model_profile_id": str(filters.model_profile_id)},
        ]

        if filters.document_id:
            conditions.append({"document_id": str(filters.document_id)})

        if filters.metadata:
            conditions.extend(
                {key: value} for key, value in filters.metadata.items()
            )

        where = {"$and": conditions} if len(conditions) > 1 else conditions[0]

        wanted = options.limit
        while True:
            results = self.collection.query(
                query_embeddings=[query_embedding],
                n_results=wanted,
                where=where,
                include=[
                    "metadatas",
                    "distances",
                    "documents",
                ],
            )
            metadatas = results.get("metadatas", [[]])[0]
            readable = await self._readable(metadatas, filters)
            allowed = sum(1 for m in metadatas if m and m.get("document_id") in readable)
            if allowed >= options.limit or len(metadatas) < wanted or wanted >= _MAX_CANDIDATES:
                break
            wanted = min(wanted * 4, _MAX_CANDIDATES)

        search_results: list[SearchResult] = []

        ids = results.get("ids", [[]])[0]
        distances = results.get("distances", [[]])[0]
        contents = results.get("documents", [[]])[0]

        for index, chunk_id in enumerate(ids):

            metadata = metadatas[index] or {}

            if metadata.get("document_id") not in readable:
                continue

            distance = float(distances[index])

            similarity = 1 - distance

            if (
                options.score_threshold is not None
                and similarity < options.score_threshold
            ):
                continue

            content = contents[index] if index < len(contents) else ""

            chunk = DocumentChunk(
                id=UUID(chunk_id),
                tenant_id=UUID(metadata["tenant_id"]),
                document_id=UUID(metadata.get("document_id", chunk_id)),
                chunk_index=int(metadata.get("chunk_index", 0)),
                section=metadata.get("section"),
                page_number=metadata.get("page_number"),
                content=content,
                token_count=int(metadata.get("token_count", 0)),
                character_count=len(content),
                metadata_=metadata,
            )

            search_results.append(
                SearchResult(
                    chunk=chunk,
                    score=similarity,
                )
            )

        return search_results[: options.limit]

    async def list_chunks(
        self,
        *,
        filters: SearchFilter,
        limit: int = 500,
    ) -> list[SearchResult]:

        conditions: list[dict[str, object]] = [
            {"tenant_id": str(filters.tenant_id)},
            {"model_profile_id": str(filters.model_profile_id)},
        ]

        if filters.document_id:
            conditions.append({"document_id": str(filters.document_id)})

        if filters.metadata:
            conditions.extend(
                {key: value} for key, value in filters.metadata.items()
            )

        where = {"$and": conditions} if len(conditions) > 1 else conditions[0]

        results = self.collection.get(
            where=where,
            limit=_MAX_CANDIDATES,
            include=[
                "metadatas",
                "documents",
            ],
        )

        search_results: list[SearchResult] = []

        ids = results.get("ids", [])
        metadatas = results.get("metadatas", [])
        contents = results.get("documents", [])
        readable = await self._readable(metadatas, filters)

        for index, chunk_id in enumerate(ids):

            metadata = metadatas[index] or {}
            if metadata.get("document_id") not in readable:
                continue
            content = contents[index] if index < len(contents) else ""

            chunk = DocumentChunk(
                id=UUID(chunk_id),
                tenant_id=UUID(metadata["tenant_id"]),
                document_id=UUID(metadata.get("document_id", chunk_id)),
                chunk_index=int(metadata.get("chunk_index", 0)),
                section=metadata.get("section"),
                page_number=metadata.get("page_number"),
                content=content,
                token_count=int(metadata.get("token_count", 0)),
                character_count=len(content),
                metadata_=metadata,
            )

            search_results.append(
                SearchResult(
                    chunk=chunk,
                    score=0.0,
                )
            )

        return search_results[:limit]

    async def list_all_document_refs(
        self,
        limit: int = 100_000,
    ) -> list[tuple[UUID, UUID]]:
        """
        Distinct (tenant_id, document_id) pairs across the WHOLE
        collection, with no tenant/model_profile filter. Chroma-
        specific — not part of `BaseVectorStore`'s interface, since
        `PostgresVectorStore`'s orphans are already prevented by
        `ondelete="CASCADE"` and don't need this.

        Cleanup Jobs' orphan sweep (docs/mvpRAG.md v1.1) needs this
        rather than deriving candidate tenants from Postgres's own
        `documents` table: a tenant whose *only* document's Postgres
        row is itself the orphan wouldn't appear in that table at all
        — confirmed live, this was the actual bug in an earlier
        version of the sweep that iterated tenant x model_profile
        using `DocumentRepository.list_distinct_tenant_ids()`.
        """

        results = self.collection.get(limit=limit, include=["metadatas"])

        refs: set[tuple[UUID, UUID]] = set()

        for metadata in results.get("metadatas", []) or []:
            metadata = metadata or {}
            tenant_id = metadata.get("tenant_id")
            document_id = metadata.get("document_id")

            if tenant_id and document_id:
                refs.add((UUID(tenant_id), UUID(document_id)))

        return list(refs)

    async def add(
        self,
        embedding: Embedding,
        *,
        representation_type: str | None = None,
    ) -> None:

        chunk = embedding.chunk

        metadata: dict[str, str | int] = {
            "tenant_id": str(embedding.tenant_id),
            "model_profile_id": str(embedding.model_profile_id),
            "document_id": str(chunk.document_id) if chunk else "",
            "chunk_index": chunk.chunk_index if chunk else 0,
        }

        # Left unset for ordinary chunks (backward-compatible with
        # everything already ingested before Multi Vector Retriever
        # existed, docs/mvpRAG.md v2.0) — only the synthetic
        # document-summary entry IngestionPipeline._store_summary_
        # representation() creates ever passes this, and consumers
        # check for its presence/value rather than assuming every
        # chunk has one.
        if representation_type is not None:
            metadata["representation_type"] = representation_type

        # Already computed at chunk-creation time (IngestionPipeline._embed())
        # but never propagated into Chroma until now — Self Query and
        # Parent Document Retriever (docs/mvpRAG.md v2.0) both need real
        # metadata to filter/group on. Chroma rejects None values in
        # metadata dicts, so these are only included when actually set,
        # not written as null.
        #
        # `section_lower` is a separate shadow field, not just `section`
        # normalized in place: Chroma's `where` equality is exact-match,
        # case-sensitive, and Self Query Retriever's filter values come
        # from free-form LLM extraction of natural language (a user
        # asking about the "specifications" section, lowercase, when
        # the real heading is "Specifications") — confirmed live this
        # produced zero results before this field existed. Parent
        # Document Retriever doesn't have this problem (it re-queries
        # using an already-matched chunk's own exact `section` value,
        # no LLM involved), so `section` itself stays original-case for
        # that and for display.
        if chunk and chunk.section is not None:
            metadata["section"] = chunk.section
            metadata["section_lower"] = chunk.section.lower()

        if chunk and chunk.page_number is not None:
            metadata["page_number"] = chunk.page_number

        self.collection.add(
            ids=[str(embedding.chunk_id)],
            embeddings=[embedding.vector],
            documents=[chunk.content if chunk else ""],
            metadatas=[metadata],
        )

    async def add_many(
        self,
        embeddings: list[Embedding],
    ) -> None:

        for embedding in embeddings:
            await self.add(embedding)

    async def delete_chunk(
        self,
        tenant_id: UUID,
        chunk_id: UUID,
    ) -> int:

        existing = self.collection.get(
            ids=[str(chunk_id)],
            where={"tenant_id": str(tenant_id)},
            include=[],
        )

        if not existing["ids"]:
            return 0

        self.collection.delete(ids=[str(chunk_id)])

        return len(existing["ids"])

    async def delete_document(
        self,
        tenant_id: UUID,
        document_id: UUID,
    ) -> int:

        existing = self.collection.get(
            where={
                "$and": [
                    {"tenant_id": str(tenant_id)},
                    {"document_id": str(document_id)},
                ]
            },
            include=[],
        )

        if not existing["ids"]:
            return 0

        self.collection.delete(ids=existing["ids"])

        return len(existing["ids"])

    async def clear(
        self,
        tenant_id: UUID,
    ) -> int:

        existing = self.collection.get(
            where={"tenant_id": str(tenant_id)},
            include=[],
        )

        if not existing["ids"]:
            return 0

        self.collection.delete(ids=existing["ids"])

        return len(existing["ids"])

    async def mmr_search(
        self,
        query_embedding: list[float],
        *,
        filters: SearchFilter,
        options: SearchOptions | None = None,
    ) -> list[SearchResult]:

        raise NotImplementedError(
            "MMR search is not implemented."
        )

    async def count(
        self,
        tenant_id: UUID,
    ) -> int:

        results = self.collection.get(
            where={
                "tenant_id": str(tenant_id),
            },
            include=[],
        )

        return len(results["ids"])

    async def exists(
        self,
        tenant_id: UUID,
        chunk_id: UUID,
    ) -> bool:

        results = self.collection.get(
            ids=[str(chunk_id)],
            where={
                "tenant_id": str(tenant_id),
            },
            include=[],
        )

        return len(results["ids"]) > 0
