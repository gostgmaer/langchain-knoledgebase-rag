"""Which documents the re-index sweeps may touch."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from packages.domain.enums.document_status import DocumentStatus
from packages.domain.models.document import Document
from packages.domain.models.knowledge_source import KnowledgeSource
from packages.infrastructure.repositories.document import DocumentRepository
from packages.infrastructure.repositories.knowledge_base import KnowledgeBaseRepository
from packages.knowledge.bootstrap import ensure_default_knowledge_base

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_only_current_ready_uploads_are_reindexed(db_session):
    tenant_id = uuid4()
    knowledge_base = await ensure_default_knowledge_base(tenant_id, KnowledgeBaseRepository(db_session))
    source = KnowledgeSource(tenant_id=tenant_id, name="Wiki", type="web", knowledge_base_id=knowledge_base.id)
    db_session.add(source)
    await db_session.flush()

    def document(name, **overrides):
        fields = {
            "tenant_id": tenant_id, "knowledge_base_id": knowledge_base.id, "title": name, "file_id": name,
            "file_name": name, "mime_type": "text/plain", "extension": ".txt", "size_bytes": 1, "checksum": name,
            "status": DocumentStatus.READY, "is_current": True, "metadata_": {},
        }
        return Document(**{**fields, **overrides})

    db_session.add_all([
        document("upload"),
        document("archived", status=DocumentStatus.ARCHIVED),
        document("failed", status=DocumentStatus.FAILED),
        document("superseded", is_current=False),
        document("from-source", source_id=source.id, source_type="web"),
        document("new-pipeline", processing_version="v-now"),
    ])
    await db_session.flush()
    documents = DocumentRepository(db_session)

    stale = await documents.list_stale(datetime.now(UTC) + timedelta(days=1), limit=10_000)
    assert {d.file_name for d in stale if d.tenant_id == tenant_id} == {"upload", "new-pipeline"}

    outdated = await documents.list_outdated_ids(tenant_id, "v-now")
    assert [(await documents.get(i)).file_name for i in outdated] == ["upload"]
