from __future__ import annotations

import hashlib
import mimetypes
import uuid
from datetime import UTC, datetime
from uuid import UUID, uuid4

import tiktoken
from langchain_core.documents import Document as LangChainDocument
from langchain_core.messages import HumanMessage

from packages.config.loader import settings
from packages.domain.enums.document_status import DocumentStatus
from packages.domain.models.document import Document
from packages.domain.models.document_chunk import DocumentChunk
from packages.domain.models.document_version import DocumentVersion
from packages.domain.models.embedding import Embedding
from packages.infrastructure.ai.manager import LLMManager
from packages.infrastructure.repositories.document import DocumentRepository
from packages.infrastructure.repositories.document_version import DocumentVersionRepository
from packages.infrastructure.repositories.entity import EntityRepository
from packages.infrastructure.repositories.model_profile import ModelProfileRepository
from packages.infrastructure.repositories.relationship import RelationshipRepository
from packages.knowledge.embeddings.manager import EmbeddingManager
from packages.knowledge.extraction.graph_extractor import GraphExtractor
from packages.knowledge.loaders.manager import DocumentLoaderManager
from packages.knowledge.processors.base import DocumentProcessor
from packages.knowledge.schemas import IngestionRequest, IngestionResponse
from packages.knowledge.splitters.factory import SplitterFactory
from packages.knowledge.vectorstores.manager import VectorStoreManager
from packages.sdk.upload.client import UploadClient
from packages.shared.logging import get_logger
from packages.shared.messages import normalize_message_content

_TOKENIZER = tiktoken.get_encoding("cl100k_base")

# Recorded on every document and chunk so a result can be traced to the code that produced it.
# Bump these when the ingestion or splitting behaviour changes in a way that alters output.
PIPELINE_VERSION = "ingest-v2"
CHUNKING_VERSION = "chunking-v1"

logger = get_logger(__name__)

# Bounds the ingestion-time summary prompt to a reasonable excerpt
# instead of the full document — Multi Vector Retriever's v1 scope
# (docs/mvpRAG.md v2.0) is one extra representation per *document*,
# not per chunk, specifically to keep ingestion cost bounded; an
# unbounded prompt would undercut that.
_SUMMARY_SOURCE_CHAR_LIMIT = 8000


