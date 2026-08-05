"""
Indexer Worker: consumes embeddings.events (reference-only: chunk_ids +
metadata), reads content + vectors from PostgreSQL, upserts to Qdrant.
One event = one document.
"""

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timezone

import asyncpg
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from app.job_progress import increment_job_progress, make_error_entry

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("indexer-worker")

MAX_MSG_ATTEMPTS = 3  # 1 initial try + 2 inline retries on transient errors

REDPANDA_BROKERS = os.getenv("REDPANDA_BROKERS", "localhost:19092")
QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6334")
POSTGRES_URL = os.getenv("POSTGRES_URL", "postgresql://ragadmin:changeme_rag_2024@localhost:5432/ragpipeline")
INPUT_TOPIC = "embeddings.events"
OUTPUT_TOPIC = "indexing.events"
GROUP_ID = "indexer-group"
INDEXING_THRESHOLD = int(os.getenv("INDEXING_THRESHOLD", "1000"))


def safe_name(value: str) -> str:
    """Make a value safe for use in a Qdrant collection name."""
    import re
    return re.sub(r"[^a-zA-Z0-9_]", "_", value).lower()


def collection_name(tenant_id: str, vector_space: str, model_name: str, vector_size: int) -> str:
    """Build a Qdrant collection name from (tenant, vector_space, model, dim).

    Vector space is a logical grouping (e.g. 'general', 'email', 'teams').
    Different vector spaces or different embedding models live in different
    collections because Qdrant requires a fixed vector size per collection.
    """
    safe_tenant = tenant_id.replace("-", "_")
    safe_space = safe_name(vector_space)
    safe_model = safe_name(model_name)
    return f"rag_{safe_tenant}_{safe_space}_{safe_model}_{vector_size}"


async def ensure_collection(
    qdrant: QdrantClient,
    tenant_id: str,
    vector_space: str,
    model_name: str,
    vector_size: int,
) -> tuple[bool, int | None]:
    """Create Qdrant collection for (tenant, vector_space, model) if needed.

    Returns (ok, existing_size). ok is False when the collection already
    exists with a different vector dimension (caller must not index;
    the collection is never auto-deleted).
    """
    coll_name = collection_name(tenant_id, vector_space, model_name, vector_size)
    try:
        info = qdrant.get_collection(coll_name)
        existing_size = info.config.params.vectors.size
        if existing_size != vector_size:
            logger.error(
                "Collection %s has dimension %d but event vectors have %d — refusing to index",
                coll_name, existing_size, vector_size,
            )
            return False, existing_size
        logger.debug("Collection %s exists", coll_name)
        return True, existing_size
    except (UnexpectedResponse, Exception):
        qdrant.create_collection(
            collection_name=coll_name,
            vectors_config=models.VectorParams(
                size=vector_size,
                distance=models.Distance.COSINE,
            ),
            optimizers_config=models.OptimizersConfigDiff(
                indexing_threshold=INDEXING_THRESHOLD,
            ),
        )
        # Create payload indexes
        for field in ("classification", "acl_tags", "source_type"):
            try:
                qdrant.create_payload_index(
                    collection_name=coll_name,
                    field_name=field,
                    field_schema=models.PayloadSchemaType.KEYWORD,
                )
            except Exception:
                logger.debug("Payload index %s may already exist", field)
        logger.info("Created collection %s (dim=%d, indexing_threshold=%d)", coll_name, vector_size, INDEXING_THRESHOLD)
        return True, None


async def mark_failed(pg, doc_id: str, ingestion_job_id, error: str):
    """Mark document failed and count the failure on the job."""
    try:
        doc_uuid = uuid.UUID(str(doc_id))
    except (ValueError, AttributeError, TypeError):
        doc_uuid = None
    if doc_uuid is not None:
        try:
            await pg.execute(
                "UPDATE documents SET pipeline_status = 'failed', error_message = $2, updated_at = NOW() WHERE id = $1",
                doc_uuid, error[:1000],
            )
        except Exception as e:
            logger.error("Failed to mark document failed for doc_id=%s: %s", doc_id, e)
    await increment_job_progress(
        pg, ingestion_job_id, failed=1,
        error_entry=make_error_entry(doc_id, "indexer", error),
    )


