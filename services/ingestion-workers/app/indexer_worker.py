"""
Indexer Worker: consumes embeddings.events, upserts to Qdrant + PostgreSQL.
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

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("indexer-worker")

REDPANDA_BROKERS = os.getenv("REDPANDA_BROKERS", "localhost:19092")
QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6334")
POSTGRES_URL = os.getenv("POSTGRES_URL", "postgresql://ragadmin:changeme_rag_2024@localhost:5432/ragpipeline")
INPUT_TOPIC = "embeddings.events"
OUTPUT_TOPIC = "indexing.events"
GROUP_ID = "indexer-group"


def collection_name(tenant_id: str) -> str:
    return f"rag_{tenant_id.replace('-', '_')}"


async def ensure_collection(qdrant: QdrantClient, tenant_id: str, vector_size: int) -> tuple[bool, int | None]:
    """Create Qdrant collection for tenant if it doesn't exist.

    Returns (ok, existing_size). ok is False when the collection already
    exists with a different vector dimension (caller must not index;
    the collection is never auto-deleted).
    """
    coll_name = collection_name(tenant_id)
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
        )
        # Create payload indexes
        qdrant.create_payload_index(
            collection_name=coll_name,
            field_name="classification",
            field_schema=models.PayloadSchemaType.KEYWORD,
        )
        qdrant.create_payload_index(
            collection_name=coll_name,
            field_name="acl_tags",
            field_schema=models.PayloadSchemaType.KEYWORD,
        )
        qdrant.create_payload_index(
            collection_name=coll_name,
            field_name="source_type",
            field_schema=models.PayloadSchemaType.KEYWORD,
        )
        logger.info("Created collection %s (dim=%d)", coll_name, vector_size)
        return True, None


async def update_job_progress(pg, ingestion_job_id: str | None, processed_delta: int = 0, failed_delta: int = 0):
    """Increment ingestion job counters; mark completed when all docs are accounted for."""
    if not ingestion_job_id:
        return
    try:
        job_uuid = uuid.UUID(str(ingestion_job_id))
    except (ValueError, AttributeError):
        return
    try:
        async with pg.acquire() as conn:
            await conn.execute(
                """
                UPDATE ingestion_jobs
                SET processed_docs = processed_docs + $2,
                    failed_docs = failed_docs + $3,
                    status = CASE
                        WHEN processed_docs + $2 + failed_docs + $3 >= total_docs AND total_docs > 0
                        THEN 'completed' ELSE status END,
                    completed_at = CASE
                        WHEN processed_docs + $2 + failed_docs + $3 >= total_docs AND total_docs > 0
                        THEN NOW() ELSE completed_at END
                WHERE id = $1
                """,
                job_uuid, processed_delta, failed_delta,
            )
    except Exception as e:
        logger.warning("Failed to update job progress for job_id=%s: %s", ingestion_job_id, e)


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

    try:
        async for msg in consumer:
            event = msg.value
            chunks = event.get("chunks", [])
            doc_id = event.get("doc_id", str(uuid.uuid4()))
            tenant_id = event.get("tenant_id", str(uuid.uuid4()))
            ingestion_job_id = event.get("ingestion_job_id")
            is_final = event.get("final", True)
            source_type = "unknown"

            if not chunks:
                continue

            logger.info("Indexing doc_id=%s chunks=%d tenant=%s", doc_id, len(chunks), tenant_id)

            # Infer vector dimension from the first non-zero embedding in the event
            vector_size = 0
            for chunk in chunks:
                emb = chunk.get("embedding")
                if emb and not all(v == 0.0 for v in emb):
                    vector_size = len(emb)
                    break

            coll_name = collection_name(tenant_id)
            if vector_size > 0:
                dims_ok, existing_size = await ensure_collection(qdrant, tenant_id, vector_size)
                if not dims_ok:
                    # Dimension mismatch: mark doc failed, do not touch the collection
                    error_message = (
                        f"Qdrant collection {coll_name} has dimension {existing_size}, "
                        f"event vectors have {vector_size} — delete the collection manually to re-index"
                    )
                    async with pg.acquire() as conn:
                        await conn.execute(
                            "UPDATE documents SET pipeline_status = 'failed', error_message = $2, updated_at = NOW() WHERE id = $1",
                            uuid.UUID(doc_id), error_message,
                        )
                    await update_job_progress(pg, ingestion_job_id, failed_delta=1)
                    continue

            # Upsert to Qdrant
            points = []
            for chunk in chunks:
                embedding = chunk.get("embedding")
                if not embedding or all(v == 0.0 for v in embedding):
                    continue  # skip failed embeddings

                chunk_id = chunk.get("chunk_id", str(uuid.uuid4()))
                meta = chunk.get("metadata", {})

                points.append(
                    models.PointStruct(
                        id=chunk_id,
                        vector=embedding,
                        payload={
                            "doc_id": doc_id,
                            "chunk_id": chunk_id,
                            "tenant_id": tenant_id,
                            "content": chunk.get("content", ""),
                            "chunk_index": chunk.get("chunk_index", 0),
                            "classification": meta.get("classification", "internal"),
                            "acl_tags": meta.get("acl_tags", []),
                            "source_type": source_type,
                            "page_number": meta.get("page_number", 1),
                            "section_title": meta.get("section_title", ""),
                            "created_at": datetime.now(timezone.utc).isoformat(),
                        },
                    )
                )

            if points:
                # Idempotent re-crawl: chunk_ids are regenerated per crawl,
                # so drop this doc's existing points before upserting.
                # Only the first slice of a doc deletes, or later slices would
                # wipe the points written by earlier ones.
                if event.get("first", True):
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

            # Insert into PostgreSQL
            async with pg.acquire() as conn:
                for chunk in chunks:
                    chunk_id = chunk.get("chunk_id", str(uuid.uuid4()))
                    meta = chunk.get("metadata", {})
                    embedding = chunk.get("embedding")

                    await conn.execute(
                        """
                        INSERT INTO chunks (id, doc_id, tenant_id, chunk_index, content,
                            token_count, embedding, chunk_type, classification, acl_tags, metadata)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                        ON CONFLICT (id) DO UPDATE SET
                            content = EXCLUDED.content,
                            embedding = EXCLUDED.embedding,
                            metadata = EXCLUDED.metadata
                        """,
                        uuid.UUID(chunk_id),
                        uuid.UUID(doc_id),
                        uuid.UUID(tenant_id),
                        chunk.get("chunk_index", 0),
                        chunk.get("content", ""),
                        chunk.get("token_count", 0),
                        embedding,
                        meta.get("chunk_type", "paragraph"),
                        meta.get("classification", "internal"),
                        json.dumps(meta.get("acl_tags", [])),
                        json.dumps(meta),
                    )

                # Update document status (only once all slices of this doc are indexed)
                if is_final:
                    await conn.execute(
                        """
                        UPDATE documents SET pipeline_status = 'indexed', updated_at = NOW()
                        WHERE id = $1
                        """,
                        uuid.UUID(doc_id),
                    )

            # Update ingestion job progress once per doc (on the final slice)
            if is_final:
                await update_job_progress(pg, ingestion_job_id, processed_delta=1)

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

    finally:
        await consumer.stop()
        await producer.stop()
        qdrant.close()
        await pg.close()


if __name__ == "__main__":
    asyncio.run(main())
