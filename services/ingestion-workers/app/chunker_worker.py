"""
Chunker Worker: consumes normalized.documents (metadata only), reads content
from PostgreSQL, chunks, stores chunks in PG, publishes a lightweight doc-level
event so the next stage reads chunks from PostgreSQL.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone

import asyncpg
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

from app.job_progress import increment_job_progress, make_error_entry
from app.pipeline_config import get_ingestion_config

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("chunker-worker")

MAX_MSG_ATTEMPTS = 3  # 1 initial try + 2 inline retries on transient errors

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


def _make_chunk(text: str, chunk_idx: int, elem_types: list[str]) -> dict:
    return {
        "chunk_index": chunk_idx,
        "content": text.strip(),
        "token_count": estimate_tokens(text),
        "source_elements": elem_types,
    }


def _preprocess_table_elements(elements: list[dict]) -> list[dict]:
    """Make table rows self-contained by prepending the detected header.

    A `Table` element is treated as the header. Each following `TableRow` gets
    the header text and header list injected into its text/metadata so that
    even a single-row chunk carries full column context.
    """
    processed: list[dict] = []
    current_header_text: str | None = None
    current_headers: list[str] | None = None

    for elem in elements:
        etype = elem.get("type", "NarrativeText")
        text = (elem.get("text") or "").strip()
        if not text:
            continue

        if etype == "Table":
            current_header_text = text
            current_headers = (elem.get("metadata") or {}).get("headers")
            processed.append(elem)
            continue

        if etype == "TableRow" and current_header_text:
            meta = dict(elem.get("metadata") or {})
            meta["headers"] = current_headers
            processed.append({
                **elem,
                "text": f"{current_header_text}\n{text}",
                "metadata": meta,
            })
            continue

        # Non-table element: clear table context.
        current_header_text = None
        current_headers = None
        processed.append(elem)

    return processed


def chunk_elements(
    elements: list[dict],
    chunk_size_chars: int,
    chunk_overlap_chars: int,
) -> list[dict]:
    """Element-aware chunking — never split inside an element unless it exceeds chunk_size.

    Elements are the atomic unit. Overlap is at element granularity: the last full
    element of chunk N becomes the first element of chunk N+1 (no character-level
    fragmenting), preserving type info in every chunk. Set chunk_overlap_chars=0
    to disable overlap entirely.

    Table rows are pre-processed so each row includes the table header, making
    the resulting chunks self-contained for semantic search and aggregation.
    """
    elements = _preprocess_table_elements(elements)
    if not elements:
        return []

    chunks = []
    current_texts: list[str] = []
    current_types: list[str] = []
    current_len = 0
    chunk_idx = 0

    def flush():
        nonlocal chunk_idx
        joined = "\n\n".join(current_texts)
        if joined.strip():
            chunks.append(_make_chunk(joined, chunk_idx, list(current_types)))
            chunk_idx += 1

    for i, elem in enumerate(elements):
        text = (elem.get("text") or "").strip()
        if not text:
            continue
        etype = elem.get("type", "NarrativeText")
        elem_len = len(text)

        # ── Oversized element: flush pending, then split this element internally ──
        if elem_len > chunk_size_chars:
            logger.debug("  elem %d: oversized (%d > %d), flushing then splitting", i, elem_len, chunk_size_chars)
            if current_texts:
                flush()
                current_texts.clear()
                current_types.clear()
                current_len = 0
            start = 0
            while start < elem_len:
                end = min(start + chunk_size_chars, elem_len)
                chunks.append(_make_chunk(text[start:end], chunk_idx, [etype]))
                chunk_idx += 1
                if end >= elem_len:
                    break
                start = max(end - chunk_overlap_chars, start + 1)
            continue

        # ── Would overflow? Flush, then carry over the last FULL element as overlap ──
        sep = 2 if current_texts else 0  # "\n\n"
        if current_len + sep + elem_len > chunk_size_chars and current_texts:
            logger.debug("  elem %d: overflow (%d + %d + %d > %d), flushing chunk %d",
                         i, current_len, sep, elem_len, chunk_size_chars, chunk_idx)
            flush()
            if chunk_overlap_chars > 0:
                last = current_texts[-1]
                # Only carry over the last element if it can coexist with the next
                # element in one chunk. Otherwise start fresh — no orphan fragments.
                if len(last) + 2 + elem_len <= chunk_size_chars:
                    current_texts = [last]
                    current_types = [current_types[-1]]
                    current_len = len(last)
                    logger.debug("  overlap: carried [%s] len=%d", current_types[-1][:20], current_len)
                else:
                    current_texts.clear()
                    current_types.clear()
                    current_len = 0
                    logger.debug("  overlap: skipped (last=%d + elem=%d > %d)", len(last), elem_len, chunk_size_chars)
            else:
                current_texts.clear()
                current_types.clear()
                current_len = 0

        current_texts.append(text)
        current_types.append(etype)
        current_len += (2 if len(current_texts) > 1 else 0) + elem_len

    # Flush remainder
    flush()
    logger.info(
        "chunk_elements: %d elements → %d chunks (size=%d overlap=%d)",
        sum(1 for e in elements if (e.get("text") or "").strip()),
        len(chunks), chunk_size_chars, chunk_overlap_chars,
    )
    return chunks


def chunk_text(text: str, chunk_size_chars: int, chunk_overlap_chars: int) -> list[dict]:
    """Split text into overlapping chunks, preserving paragraph boundaries.

    Legacy fallback used when content_elements is not available (old documents).
    """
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


async def mark_failed(pg, doc_id: str, ingestion_job_id, error: str):
    """Mark document failed (if the row exists) and count the failure on the job."""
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
        error_entry=make_error_entry(doc_id, "chunker", error),
    )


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

    logger.debug("Chunker worker started.")

    async def process_event(event):
        payload = event.get("payload", {})
        doc_id = payload.get("doc_id", str(uuid.uuid4()))
        tenant_id = payload.get("tenant_id") or event.get("tenant_id")
        pipeline_name = payload.get("pipeline_name") or event.get("pipeline_name")
        pipeline_snapshot = payload.get("pipeline_snapshot") or event.get("pipeline_snapshot")

        config = await get_ingestion_config(pg, tenant_id, pipeline_name, pipeline_snapshot)
        chunk_size_chars = int(config["chunking"]["chunk_size_chars"])
        chunk_overlap_chars = int(config["chunking"]["chunk_overlap_chars"])

        logger.debug("Chunking doc_id=%s", doc_id)

        # ── Read content from PostgreSQL ──
        async with pg.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT content_text, content_elements, title, classification, acl, metadata FROM documents WHERE id = $1",
                uuid.UUID(doc_id),
            )
        if not row:
            # Never skip silently: an uncounted doc leaves the job running forever.
            logger.warning("Document %s not found in PG, marking failed", doc_id)
            await mark_failed(pg, doc_id, event.get("ingestion_job_id"), "document not found in PostgreSQL")
            return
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
            logger.warning("Empty content for doc_id=%s, marking failed", doc_id)
            await mark_failed(pg, doc_id, event.get("ingestion_job_id"), "empty content")
            return

        # ── Chunk ──
        elements = parse_jsonb(row.get("content_elements"))
        if elements and isinstance(elements, list) and len(elements) > 0:
            first_len = len((elements[0].get("text") or "")) if elements else 0
            logger.debug(
                "Using element-aware chunking for doc_id=%s (%d elements, first=%d chars)",
                doc_id, len(elements), first_len,
            )
            raw_chunks = chunk_elements(elements, chunk_size_chars, chunk_overlap_chars)
            logger.debug("chunk_elements: %d elements → %d chunks", len(elements), len(raw_chunks))
        else:
            logger.debug("Using legacy paragraph-based chunking for doc_id=%s", doc_id)
            raw_chunks = chunk_text(text, chunk_size_chars, chunk_overlap_chars)

        # ── Store chunks with content-hash dedup ──
        chunk_refs = []
        async with pg.acquire() as conn:
            # Load old chunk hashes for this document
            old_rows = await conn.fetch(
                "SELECT id, content_hash FROM chunks WHERE doc_id = $1",
                uuid.UUID(doc_id),
            )
            old_by_hash: dict[str, str] = {}
            for r in old_rows:
                h = r["content_hash"]
                if h:
                    old_by_hash[h] = str(r["id"])

            new_ids = []
            for c in raw_chunks:
                content = c["content"]
                content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

                # Reuse old chunk ID if content is identical (hash match)
                reused_id = old_by_hash.get(content_hash)
                if reused_id is not None:
                    cid = reused_id
                    logger.debug("Reusing chunk %s (content unchanged)", cid[:8])
                else:
                    cid = str(uuid.uuid4())
                new_ids.append(cid)

                source_elems = c.get("source_elements", [])
                chunk_type = "paragraph"
                if any(t in ("Table", "TableRow") for t in source_elems):
                    chunk_type = "table"
                elif any(t in ("List", "ListItem") for t in source_elems):
                    chunk_type = "list"
                elif any(t == "Code" for t in source_elems):
                    chunk_type = "code"

                chunk_meta = {
                    "section_title": title,
                    "source_elements": source_elems,
                    "element_count": len(source_elems),
                }
                await conn.execute(
                    """INSERT INTO chunks (id, doc_id, tenant_id, chunk_index, content,
                       content_hash, token_count, chunk_type, classification, acl_tags, metadata)
                       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                       ON CONFLICT (id) DO UPDATE SET
                       chunk_index = EXCLUDED.chunk_index,
                       content = EXCLUDED.content,
                       content_hash = EXCLUDED.content_hash,
                       token_count = EXCLUDED.token_count,
                       chunk_type = EXCLUDED.chunk_type,
                       metadata = EXCLUDED.metadata""",
                    uuid.UUID(cid), uuid.UUID(doc_id),
                    uuid.UUID(tenant_id) if tenant_id else None,
                    c["chunk_index"], content, content_hash, c["token_count"],
                    chunk_type, classification, json.dumps(acl_tags), json.dumps(chunk_meta),
                )
                chunk_refs.append({
                    "chunk_id": cid,
                    "chunk_index": c["chunk_index"],
                    "token_count": c["token_count"],
                    "chunk_type": chunk_type,
                    "metadata": {
                        "acl_tags": acl_tags,
                        "classification": classification,
                        "section_title": title,
                        "source_elements": source_elems,
                        "element_count": len(source_elems),
                        "chunk_type": chunk_type,
                    },
                })

            # Delete orphan chunks (old chunks not in the new set)
            if new_ids:
                await conn.execute(
                    "DELETE FROM chunks WHERE doc_id = $1 AND id != ALL($2::uuid[])",
                    uuid.UUID(doc_id), [uuid.UUID(cid) for cid in new_ids],
                )
            reused_count = sum(1 for cid in new_ids if cid in old_by_hash.values())
            if reused_count:
                logger.debug(
                    "doc_id=%s: %d/%d chunks reused (hash match), %d new",
                    doc_id, reused_count, len(raw_chunks), len(raw_chunks) - reused_count,
                )

            # ── Update document status ──
            await conn.execute(
                "UPDATE documents SET pipeline_status = 'chunked', updated_at = NOW() WHERE id = $1",
                uuid.UUID(doc_id),
            )

        # ── Publish lightweight doc-level message ──
        # The embedding worker reads chunk refs + content from PostgreSQL by
        # doc_id, so we do not ship chunk lists through Kafka. This keeps messages
        # small regardless of document size or chunk count.
        chunked_event = {
            "event_id": str(uuid.uuid4()),
            "event_type": "document_chunked",
            "tenant_id": tenant_id,
            "ingestion_job_id": event.get("ingestion_job_id"),
            "doc_id": doc_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "chunk_count": len(chunk_refs),
        }
        if pipeline_name:
            chunked_event["pipeline_name"] = pipeline_name
        if pipeline_snapshot:
            chunked_event["pipeline_snapshot"] = pipeline_snapshot

        await producer.send_and_wait(OUTPUT_TOPIC, chunked_event)
        logger.info("Published chunking complete for doc_id=%s (%d chunks)",
                    doc_id, len(chunk_refs))

    try:
        async for msg in consumer:
            event = msg.value
            payload = event.get("payload") or {}
            doc_id = payload.get("doc_id")
            job_id = event.get("ingestion_job_id")
            # Per-message safety net: retry transient errors inline; a poison
            # message is marked failed and dropped, never crashes the consumer.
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