class IngestionPipeline:
    """
    Handles the complete document ingestion workflow: checksum-based
    change detection, load, clean, split, embed, and store into the
    configured vector store.

    Chunk content is the vector store's responsibility, same as
    before — the Document row created here is bookkeeping for
    identity/checksum/status only, so a repeat upload of unchanged
    content can be detected and skipped (incremental indexing)
    without restructuring the already-working search path.
    """

    def __init__(
        self,
        loader: DocumentLoaderManager,
        transformer: DocumentProcessor,
        splitter_factory: SplitterFactory,
        embedding_manager: EmbeddingManager,
        vector_store: VectorStoreManager,
        document_repository: DocumentRepository,
        document_version_repository: DocumentVersionRepository,
        model_profile_repository: ModelProfileRepository,
        upload_client: UploadClient,
        llm: LLMManager,
        graph_extractor: GraphExtractor,
        entity_repository: EntityRepository,
        relationship_repository: RelationshipRepository,
    ) -> None:
        self.loader = loader
        self.transformer = transformer
        self.splitter_factory = splitter_factory
        self.embedding_manager = embedding_manager
        self.vector_store = vector_store
        self.document_repository = document_repository
        self.document_version_repository = document_version_repository
        self.model_profile_repository = model_profile_repository
        self.upload_client = upload_client
        self.llm = llm
        self.graph_extractor = graph_extractor
        self.entity_repository = entity_repository
        self.relationship_repository = relationship_repository

    # ============================================================
    # Public
    # ============================================================

    async def ingest(
        self,
        request: IngestionRequest,
    ) -> IngestionResponse:

        checksum = self._checksum(request.file)

        if request.external_id is not None:
            # An external item's identity is (source, external id), never its file name or (across
            # items) its content: two different pages may legitimately have identical text.
            existing = await self.document_repository.get_by_source_external_checksum(
                request.tenant_id, request.source_id, request.external_id, checksum
            )
        else:
            existing = await self.document_repository.get_by_checksum(
                request.knowledge_base_id,
                checksum,
            )
        if existing is not None:
            return IngestionResponse(
                document_id=existing.id,
                chunk_count=0,
                embedding_count=0,
                skipped=True,
            )

        # Looked up *before* creating the new row — once the new
        # Document exists it also defaults `is_current=True` and
        # shares the same file_name, so this lookup has to happen
        # first or it can no longer tell old from new.
        if request.external_id is not None:
            previous = await self.document_repository.get_current_by_source_external(
                request.tenant_id, request.source_id, request.external_id
            )
        else:
            previous = await self.document_repository.get_current_by_tenant_kb_and_filename(
                request.tenant_id,
                request.knowledge_base_id,
                request.document_name,
            )

        document = await self._create_document_row(
            request,
            checksum,
        )

        if previous is not None:
            await self._track_version(previous, document)

        stage = "extracting"
        try:
            loaded_documents = await self._load(request)

            stage = "cleaning"
            cleaned_documents = await self._clean(loaded_documents)

            stage = "chunking"
            chunked_documents = await self._split(
                cleaned_documents,
                request,
            )

            stage = "embedding"
            embeddings = await self._embed(
                chunked_documents,
                request,
                document.id,
            )
            provenance = await self._provenance(request)
            self._stamp_chunks(embeddings, provenance)

            stage = "indexing"
            await self.vector_store.store.add_many(embeddings)

            # New dict (not an in-place edit) so SQLAlchemy sees the JSONB column change.
            document.metadata_ = {
                **(document.metadata_ or {}),
                "chunking": self._chunking_summary(request, chunked_documents, embeddings),
            }

            await self._store_summary_representation(
                chunked_documents,
                request,
                document.id,
            )

            await self._store_graph_representation(
                chunked_documents,
                request,
                document.id,
            )

            self._record_processing(document, request, provenance, chunked_documents)
            document.status = DocumentStatus.READY
            await self.document_repository.session.flush()

        except Exception as exc:
            document.status = DocumentStatus.FAILED
            document.processing_stage = stage
            document.error_reason = str(exc)[:1000]
            await self.document_repository.session.flush()
            # Lets the job runner report *where* it failed (upload job error, logs).
            exc.ingestion_stage = stage  # type: ignore[attr-defined]
            raise

        return IngestionResponse(
            document_id=document.id,
            chunk_count=len(chunked_documents),
            embedding_count=len(embeddings),
            superseded_document_id=previous.id if previous is not None else None,
        )

    async def delete_document(
        self,
        tenant_id: UUID,
        document_id: UUID,
    ) -> None:

        await self.vector_store.store.delete_document(
            tenant_id=tenant_id,
            document_id=document_id,
        )

    async def reindex_document(
        self,
        document_id: UUID,
    ) -> IngestionResponse:
        """
        Re-embeds an already-ingested document in place: re-downloads
        the original bytes from the Upload Service (the durable copy
        — the local scratch file from the original upload is long
        gone by the time this runs, deleted right after ingestion
        finished, see packages/api/routers/documents.py), deletes its
        old chunks, and re-runs load->clean->split->embed->store
        reusing the SAME document_id. Deliberately does NOT reuse
        ingest()'s checksum-dedup/version-tracking logic — that's for
        detecting a *new* upload of *changed* content; re-indexing an
        existing document with (deliberately) the same content isn't
        either of those.

        Re-embeds under the *current* default ModelProfile, not
        whatever profile the document originally used — Document
        itself doesn't store which profile embedded it (only
        Embedding rows do, keyed by chunk), and re-picking up the
        current default is the actual point of scheduled re-indexing:
        catching up documents after an embedding model change.

        The old chunks are only deleted once the new ones are ready to
        store, so a failed download or an embedding-provider outage
        leaves the document exactly as searchable as before. For the
        same reason a failure never marks the document FAILED: its
        previous chunks are still good.
        """

        document = await self.document_repository.get(document_id)
        if document is None:
            raise ValueError(f"Cannot reindex: no document with id {document_id}")
        if document.source_id is not None:
            # Its file_id is a synthetic "ext:..." id, not an Upload Service file: only a sync of
            # its knowledge source can fetch the content again.
            raise ValueError(f"Cannot reindex: document {document_id} belongs to a knowledge source")

        profile = await self.model_profile_repository.get_default()
        if profile is None:
            raise ValueError("Cannot reindex: no default model profile configured")

        settings.storage.temp_directory.mkdir(parents=True, exist_ok=True)
        scratch_path = (
            settings.storage.temp_directory
            / f"reindex_{document.id}{document.extension}"
        )

        stage = "downloading"
        try:
            content = await self.upload_client.files.download(
                document.file_id,
                tenant_id=str(document.tenant_id),
                user_id=str(document.uploaded_by) if document.uploaded_by else None,
            )
            scratch_path.write_bytes(content)

            # Re-chunk with the strategy the user originally asked for; without this a
            # re-index silently fell back to the default and changed how the document was split.
            previous_choice = ((document.metadata_ or {}).get("chunking") or {}).get("requested")
            request = IngestionRequest(
                tenant_id=document.tenant_id,
                model_profile_id=profile.id,
                knowledge_base_id=document.knowledge_base_id,
                file=scratch_path,
                file_id=document.file_id,
                document_name=document.file_name,
                chunking_strategy=previous_choice if previous_choice in ("auto", "recursive", "markdown", "semantic") else "recursive",
            )

            stage = "extracting"
            loaded_documents = await self._load(request)
            stage = "cleaning"
            cleaned_documents = await self._clean(loaded_documents)
            stage = "chunking"
            chunked_documents = await self._split(cleaned_documents, request)
            stage = "embedding"
            embeddings = await self._embed(chunked_documents, request, document.id)
            provenance = await self._provenance(request)
            self._stamp_chunks(embeddings, provenance)

            stage = "indexing"
            await self.vector_store.store.delete_document(
                tenant_id=document.tenant_id,
                document_id=document.id,
            )
            await self.vector_store.store.add_many(embeddings)
            # The delete above removed the summary representation too.
            await self._store_summary_representation(chunked_documents, request, document.id)
            self._record_processing(document, request, provenance, chunked_documents)

            document.metadata_ = {
                **(document.metadata_ or {}),
                "chunking": self._chunking_summary(request, chunked_documents, embeddings),
            }
            document.checksum = self._checksum(scratch_path)
            document.status = DocumentStatus.READY
            await self.document_repository.session.flush()

        except Exception as exc:
            exc.ingestion_stage = stage  # type: ignore[attr-defined]
            raise

        finally:
            scratch_path.unlink(missing_ok=True)

        return IngestionResponse(
            document_id=document.id,
            chunk_count=len(chunked_documents),
            embedding_count=len(embeddings),
        )

    async def exists(
        self,
        document_id: UUID,
    ) -> bool:
        return await self.document_repository.exists(document_id)

    async def count(
        self,
        tenant_id: UUID,
    ) -> int:
        return await self.vector_store.count(tenant_id)

    # ============================================================
    # Private
    # ============================================================

    @staticmethod
    def _checksum(path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    async def _provenance(self, request: IngestionRequest) -> dict[str, object]:
        """What produced this document's chunks: embedding model, chunking method, pipeline versions."""
        # The embedding model is the configured embedding client's, not the profile's `model`
        # (that is the chat model); the profile only fixes the vector dimension.
        profile = await self.model_profile_repository.get(request.model_profile_id)
        return {
            "embedding_provider": settings.rag.embedding_provider,
            "embedding_model": settings.rag.embedding_model,
            "embedding_dimensions": getattr(profile, "embedding_dimensions", None),
            "chunking_strategy": self.splitter_factory.resolve(
                strategy=request.chunking_strategy,
                file_extension=request.file.suffix.lower(),
            ),
            "chunking_version": CHUNKING_VERSION,
            "pipeline_version": PIPELINE_VERSION,
        }

    @staticmethod
    def _stamp_chunks(embeddings: list[Embedding], provenance: dict[str, object]) -> None:
        """Fills each chunk's provenance columns (content hash, models, versions, index time)."""
        indexed_at = datetime.now(UTC)
        for embedding in embeddings:
            chunk = embedding.chunk
            chunk.content_hash = hashlib.sha256(chunk.content.encode("utf-8")).hexdigest()
            chunk.indexed_at = indexed_at
            for column, value in provenance.items():
                setattr(chunk, column, value)

    @staticmethod
    def _record_processing(
        document: Document,
        request: IngestionRequest,
        provenance: dict[str, object],
        chunked_documents: list[LangChainDocument],
    ) -> None:
        """Document-level processing record (who, from where, with which pipeline, when)."""
        if request.uploaded_by is not None:
            document.uploaded_by = request.uploaded_by
        document.source_type = document.source_type or "upload"
        document.processing_version = PIPELINE_VERSION
        document.parser_name = (chunked_documents[0].metadata.get("loader") if chunked_documents else None)
        document.chunking_strategy = provenance["chunking_strategy"]  # type: ignore[assignment]
        document.chunking_version = CHUNKING_VERSION
        document.embedding_provider = provenance["embedding_provider"]  # type: ignore[assignment]
        document.embedding_model = provenance["embedding_model"]  # type: ignore[assignment]
        document.embedding_dimensions = provenance["embedding_dimensions"]  # type: ignore[assignment]
        document.processing_stage = "completed"
        document.error_reason = None
        document.processed_at = datetime.now(UTC)

    async def _track_version(
        self,
        previous: Document,
        new: Document,
    ) -> None:
        """
        Records that `new` supersedes `previous` — same tenant/
        knowledge-base/filename, different (already-confirmed-not-a-
        checksum-match) content. `previous` is never deleted, just
        flipped to `is_current=False`; a DocumentVersion row is
        created for it too if this is the first time it's ever been
        superseded (it won't have one yet on a document's second
        upload).
        """

        previous.is_current = False
        await self.document_repository.update(previous)

        previous_version = await self.document_version_repository.get_by_document(
            previous.id,
        )

        if previous_version is not None:
            root_document_id = previous_version.root_document_id
        else:
            root_document_id = previous.id
            await self.document_version_repository.create(
                DocumentVersion(
                    document_id=previous.id,
                    root_document_id=root_document_id,
                    version_number=1,
                    superseded_at=datetime.now(UTC),
                )
            )

        next_version_number = (
            await self.document_version_repository.max_version_number(root_document_id)
            + 1
        )

        await self.document_version_repository.create(
            DocumentVersion(
                document_id=new.id,
                root_document_id=root_document_id,
                version_number=next_version_number,
                superseded_at=None,
            )
        )

    async def _create_document_row(
        self,
        request: IngestionRequest,
        checksum: str,
    ) -> Document:

        mime_type, _ = mimetypes.guess_type(request.file.name)

        document = Document(
            knowledge_base_id=request.knowledge_base_id,
            tenant_id=request.tenant_id,
            title=request.document_name,
            file_id=request.file_id or str(uuid4()),
            file_name=request.document_name,
            source_id=request.source_id,
            source_type=request.source_type or "upload",
            external_id=request.external_id,
            canonical_url=request.canonical_url,
            external_version=request.external_version,
            external_updated_at=request.external_updated_at,
            last_synced_at=datetime.now(UTC) if request.source_id is not None else None,
            sync_id=request.sync_id,
            allowed_roles=request.allowed_roles,
            allowed_users=request.allowed_users,
            mime_type=mime_type or "application/octet-stream",
            extension=request.file.suffix.lower(),
            size_bytes=request.file.stat().st_size,
            checksum=checksum,
            status=DocumentStatus.PROCESSING,
            visibility=request.visibility,
            document_type=request.document_type,
            category=request.category,
            tags=request.tags,
            metadata_=request.metadata,
        )

        return await self.document_repository.create(document)

    async def _load(
        self,
        request: IngestionRequest,
    ) -> list[LangChainDocument]:
        documents = await self.loader.load(request.file)

        ingested_at = datetime.now(UTC).isoformat()
        for document in documents:
            # The loader records the scratch file's path ("storage/temp/<uuid>_name.ext"), which is an
            # internal detail that changes every run. Record the document's real name instead.
            document.metadata["source"] = request.document_name
            document.metadata["filename"] = request.document_name
            document.metadata.setdefault("ingested_at", ingested_at)
            if request.source_id is not None:
                # Provenance on every chunk: which source, which external item and version, which sync.
                document.metadata.update(
                    {
                        "source_id": str(request.source_id),
                        "source_type": request.source_type,
                        "external_id": request.external_id,
                        "canonical_url": request.canonical_url,
                        "external_version": request.external_version,
                        "sync_id": str(request.sync_id) if request.sync_id else None,
                        **request.source_metadata,
                    }
                )

        return documents

    async def _clean(
        self,
        documents: list[LangChainDocument],
    ) -> list[LangChainDocument]:
        return await self.transformer.process(documents)

    async def _split(
        self,
        documents: list[LangChainDocument],
        request: IngestionRequest,
    ) -> list[LangChainDocument]:
        splitter = self.splitter_factory.create(
            strategy=request.chunking_strategy,
            file_extension=request.file.suffix.lower(),
        )
        chunks = await splitter.split(documents)

        # Stamp every chunk with how it was produced, so the metadata a user inspects in the
        # UI says which method made it (not just what the splitter happened to leave behind).
        effective = self.splitter_factory.resolve(
            strategy=request.chunking_strategy,
            file_extension=request.file.suffix.lower(),
        )
        for chunk in chunks:
            chunk.metadata["chunking_strategy"] = effective
            chunk.metadata["chunking_requested"] = request.chunking_strategy
            chunk.metadata["chunk_total"] = len(chunks)

        return chunks

    def _chunking_summary(
        self,
        request: IngestionRequest,
        chunks: list[LangChainDocument],
        embeddings: list[Embedding],
    ) -> dict[str, object]:
        """Document-level record of how it was chunked (stored under metadata_["chunking"])."""
        extension = request.file.suffix.lower()
        splitter = self.splitter_factory.create(
            strategy=request.chunking_strategy,
            file_extension=extension,
        )
        return {
            "requested": request.chunking_strategy,
            "strategy": self.splitter_factory.resolve(
                strategy=request.chunking_strategy,
                file_extension=extension,
            ),
            "splitter": type(splitter).__name__,
            "chunk_size": settings.rag.chunk_size,
            "chunk_overlap": settings.rag.chunk_overlap,
            "chunk_count": len(chunks),
            "total_tokens": sum(e.chunk.token_count for e in embeddings),
        }

    async def _embed(
        self,
        documents: list[LangChainDocument],
        request: IngestionRequest,
        document_id: UUID,
    ) -> list[Embedding]:

        if not documents:
            return []

        vectors = await self.embedding_manager.client.aembed_documents(
            [document.page_content for document in documents]
        )

        embeddings: list[Embedding] = []

        for index, (document, vector) in enumerate(
            zip(documents, vectors, strict=True)
        ):

            page = document.metadata.get("page")

            section = (
                document.metadata.get("h1")
                or document.metadata.get("h2")
                or document.metadata.get("h3")
            )

            chunk = DocumentChunk(
                # Deterministic: processing the same document row twice yields the same chunk
                # ids (so a retry can never leave duplicate chunks behind).
                id=uuid.uuid5(document_id, f"chunk:{index}"),
                tenant_id=request.tenant_id,
                document_id=document_id,
                chunk_index=index,
                page_number=(page + 1) if isinstance(page, int) else None,
                section=section,
                content=document.page_content,
                token_count=len(_TOKENIZER.encode(document.page_content)),
                character_count=len(document.page_content),
                metadata_=document.metadata,
            )

            embeddings.append(
                Embedding(
                    tenant_id=request.tenant_id,
                    chunk_id=chunk.id,
                    model_profile_id=request.model_profile_id,
                    vector=vector,
                    chunk=chunk,
                )
            )

        return embeddings

    async def _store_summary_representation(
        self,
        chunked_documents: list[LangChainDocument],
        request: IngestionRequest,
        document_id: UUID,
    ) -> None:
        """
        Multi Vector Retriever, v1 scope (docs/mvpRAG.md v2.0): one
        extra representation per *document* (a summary), not per-chunk
        Q&A pairs — a deliberate scope cut bounding ingestion-time LLM
        cost to one extra call per document instead of scaling with
        chunk count.

        Stored as a synthetic Chroma entry (a real `Embedding`/
        `DocumentChunk` pair, same as any other chunk) tagged
        `representation_type="summary"` — a query matching the
        *summary's* phrasing rather than any single chunk's literal
        wording can still surface this document; the retrieval side
        (MultiVectorRetriever, packages/knowledge/retrievers/providers/
        multi_vector.py) resolves a summary hit back to the document's
        real top-scoring primary chunk(s) before it ever reaches the
        LLM/citations — the summary text itself is never returned as
        literal context.

        Deliberately non-fatal: a failed summary call degrades to "no
        summary representation for this document" rather than failing
        the whole ingestion, since the primary chunks (the actually
        load-bearing search path) are already safely stored by the
        time this runs.
        """

        if not chunked_documents:
            return

        try:
            summary_text = await self._generate_summary(chunked_documents)

            if not summary_text.strip():
                return

            vector = await self.embedding_manager.client.aembed_query(summary_text)

            summary_chunk = DocumentChunk(
                id=uuid.uuid5(document_id, "summary"),
                tenant_id=request.tenant_id,
                document_id=document_id,
                chunk_index=-1,
                content=summary_text,
                token_count=len(_TOKENIZER.encode(summary_text)),
                character_count=len(summary_text),
                metadata_={},
            )
            summary_chunk.content_hash = hashlib.sha256(summary_text.encode("utf-8")).hexdigest()
            summary_chunk.indexed_at = datetime.now(UTC)
            for column, value in (await self._provenance(request)).items():
                setattr(summary_chunk, column, value)

            await self.vector_store.store.add(
                Embedding(
                    tenant_id=request.tenant_id,
                    chunk_id=summary_chunk.id,
                    model_profile_id=request.model_profile_id,
                    vector=vector,
                    chunk=summary_chunk,
                ),
                representation_type="summary",
            )

        except Exception as exc:
            logger.warning(
                "Could not generate/store document summary representation",
                document_id=str(document_id),
                error=str(exc),
            )

    async def _generate_summary(
        self,
        chunked_documents: list[LangChainDocument],
    ) -> str:

        excerpt = ""
        for chunk in chunked_documents:
            if len(excerpt) >= _SUMMARY_SOURCE_CHAR_LIMIT:
                break
            excerpt += chunk.page_content + "\n\n"
        excerpt = excerpt[:_SUMMARY_SOURCE_CHAR_LIMIT]

        response = await self.llm.ainvoke(
            [
                HumanMessage(
                    content=(
                        "Summarize the following document excerpt in 2-4 sentences, "
                        "capturing its main topic and key points. Return only the "
                        "summary, no preamble.\n\n"
                        f"{excerpt}"
                    )
                )
            ]
        )

        # Gemini (and some other providers) return AIMessage.content as
        # a list of content blocks, not a plain string — the same
        # normalization LLMNode already applies to a chat response
        # (packages/graph/nodes/llm.py), reused here rather than
        # re-implemented, since a naive str(content) would literally
        # stringify the raw block list into the summary text.
        return normalize_message_content(response.content)

    async def _store_graph_representation(
        self,
        chunked_documents: list[LangChainDocument],
        request: IngestionRequest,
        document_id: UUID,
    ) -> None:
        """
        Knowledge Graph, v1 scope (docs/mvpRAG.md v2.0): one extraction
        call per *document* (same cost-bounding precedent as
        `_store_summary_representation`), storing extracted entities/
        relationships as real Postgres rows (packages/domain/models/
        entity.py, relationship.py, entity_mention.py) — not another
        Chroma representation, since GraphRAGRetriever needs real
        traversal (1-hop neighbor lookups), not similarity search.

        Deliberately non-fatal, same shape as the summary
        representation above: a failure here degrades to "no graph
        representation for this document" rather than failing
        ingestion, since the primary chunks are already stored by the
        time this runs.
        """

        if not chunked_documents:
            return

        try:
            extraction = await self.graph_extractor.extract(chunked_documents)

            if not extraction.entities:
                return

            name_to_id: dict[str, UUID] = {}

            for extracted in extraction.entities:
                entity = await self.entity_repository.get_or_create(
                    tenant_id=request.tenant_id,
                    name=extracted.name,
                    entity_type=extracted.entity_type,
                    description=extracted.description,
                )
                name_to_id[extracted.name.strip().lower()] = entity.id
                await self.entity_repository.add_mention(
                    entity.id,
                    document_id,
                    request.tenant_id,
                )

            for rel in extraction.relationships:
                source_id = name_to_id.get(rel.source.strip().lower())
                target_id = name_to_id.get(rel.target.strip().lower())

                # The LLM referenced an entity outside its own list, or
                # produced a self-loop — skip rather than fabricate an
                # edge to a nonexistent entity.
                if source_id is None or target_id is None or source_id == target_id:
                    continue

                await self.relationship_repository.get_or_create(
                    tenant_id=request.tenant_id,
                    source_entity_id=source_id,
                    target_entity_id=target_id,
                    relationship_type=rel.relationship_type,
                    description=rel.description,
                    document_id=document_id,
                )

        except Exception as exc:
            logger.warning(
                "Could not extract/store knowledge graph representation",
                document_id=str(document_id),
                error=str(exc),
            )
