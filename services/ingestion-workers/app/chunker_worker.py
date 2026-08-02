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

from app.pipeline_config import get_ingestion_config

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("chunker-worker")

REDPANDA_BROKERS = os.getenv("REDPANDA_BROKERS", "localhost:19092")
POSTGRES_URL = os.getenv("POSTGRES_URL", "postgresql://ragadmin:changeme_rag_2024@localhost:5432/ragpipeline")
INPUT_TOPIC = "normalized.documents"
OUTPUT_TOPIC = "chunked.text"
GROUP_ID = "chunker-group"


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def parse_jsonb(value) -> dict | list:
    """asyncpg returns jsonb as str; normalize to parsed Python objects."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return {}
    return value or {}


def chunk_text(text: str, chunk_size_chars: int, chunk_overlap_chars: int) -> list[dict]:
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
        if len(para) > chunk_size_chars:
            if current:
                chunks.append({"chunk_index": chunk_idx, "content": current.strip(), "token_count": estimate_tokens(current)})
                chunk_idx += 1
                current = ""
            start = 0
            while start < len(para):
                end = min(start + chunk_size_chars, len(para))
                chunks.append({"chunk_index": chunk_idx, "content": para[start:end].strip(), "token_count": estimate_tokens(para[start:end])})
                chunk_idx += 1
                if end >= len(para):
                    break
                start = max(end - chunk_overlap_chars, start + 1)
            continue
        if len(current) + len(para) > chunk_size_chars and current:
            chunks.append({"chunk_index": chunk_idx, "content": current.strip(), "token_count": estimate_tokens(current)})
            chunk_idx += 1
            current = current[-chunk_overlap_chars:] + "\n\n" + para if len(current) > chunk_overlap_chars else para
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

    logger.info("Chunker worker started.")

    try:
        async for msg in consumer:
            event = msg.value
            payload = event.get("payload", {})
            doc_id = payload.get("doc_id", str(uuid.uuid4()))
            tenant_id = payload.get("tenant_id") or event.get("tenant_id")
            pipeline_name = payload.get("pipeline_name") or event.get("pipeline_name")

            config = await get_ingestion_config(pg, tenant_id, pipeline_name)
            chunk_size_chars = int(config["chunking"]["chunk_size_chars"])
            chunk_overlap_chars = int(config["chunking"]["chunk_overlap_chars"])

            logger.info("Chunking doc_id=%s", doc_id)

            # ── Read content from PostgreSQL ──
            async with pg.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT content_text, title, classification, acl, metadata FROM documents WHERE id = $1",
                    uuid.UUID(doc_id),
                )
            if not row:
                logger.warning("Document %s not found in PG, skipping", doc_id)
                continue
            text = row["content_text"] or ""
            title = row["title"] or ""
            classification = row["classification"] or payload.get("classification", "internal")
            doc_meta = parse_jsonb(row["metadata"])
            doc_acl = parse_jsonb(row["acl"])
            acl_tags = doc_meta.get("acl_tags")
            if not isinstance(acl_tags, list) or not acl_tags:
                acl_tags = doc_acl.get("groups", []) if isinstance(doc_acl, dict) else []
            if not isinstance(acl_tags, list):
                acl_tags = []

            if not text.strip():
                logger.info("Empty content for doc_id=%s, skipping", doc_id)
                continue

            # ── Chunk ──
            raw_chunks = chunk_text(text, chunk_size_chars, chunk_overlap_chars)

            # ── Store chunks in PostgreSQL (idempotent re-crawl: drop old chunks first) ──
            chunk_refs = []
            chunk_meta = {"acl_tags": acl_tags, "classification": classification, "section_title": title}
            async with pg.acquire() as conn:
                await conn.execute("DELETE FROM chunks WHERE doc_id = $1", uuid.UUID(doc_id))
                for c in raw_chunks:
                    cid = str(uuid.uuid4())
                    await conn.execute(
                        """INSERT INTO chunks (id, doc_id, tenant_id, chunk_index, content,
                           token_count, chunk_type, classification, acl_tags, metadata)
                           VALUES ($1, $2, $3, $4, $5, $6, 'paragraph', $7, $8, $9)""",
                        uuid.UUID(cid), uuid.UUID(doc_id),
                        uuid.UUID(tenant_id) if tenant_id else None,
                        c["chunk_index"], c["content"], c["token_count"],
                        classification, json.dumps(acl_tags), json.dumps({"section_title": title}),
                    )
                    chunk_refs.append({
                        "chunk_id": cid,
                        "chunk_index": c["chunk_index"],
                        "token_count": c["token_count"],
                        "metadata": chunk_meta,
                    })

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
            if pipeline_name:
                chunked_event["pipeline_name"] = pipeline_name

            await producer.send_and_wait(OUTPUT_TOPIC, chunked_event)
            logger.info("Published %d chunk refs for doc_id=%s (message ~%d bytes)",
                        len(chunk_refs), doc_id, len(json.dumps(chunked_event)))

    finally:
        await consumer.stop()
        await producer.stop()
        await pg.close()


if __name__ == "__main__":
    asyncio.run(main())
