# Document repository
# Document chunk repository
from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from packages.domain.enums.document_status import DocumentStatus
from packages.domain.models.document import Document
from packages.infrastructure.repositories.base import BaseRepository


class DocumentRepository(BaseRepository[Document]):
    """Repository for Document entities."""

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(Document, session)

    async def get_by_filename(
        self,
        filename: str,
    ) -> Document | None:
        """Return a document by filename."""
        stmt = (
            select(Document)
            .where(Document.file_name == filename)
        )

        return await self.scalar(stmt)

    async def get_by_checksum(
        self,
        knowledge_base_id: UUID,
        checksum: str,
    ) -> Document | None:
        """
        Return a document by content checksum, scoped to a knowledge
        base. Used to detect a re-upload of unchanged content so
        ingestion can skip re-embedding it.
        """
        stmt = (
            select(Document)
            .where(
                Document.knowledge_base_id == knowledge_base_id,
                Document.checksum == checksum,
                # A failed attempt must not block a retry, and a superseded version must not
                # swallow a re-upload of its old content (that is a new version, not a duplicate).
                Document.is_current.is_(True),
                Document.status != DocumentStatus.FAILED,
            )
        )

        return await self.scalar(stmt)

    async def get_current_by_source_external(
        self,
        tenant_id: UUID,
        source_id: UUID,
        external_id: str,
    ) -> Document | None:
        """The live version of one external item (archived counts: a returning item supersedes it)."""
        stmt = select(Document).where(
            Document.tenant_id == tenant_id,
            Document.source_id == source_id,
            Document.external_id == external_id,
            Document.is_current.is_(True),
        )
        return await self.scalar(stmt)

    async def get_by_source_external_checksum(
        self,
        tenant_id: UUID,
        source_id: UUID,
        external_id: str,
        checksum: str,
    ) -> Document | None:
        """The current, non-failed version of this external item when its content is byte-identical."""
        stmt = select(Document).where(
            Document.tenant_id == tenant_id,
            Document.source_id == source_id,
            Document.external_id == external_id,
            Document.checksum == checksum,
            Document.is_current.is_(True),
            Document.status != DocumentStatus.FAILED,
        )
        return await self.scalar(stmt)

    async def get_current_by_tenant_kb_and_filename(
        self,
        tenant_id: UUID,
        knowledge_base_id: UUID,
        file_name: str,
    ) -> Document | None:
        """
        Return the live version of a document lineage — the one
        Document row with `is_current=True` for this tenant/knowledge
        base/filename. Used by the ingestion pipeline to detect a
        re-upload with *changed* content (a checksum miss against an
        existing filename), distinct from a brand-new document.
        """
        stmt = (
            select(Document)
            .where(
                Document.tenant_id == tenant_id,
                Document.knowledge_base_id == knowledge_base_id,
                Document.file_name == file_name,
                Document.is_current.is_(True),
            )
        )

        return await self.scalar(stmt)

    async def list_by_knowledge_base(
        self,
        knowledge_base_id: UUID,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Document]:
        """Return all documents belonging to a knowledge base."""
        stmt = (
            select(Document)
            .where(Document.knowledge_base_id == knowledge_base_id)
            .order_by(desc(Document.created_at))
            .offset(offset)
            .limit(limit)
        )

        return await self.scalars(stmt)

    async def list_by_tenant(
        self,
        tenant_id: UUID,
        *,
        limit: int = 100,
        offset: int = 0,
        knowledge_base_id: UUID | None = None,
        source_id: UUID | None = None,
    ) -> list[Document]:
        """
        Return all documents belonging to a tenant, across every
        knowledge base it owns — unlike `list_by_knowledge_base`, which
        only existed for the ingestion pipeline's own per-KB needs.
        Optionally narrowed to one knowledge base.
        """
        stmt = select(Document).where(Document.tenant_id == tenant_id)
        if knowledge_base_id is not None:
            stmt = stmt.where(Document.knowledge_base_id == knowledge_base_id)
        if source_id is not None:
            stmt = stmt.where(Document.source_id == source_id)
        stmt = stmt.order_by(desc(Document.created_at)).offset(offset).limit(limit)

        return await self.scalars(stmt)

    async def count_by_tenant(
        self,
        tenant_id: UUID,
        knowledge_base_id: UUID | None = None,
        source_id: UUID | None = None,
    ) -> int:
        """Count documents belonging to a tenant, across every knowledge base (or one)."""
        stmt = (
            select(func.count())
            .select_from(Document)
            .where(Document.tenant_id == tenant_id)
        )
        if knowledge_base_id is not None:
            stmt = stmt.where(Document.knowledge_base_id == knowledge_base_id)
        if source_id is not None:
            stmt = stmt.where(Document.source_id == source_id)

        return int(await self.session.scalar(stmt) or 0)

    async def get_with_chunks(
        self,
        document_id: UUID,
    ) -> Document | None:
        """Return document with all chunks."""
        stmt = (
            select(Document)
            .options(selectinload(Document.chunks))
            .where(Document.id == document_id)
        )

        return await self.scalar(stmt)

    async def count_by_knowledge_base(
        self,
        knowledge_base_id: UUID,
    ) -> int:
        """Count documents in a knowledge base."""
        stmt = (
            select(func.count())
            .select_from(Document)
            .where(
                Document.knowledge_base_id == knowledge_base_id
            )
        )

        return int(await self.session.scalar(stmt) or 0)

    async def update_status(
        self,
        document: Document,
        status: str,
    ) -> Document:
        """Update document processing status."""
        document.status = status

        await self.session.flush()
        await self.session.refresh(document)

        return document

    async def exists_batch(
        self,
        document_ids: list[UUID],
    ) -> set[UUID]:
        """Which of the given ids have a real row — used to diff Chroma's
        chunk metadata against real Postgres documents (orphan detection)."""
        if not document_ids:
            return set()

        stmt = select(Document.id).where(Document.id.in_(document_ids))

        result = await self.session.execute(stmt)

        return {row[0] for row in result.all()}

    async def list_stale(
        self,
        older_than: datetime,
        *,
        limit: int = 100,
    ) -> list[Document]:
        """
        Current documents not touched since `older_than` — Scheduled
        Re-indexing's candidate pool (docs/mvpRAG.md v1.1). Only
        `is_current` documents: a superseded version doesn't need
        re-embedding, its successor already was. Only READY ones:
        re-indexing an ARCHIVED document would bring it back into search.
        Never documents of a knowledge source: their content isn't in the
        Upload Service, their source's own sync keeps them fresh.
        """
        stmt = (
            select(Document)
            .where(
                Document.updated_at < older_than,
                *self._reindexable(),
            )
            .order_by(Document.updated_at.asc())
            .limit(limit)
        )

        return await self.scalars(stmt)

    async def list_outdated_ids(
        self,
        tenant_id: UUID,
        pipeline_version: str,
    ) -> list[UUID]:
        """Every re-indexable document of this tenant not processed by `pipeline_version`."""
        stmt = (
            select(Document.id)
            .where(
                Document.tenant_id == tenant_id,
                Document.processing_version.is_distinct_from(pipeline_version),
                *self._reindexable(),
            )
            .order_by(Document.created_at.desc())
        )

        return list((await self.session.execute(stmt)).scalars().all())

    @staticmethod
    def _reindexable() -> tuple[ColumnElement[bool], ...]:
        return (
            Document.is_current.is_(True),
            Document.is_deleted.is_(False),
            Document.status == DocumentStatus.READY,
            Document.source_id.is_(None),
        )
