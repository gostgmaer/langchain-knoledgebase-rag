"""IngestionPipeline.reindex_document: a failure must leave the document's existing chunks alone."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.documents import Document as LangChainDocument

from packages.domain.enums.document_status import DocumentStatus
from packages.knowledge.pipelines import ingestion
from packages.knowledge.pipelines.ingestion import IngestionPipeline


def _document(**overrides):
    fields = {
        "id": uuid4(), "tenant_id": uuid4(), "knowledge_base_id": uuid4(), "source_id": None, "source_type": "upload",
        "file_id": "file-1", "file_name": "policy.txt", "extension": ".txt", "uploaded_by": uuid4(), "metadata_": {},
        "status": DocumentStatus.READY, "checksum": "old",
    }
    return SimpleNamespace(**{**fields, **overrides})


@pytest.fixture
def make(monkeypatch, tmp_path):
    monkeypatch.setattr(ingestion.settings.storage, "temp_directory", tmp_path)

    def _make(document, *, embed_error: Exception | None = None):
        calls: list[str] = []

        async def _embed(texts):
            calls.append("embed")
            if embed_error is not None:
                raise embed_error
            return [[0.1] for _ in texts]

        async def _delete(**_):
            calls.append("delete")

        async def _add_many(_embeddings):
            calls.append("add")

        async def _add(_embedding, representation_type):
            calls.append(f"add {representation_type}")

        async def _split(documents):
            return documents

        store = SimpleNamespace(delete_document=_delete, add_many=_add_many, add=_add)
        profile = SimpleNamespace(id=uuid4(), embedding_dimensions=1)
        client = SimpleNamespace(aembed_documents=_embed, aembed_query=AsyncMock(return_value=[0.1]))
        download = AsyncMock(return_value=b"text")
        pipeline = IngestionPipeline(
            loader=SimpleNamespace(load=AsyncMock(return_value=[LangChainDocument(page_content="text")])),
            transformer=SimpleNamespace(process=_split),
            splitter_factory=SimpleNamespace(
                create=lambda **_: SimpleNamespace(split=_split), resolve=lambda **_: "recursive"
            ),
            embedding_manager=SimpleNamespace(client=client),
            vector_store=SimpleNamespace(store=store),
            document_repository=SimpleNamespace(
                get=AsyncMock(return_value=document), session=SimpleNamespace(flush=AsyncMock())
            ),
            document_version_repository=None,
            model_profile_repository=SimpleNamespace(
                get_default=AsyncMock(return_value=profile), get=AsyncMock(return_value=profile)
            ),
            upload_client=SimpleNamespace(files=SimpleNamespace(download=download)),
            llm=SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(content="A summary."))),
            graph_extractor=None,
            entity_repository=None,
            relationship_repository=None,
        )
        return pipeline, calls, download

    return _make


@pytest.mark.asyncio
async def test_new_chunks_and_summary_replace_the_old_ones_only_once_embedded(make):
    document = _document()
    pipeline, calls, download = make(document)

    await pipeline.reindex_document(document.id)

    assert calls == ["embed", "delete", "add", "add summary"]
    assert download.await_args.kwargs["user_id"] == str(document.uploaded_by)


@pytest.mark.asyncio
async def test_an_embedding_outage_deletes_nothing_and_keeps_the_document_ready(make):
    document = _document()
    pipeline, calls, _ = make(document, embed_error=RuntimeError("provider down"))

    with pytest.raises(RuntimeError) as failure:
        await pipeline.reindex_document(document.id)

    assert calls == ["embed"]
    assert document.status == DocumentStatus.READY
    assert failure.value.ingestion_stage == "embedding"


@pytest.mark.asyncio
async def test_a_knowledge_source_document_is_refused(make):
    document = _document(source_id=uuid4())
    pipeline, calls, download = make(document)

    with pytest.raises(ValueError, match="knowledge source"):
        await pipeline.reindex_document(document.id)

    assert calls == []
    download.assert_not_awaited()
