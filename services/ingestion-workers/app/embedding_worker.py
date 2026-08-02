"""
Embedding Worker: consumes chunked.text, calls embedding-service, publishes to embeddings.events.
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

from app.pipeline_config import get_ingestion_config

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("embedding-worker")

REDPANDA_BROKERS = os.getenv("REDPANDA_BROKERS", "localhost:19092")
EMBEDDING_SERVICE_URL = os.getenv("EMBEDDING_SERVICE_URL", "http://localhost:8400")
POSTGRES_URL = os.getenv("POSTGRES_URL", "postgresql://ragadmin:changeme_rag_2024@localhost:5432/ragpipeline")
INPUT_TOPIC = "chunked.text"
OUTPUT_TOPIC = "embeddings.events"
GROUP_ID = "embedding-group"
ZERO_FILL_DIMS = 384  # placeholder vector size for failed batches; indexer skips all-zero vectors


def parse_jsonb(value) -> dict | list:
    """asyncpg returns jsonb as str; normalize to parsed Python objects."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return {}
    return value or {}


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

        async def embed_texts(texts: list[str]) -> list:
            """Embed texts; on failure retry in halves, zero-fill only single-text failures."""
            try:
                resp = await http.post(
                    f"{EMBEDDING_SERVICE_URL}/embed/batch",
                    json={"texts": texts, "normalize": True},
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

        try:
            async for msg in consumer:
                event = msg.value
                chunk_refs = event.get("chunks", [])
                doc_id = event.get("doc_id", str(uuid.uuid4()))
                tenant_id = event.get("tenant_id")
                pipeline_name = event.get("pipeline_name") or event.get("payload", {}).get("pipeline_name")

                if not chunk_refs:
                    logger.warning("No chunks in event for doc_id=%s", doc_id)
                    continue

                config = await get_ingestion_config(pg, tenant_id, pipeline_name)
                batch_size = int(config["embedding"]["batch_size"])
                embedding_model = config["embedding"]["model"]

                logger.info("Embedding doc_id=%s chunks=%d", doc_id, len(chunk_refs))

                # ── Fetch chunk content from PostgreSQL (content never crosses MQ) ──
                chunk_ids = [uuid.UUID(c["chunk_id"]) for c in chunk_refs]
                async with pg.acquire() as conn:
                    rows = await conn.fetch(
                        "SELECT id, content, classification, acl_tags, metadata FROM chunks WHERE id = ANY($1::uuid[])",
                        chunk_ids,
                    )
                rows_by_id = {str(r["id"]): r for r in rows}

                # Rebuild full chunk entries in ref order; merge PG columns into metadata
                chunks = []
                for ref in chunk_refs:
                    row = rows_by_id.get(ref.get("chunk_id"))
                    if not row:
                        logger.warning("Chunk %s not found in PG, skipping", ref.get("chunk_id"))
                        continue
                    meta = dict(ref.get("metadata") or {})
                    meta["classification"] = row["classification"] or meta.get("classification", "internal")
                    acl_tags = parse_jsonb(row["acl_tags"])
                    meta["acl_tags"] = acl_tags if isinstance(acl_tags, list) else meta.get("acl_tags", [])
                    chunks.append({
                        "chunk_id": ref.get("chunk_id"),
                        "chunk_index": ref.get("chunk_index", 0),
                        "token_count": ref.get("token_count", 0),
                        "metadata": meta,
                        "content": row["content"] or "",
                    })

                if not chunks:
                    logger.warning("No chunk rows found in PG for doc_id=%s, skipping", doc_id)
                    continue

                # Extract texts
                texts = [c["content"] for c in chunks]

                # Call embedding service in batches.
                # NOTE: embedding-service /embed/batch does not accept a model parameter
                # (EmbedRequest = {texts, normalize}); the actual model is decided by the
                # service itself. We only record the configured model name downstream.
                all_embeddings = []
                for i in range(0, len(texts), batch_size):
                    batch = texts[i:i + batch_size]
                    before = len(all_embeddings)
                    all_embeddings.extend(await embed_texts(batch))
                    logger.debug(
                        "Embedded batch %d-%d/%d (%d vectors)",
                        i, min(i + batch_size, len(texts)), len(texts),
                        len(all_embeddings) - before,
                    )

                # Attach embeddings to chunks
                for idx, chunk in enumerate(chunks):
                    if idx < len(all_embeddings):
                        chunk["embedding"] = all_embeddings[idx]
                    chunk["embedding_model"] = embedding_model

                # Publish in slices: full 1024-dim embeddings are ~20KB/chunk as JSON,
                # a single event with many chunks can exceed the broker's max message size.
                EVENT_CHUNK_SLICE = 16
                total = len(chunks)
                for slice_start in range(0, total, EVENT_CHUNK_SLICE):
                    chunk_slice = chunks[slice_start : slice_start + EVENT_CHUNK_SLICE]
                    embedded_event = {
                        "event_id": str(uuid.uuid4()),
                        "event_type": "chunks_embedded",
                        "tenant_id": tenant_id,
                        "ingestion_job_id": event.get("ingestion_job_id"),
                        "doc_id": doc_id,
                        "first": slice_start == 0,
                        "final": slice_start + EVENT_CHUNK_SLICE >= total,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "embedding_model": embedding_model,
                        "chunks": chunk_slice,
                    }
                    if pipeline_name:
                        embedded_event["pipeline_name"] = pipeline_name
                    await producer.send_and_wait(OUTPUT_TOPIC, embedded_event)
                logger.info("Published %d embedded chunks for doc_id=%s", total, doc_id)

        finally:
            await consumer.stop()
            await producer.stop()
            await pg.close()


if __name__ == "__main__":
    asyncio.run(main())
