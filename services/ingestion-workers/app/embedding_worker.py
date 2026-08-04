"""
Embedding Worker: consumes chunked.text, calls embedding-service, writes the
vectors back to PG chunks.embedding, then publishes a reference-only event
(chunk_ids + metadata, no content, no vectors) to embeddings.events.
"""

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timezone

import asyncpg
import httpx
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

from app.job_progress import increment_job_progress, make_error_entry
from app.pipeline_config import get_ingestion_config

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("embedding-worker")

MAX_MSG_ATTEMPTS = 3  # 1 initial try + 2 inline retries on transient errors

REDPANDA_BROKERS = os.getenv("REDPANDA_BROKERS", "localhost:19092")
EMBEDDING_SERVICE_URL = os.getenv("EMBEDDING_SERVICE_URL", "http://localhost:8400")
POSTGRES_URL = os.getenv("POSTGRES_URL", "postgresql://ragadmin:changeme_rag_2024@localhost:5432/ragpipeline")
INPUT_TOPIC = "chunked.text"
OUTPUT_TOPIC = "embeddings.events"
GROUP_ID = "embedding-group"
ZERO_FILL_DIMS = 1024  # placeholder vector size for failed batches; indexer skips all-zero vectors


def parse_jsonb(value) -> dict | list:
    """asyncpg returns jsonb as str; normalize to parsed Python objects."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return {}
    return value or {}


async def mark_failed(pg, doc_id: str, ingestion_job_id, error: str):
    """Count a doc-level failure on the job (embedding stage has no doc writeback)."""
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
        error_entry=make_error_entry(doc_id, "embedding", error),
    )


async def main():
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

    pg = await asyncpg.create_pool(POSTGRES_URL, min_size=2, max_size=10)

    async with httpx.AsyncClient(timeout=60.0) as http:
        logger.info("Embedding worker started. Embedding URL: %s", EMBEDDING_SERVICE_URL)

        async def embed_texts(texts: list[str], model: str | None = None) -> list:
            """Embed texts; on failure retry in halves, zero-fill only single-text failures."""
            body: dict = {"texts": texts, "normalize": True}
            if model:
                body["model"] = model
            try:
                resp = await http.post(
                    f"{EMBEDDING_SERVICE_URL}/embed/batch",
                    json=body,
                )
                resp.raise_for_status()
                return resp.json()["embeddings"]
            except Exception as e:
                detail = ""
                if isinstance(e, httpx.HTTPStatusError):
                    detail = f" body={e.response.text[:200]}"
                if len(texts) == 1:
                    logger.error("Embedding failed for single text: %s%s", e, detail)
                    return [[0.0] * ZERO_FILL_DIMS]
                mid = len(texts) // 2
                logger.warning(
                    "Embedding batch of %d failed (%s%s); retrying in halves",
                    len(texts), e, detail,
                )
                return await embed_texts(texts[:mid]) + await embed_texts(texts[mid:])

        async def process_event(event):
            chunk_refs = event.get("chunks", [])
            doc_id = event.get("doc_id", str(uuid.uuid4()))
            tenant_id = event.get("tenant_id")
            pipeline_name = event.get("pipeline_name") or event.get("payload", {}).get("pipeline_name")

            if not chunk_refs:
                # Never skip silently: an uncounted doc leaves the job running forever.
                logger.warning("No chunks in event for doc_id=%s, marking failed", doc_id)
                await mark_failed(pg, doc_id, event.get("ingestion_job_id"), "no chunks in event")
                return

            config = await get_ingestion_config(pg, tenant_id, pipeline_name)
            batch_size = int(config["embedding"]["batch_size"])
            embedding_model = config["embedding"]["model"]
            vector_space = config.get("vector_space") or "general"

            logger.info("Embedding doc_id=%s chunks=%d vector_space=%s model=%s", doc_id, len(chunk_refs), vector_space, embedding_model)

            # ── Fetch chunk content + embedding from PostgreSQL ──
            chunk_ids = [uuid.UUID(c["chunk_id"]) for c in chunk_refs]
            async with pg.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT id, content, embedding, classification, acl_tags, metadata FROM chunks WHERE id = ANY($1::uuid[])",
                    chunk_ids,
                )
            rows_by_id = {str(r["id"]): r for r in rows}

            # Rebuild chunk entries; split into new (needs embed) vs reused (already has vector)
            new_chunks = []
            reused_chunks = []
            for ref in chunk_refs:
                row = rows_by_id.get(ref.get("chunk_id"))
                if not row:
                    logger.warning("Chunk %s not found in PG, skipping", ref.get("chunk_id"))
                    continue
                meta = dict(ref.get("metadata") or {})
                meta["classification"] = row["classification"] or meta.get("classification", "internal")
                acl_tags = parse_jsonb(row["acl_tags"])
                meta["acl_tags"] = acl_tags if isinstance(acl_tags, list) else meta.get("acl_tags", [])
                entry = {
                    "chunk_id": ref.get("chunk_id"),
                    "chunk_index": ref.get("chunk_index", 0),
                    "token_count": ref.get("token_count", 0),
                    "metadata": meta,
                    "content": row["content"] or "",
                }
                existing_embedding = row.get("embedding")
                if existing_embedding and not all(v == 0.0 for v in existing_embedding):
                    entry["embedding"] = existing_embedding
                    reused_chunks.append(entry)
                else:
                    new_chunks.append(entry)

            if not new_chunks and not reused_chunks:
                logger.warning("No chunk rows found in PG for doc_id=%s, marking failed", doc_id)
                await mark_failed(pg, doc_id, event.get("ingestion_job_id"), "no chunk rows found in PostgreSQL")
                return

            if reused_chunks:
                logger.info(
                    "doc_id=%s: %d chunks reused (embedding cached), %d new to embed",
                    doc_id, len(reused_chunks), len(new_chunks),
                )

            # ── Embed only new chunks ──
            if new_chunks:
                texts = [c["content"] for c in new_chunks]
                all_embeddings = []
                for i in range(0, len(texts), batch_size):
                    batch = texts[i:i + batch_size]
                    before = len(all_embeddings)
                    all_embeddings.extend(await embed_texts(batch, model=embedding_model))
                    logger.debug(
                        "Embedded batch %d-%d/%d (%d vectors)",
                        i, min(i + batch_size, len(texts)), len(texts),
                        len(all_embeddings) - before,
                    )
                for idx, chunk in enumerate(new_chunks):
                    if idx < len(all_embeddings):
                        chunk["embedding"] = all_embeddings[idx]
                    chunk["embedding_model"] = embedding_model

            # ── Write new embeddings back to PostgreSQL ──
            if new_chunks:
                async with pg.acquire() as conn:
                    await conn.executemany(
                        "UPDATE chunks SET embedding = $2, vector_space = $3, embedding_model = $4 WHERE id = $1",
                        [
                            (uuid.UUID(c["chunk_id"]), c.get("embedding"), vector_space, embedding_model)
                            for c in new_chunks
                            if c.get("embedding") is not None
                        ],
                    )

            # ── Publish one reference-only event per doc ──
            # No content, no vectors, no slicing — the indexer reads
            # everything from PostgreSQL by chunk_id.
            all_chunks = new_chunks + reused_chunks
            embedded_event = {
                "event_id": str(uuid.uuid4()),
                "event_type": "chunks_embedded",
                "tenant_id": tenant_id,
                "ingestion_job_id": event.get("ingestion_job_id"),
                "doc_id": doc_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "vector_space": vector_space,
                "embedding_model": embedding_model,
                "chunks": [
                    {
                        "chunk_id": c["chunk_id"],
                        "chunk_index": c["chunk_index"],
                        "token_count": c["token_count"],
                        "metadata": c["metadata"],
                    }
                    for c in all_chunks
                ],
            }
            if pipeline_name:
                embedded_event["pipeline_name"] = pipeline_name
            await producer.send_and_wait(OUTPUT_TOPIC, embedded_event)
            logger.info("Wrote %d new + %d reused embeddings to PG, published refs for doc_id=%s (message ~%d bytes)",
                        len(new_chunks), len(reused_chunks), doc_id, len(json.dumps(embedded_event)))

        try:
            async for msg in consumer:
                event = msg.value
                doc_id = event.get("doc_id")
                job_id = event.get("ingestion_job_id")
                # Per-message safety net: retry transient errors inline; a poison
                # message is counted failed and dropped, never crashes the consumer.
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
            await pg.close()


if __name__ == "__main__":
    asyncio.run(main())