async def main():
    # Redpanda
    producer = AIOKafkaProducer(
        bootstrap_servers=REDPANDA_BROKERS,
        value_serializer=lambda v: json.dumps(v, default=str).encode("utf-8"),
    )
    await producer.start()

    consumer = AIOKafkaConsumer(
        INPUT_TOPIC,
        bootstrap_servers=REDPANDA_BROKERS,
        group_id=GROUP_ID,
        auto_offset_reset="earliest",
        value_deserializer=lambda v: json.loads(v.decode("utf-8")),
        max_poll_records=10,
    )
    await consumer.start()

    # Qdrant
    qdrant = QdrantClient(url=QDRANT_URL, timeout=30)

    # PostgreSQL
    pg = await asyncpg.create_pool(POSTGRES_URL, min_size=2, max_size=10)

    logger.info("Indexer worker started. Qdrant: %s", QDRANT_URL)

    async def process_event(event):
        chunk_refs = event.get("chunks", [])
        doc_id = event.get("doc_id", str(uuid.uuid4()))
        tenant_id = event.get("tenant_id", str(uuid.uuid4()))
        ingestion_job_id = event.get("ingestion_job_id")
        vector_space = event.get("vector_space") or "general"
        embedding_model = event.get("embedding_model") or "unknown"
        source_type = "unknown"

        if not chunk_refs:
            return

        logger.info(
            "Indexing doc_id=%s chunks=%d tenant=%s vector_space=%s model=%s",
            doc_id, len(chunk_refs), tenant_id, vector_space, embedding_model,
        )

        # ── Load document source_type (not carried in the ref-only event chain) ──
        async with pg.acquire() as conn:
            doc_row = await conn.fetchrow(
                "SELECT source_type FROM documents WHERE id = $1", uuid.UUID(doc_id)
            )
        source_type = doc_row["source_type"] if doc_row else "unknown"

        # ── Load authoritative chunk data (content + embedding) from PostgreSQL ──
        chunk_ids = [uuid.UUID(c["chunk_id"]) for c in chunk_refs]
        async with pg.acquire() as conn:
            rows = await conn.fetch(
                """SELECT id, content, embedding, classification, acl_tags, metadata,
                          chunk_index, token_count, vector_space, embedding_model
                   FROM chunks WHERE id = ANY($1::uuid[])""",
                chunk_ids,
            )

        rows_by_id = {str(r["id"]): r for r in rows}

        # Rebuild chunks in ref order; PG columns are authoritative
        chunks = []
        for ref in chunk_refs:
            row = rows_by_id.get(ref.get("chunk_id"))
            if not row:
                logger.warning("Chunk %s not found in PG, skipping", ref.get("chunk_id"))
                continue
            meta = row["metadata"]
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except (json.JSONDecodeError, TypeError):
                    meta = {}
            meta = meta or {}
            acl_tags = row["acl_tags"]
            if isinstance(acl_tags, str):
                try:
                    acl_tags = json.loads(acl_tags)
                except (json.JSONDecodeError, TypeError):
                    acl_tags = []
            chunks.append({
                "chunk_id": str(row["id"]),
                "chunk_index": row["chunk_index"] or 0,
                "token_count": row["token_count"] or 0,
                "content": row["content"] or "",
                "embedding": row["embedding"],  # float8[] -> list[float]
                "metadata": meta,
                "classification": row["classification"] or "internal",
                "acl_tags": acl_tags if isinstance(acl_tags, list) else [],
            })

        if not chunks:
            # Never skip silently: an uncounted doc leaves the job running forever.
            logger.warning("No chunk rows found in PG for doc_id=%s, marking failed", doc_id)
            await mark_failed(pg, doc_id, ingestion_job_id, "no chunk rows found in PostgreSQL")
            return

        # Infer vector dimension from the first non-zero embedding
        vector_size = 0
        for chunk in chunks:
            emb = chunk.get("embedding")
            if emb and not all(v == 0.0 for v in emb):
                vector_size = len(emb)
                break

        coll_name = collection_name(tenant_id, vector_space, embedding_model, vector_size)
        if vector_size == 0:
            # Every embedding is zero-filled, i.e. embedding failed for all of
            # them. Indexing nothing but still marking the doc 'indexed' would
            # claim a doc that Qdrant doesn't have — fail it instead.
            logger.error("All embeddings failed for doc_id=%s, marking failed", doc_id)
            await mark_failed(pg, doc_id, ingestion_job_id, "all embeddings failed")
            return

        dims_ok, existing_size = await ensure_collection(qdrant, tenant_id, vector_space, embedding_model, vector_size)
        if not dims_ok:
            # Dimension mismatch: mark doc failed, do not touch the collection
            error_message = (
                f"Qdrant collection {coll_name} has dimension {existing_size}, "
                f"event vectors have {vector_size} — delete the collection manually to re-index"
            )
            await mark_failed(pg, doc_id, ingestion_job_id, error_message)
            return

        # Persist the target Qdrant collection name so delete/audit can find it later.
        async with pg.acquire() as conn:
            await conn.execute(
                "UPDATE chunks SET qdrant_collection = $2 WHERE id = ANY($1::uuid[])",
                chunk_ids, coll_name,
            )

        # Upsert to Qdrant
        points = []
        for chunk in chunks:
            embedding = chunk.get("embedding")
            if not embedding or all(v == 0.0 for v in embedding):
                continue  # skip failed embeddings

            chunk_id = chunk["chunk_id"]
            meta = chunk["metadata"]

            points.append(
                models.PointStruct(
                    id=chunk_id,
                    vector=embedding,
                    payload={
                        "doc_id": doc_id,
                        "chunk_id": chunk_id,
                        "tenant_id": tenant_id,
                        "content": chunk["content"],
                        "chunk_index": chunk["chunk_index"],
                        "classification": chunk["classification"],
                        "acl_tags": chunk["acl_tags"],
                        "source_type": source_type,
                        "page_number": meta.get("page_number", 1),
                        "section_title": meta.get("section_title", ""),
                        "created_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
            )

        if points:
            # Stable chunk IDs (content-hash based): unchanged chunks keep the
            # same point ID, so the upsert is idempotent — it overwrites in-place
            # and Qdrant does less internal work than a full delete+insert.
            # The pre-upsert delete cleans up orphaned chunks that were removed
            # by the re-chunk (e.g. paragraphs deleted from the source document).
            qdrant.delete(
                collection_name=coll_name,
                points_selector=models.FilterSelector(
                    filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key="doc_id",
                                match=models.MatchValue(value=doc_id),
                            )
                        ]
                    )
                ),
                wait=True,
            )
            qdrant.upsert(collection_name=coll_name, points=points, wait=True)

        # Mark document indexed (embeddings are already in PG chunks; no
        # per-chunk writeback needed here anymore)
        async with pg.acquire() as conn:
            await conn.execute(
                """
                UPDATE documents SET pipeline_status = 'indexed', updated_at = NOW()
                WHERE id = $1
                """,
                uuid.UUID(doc_id),
            )

        # One event = one doc: count it processed
        await increment_job_progress(pg, ingestion_job_id, processed=1)

        # Publish confirmation
        indexed_event = {
            "event_id": str(uuid.uuid4()),
            "event_type": "chunks_indexed",
            "tenant_id": tenant_id,
            "ingestion_job_id": ingestion_job_id,
            "doc_id": doc_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "status": "indexed",
            "qdrant_points": len(points),
            "pg_chunks": len(chunks),
        }

        await producer.send_and_wait(OUTPUT_TOPIC, indexed_event)
        logger.info("Indexed doc_id=%s: %d qdrant points, %d pg rows", doc_id, len(points), len(chunks))

    try:
        async for msg in consumer:
            event = msg.value
            doc_id = event.get("doc_id")
            job_id = event.get("ingestion_job_id")
            # Per-message safety net: retry transient errors inline; a poison
            # message is marked failed and dropped, never crashes the consumer
            # into a crash-redeliver loop.
            for attempt in range(1, MAX_MSG_ATTEMPTS + 1):
                try:
                    await process_event(event)
                    break
                except Exception as e:
                    if attempt < MAX_MSG_ATTEMPTS:
                        logger.warning(
                            "Transient error processing doc_id=%s (attempt %d/%d), retrying in 2s: %s",
                            doc_id, attempt, MAX_MSG_ATTEMPTS, e,
                        )
                        await asyncio.sleep(2)
                    else:
                        logger.exception(
                            "Message permanently failed for doc_id=%s after %d attempts; dropping",
                            doc_id, MAX_MSG_ATTEMPTS,
                        )
                        if doc_id:
                            await mark_failed(pg, doc_id, job_id, f"unhandled error: {e}")

    finally:
        await consumer.stop()
        await producer.stop()
        qdrant.close()
        await pg.close()


if __name__ == "__main__":
    asyncio.run(main())
