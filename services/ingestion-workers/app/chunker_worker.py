"""
Chunker Worker: consumes normalized.documents (metadata only), reads content
from PostgreSQL, chunks, stores chunks in PG, publishes references.
"""

import asyncio
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone

import asyncpg
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("chunker-worker")

REDPANDA_BROKERS = os.getenv("REDPANDA_BROKERS", "localhost:19092")
POSTGRES_URL = os.getenv("POSTGRES_URL", "postgresql://ragadmin:changeme_rag_2024@localhost:5432/ragpipeline")
INPUT_TOPIC = "normalized.documents"
OUTPUT_TOPIC = "chunked.text"
GROUP_ID = "chunker-group"

CHUNK_SIZE_CHARS = 2048
CHUNK_OVERLAP_CHARS = 512


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def chunk_text(text: str) -> list[dict]:
    """Split text into overlapping chunks, preserving paragraph boundaries."""
    if not text.strip():
        return []
    paragraphs = re.split(r'\n\s*\n', text)
    chunks = []
    current = ""
    chunk_idx = 0
    for para in paragraphs:
        para = para.strip()
        if not para:
            continue
        if len(para) > CHUNK_SIZE_CHARS:
            if current:
                chunks.append({"chunk_index": chunk_idx, "content": current.strip(), "token_count": estimate_tokens(current)})
                chunk_idx += 1
                current = ""
            start = 0
            while start < len(para):
                end = min(start + CHUNK_SIZE_CHARS, len(para))
                chunks.append({"chunk_index": chunk_idx, "content": para[start:end].strip(), "token_count": estimate_tokens(para[start:end])})
                chunk_idx += 1
                start = end - CHUNK_OVERLAP_CHARS
            continue
        if len(current) + len(para) > CHUNK_SIZE_CHARS and current:
            chunks.append({"chunk_index": chunk_idx, "content": current.strip(), "token_count": estimate_tokens(current)})
            chunk_idx += 1
            current = current[-CHUNK_OVERLAP_CHARS:] + "\n\n" + para if len(current) > CHUNK_OVERLAP_CHARS else para
        else:
            current = (current + "\n\n" + para) if current else para
    if current.strip():
        chunks.append({"chunk_index": chunk_idx, "content": current.strip(), "token_count": estimate_tokens(current)})
    return chunks


async def main():
    producer = AIOKafkaProducer(
        bootstrap_servers=REDPANDA_BROKERS,
        value_serializer=lambda v: json.dumps(v, default=str).encode("utf-8"),
    )
    await producer.start()

    consumer = AIOKafkaConsumer(
        INPUT_TOPIC, bootstrap_servers=REDPANDA_BROKERS, group_id=GROUP_ID,
        auto_offset_reset="earliest",
        value_deserializer=lambda v: json.loads(v.decode("utf-8")),
        max_poll_records=10,
    )
    await consumer.start()

    pg = await asyncpg.create_pool(POSTGRES_URL, min_size=2, max_size=10)

    logger.info("Chunker worker started. Chunk size: %d chars", CHUNK_SIZE_CHARS)

    try:
        async for msg in consumer:
            event = msg.value
            payload = event.get("payload", {})
            doc_id = payload.get("doc_id", str(uuid.uuid4()))
            tenant_id = payload.get("tenant_id")
            classification = payload.get("classification", "internal")

            logger.info("Chunking doc_id=%s", doc_id)

            # ── Read content from PostgreSQL ──
            async with pg.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT content_text, title, metadata FROM documents WHERE id = $1",
                    uuid.UUID(doc_id),
                )
                if not row:
                    logger.warning("Document %s not found in PG, skipping", doc_id)
                    continue
                text = row["content_text"] or ""
                title = row["title"] or ""
                doc_meta = json.loads(row["metadata"] or "{}")

            if not text.strip():
                logger.info("Empty content for doc_id=%s, skipping", doc_id)
                continue

            # ── Chunk ──
            raw_chunks = chunk_text(text)

            # ── Store chunks in PostgreSQL ──
            chunk_refs = []
            async with pg.acquire() as conn:
                for c in raw_chunks:
                    cid = str(uuid.uuid4())
                    await conn.execute(
                        """INSERT INTO chunks (id, doc_id, tenant_id, chunk_index, content,
                           token_count, chunk_type, classification, acl_tags, metadata)
                           VALUES ($1, $2, $3, $4, $5, $6, 'paragraph', $7, '[]', $8)""",
                        uuid.UUID(cid), uuid.UUID(doc_id),
                        uuid.UUID(tenant_id) if tenant_id else None,
                        c["chunk_index"], c["content"], c["token_count"],
                        classification, json.dumps({"section_title": title}),
                    )
                    chunk_refs.append({"chunk_id": cid, "chunk_index": c["chunk_index"], "token_count": c["token_count"]})

            # ── Update document status ──
            await conn.execute(
                "UPDATE documents SET pipeline_status = 'chunked', updated_at = NOW() WHERE id = $1",
                uuid.UUID(doc_id),
            )

            # ── Publish reference-only message ──
            chunked_event = {
                "event_id": str(uuid.uuid4()),
                "event_type": "document_chunked",
                "tenant_id": tenant_id,
                "ingestion_job_id": event.get("ingestion_job_id"),
                "doc_id": doc_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "chunks": chunk_refs,  # Just IDs + metadata, NOT full content
            }

            await producer.send_and_wait(OUTPUT_TOPIC, chunked_event)
            logger.info("Published %d chunk refs for doc_id=%s (message ~%d bytes)",
                        len(chunk_refs), doc_id, len(json.dumps(chunked_event)))

    finally:
        await consumer.stop()
        await producer.stop()
        await pg.close()


if __name__ == "__main__":
    asyncio.run(main())
