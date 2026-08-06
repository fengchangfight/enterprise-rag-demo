"""
Normalizer Worker: consumes raw.documents, parses content, stores in PG,
publishes metadata-only reference to normalized.documents.

Message size: <1KB (doc_id + metadata only). Content stored in PostgreSQL.
"""

import asyncio
import base64
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone

import asyncpg
import boto3
import httpx
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

from app.job_progress import increment_job_progress, make_error_entry
from app.pipeline_config import get_ingestion_config

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("normalizer-worker")

MAX_MSG_ATTEMPTS = 3  # 1 initial try + 2 inline retries on transient errors

REDPANDA_BROKERS = os.getenv("REDPANDA_BROKERS", "localhost:19092")
POSTGRES_URL = os.getenv("POSTGRES_URL", "postgresql://ragadmin:changeme_rag_2024@localhost:5432/ragpipeline")
PRESIDIO_ANALYZER_URL = os.getenv("PRESIDIO_ANALYZER_URL", "http://presidio-analyzer:3000")
PRESIDIO_ANONYMIZER_URL = os.getenv("PRESIDIO_ANONYMIZER_URL", "http://presidio-anonymizer:3000")
UNSTRUCTURED_URL = os.getenv("UNSTRUCTURED_URL", "http://unstructured:8000")
MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "minio:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "changeme_minio_2024")
INPUT_TOPIC = "raw.documents"
OUTPUT_TOPIC = "normalized.documents"
AUDIT_TOPIC = "audit.events"
GROUP_ID = "normalizer-group"

REDACT_CLASSIFICATIONS = {"public", "internal"}
REDACT_ENTITIES = [
    "PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD",
    "US_SSN", "US_PASSPORT", "IBAN_CODE", "IP_ADDRESS", "DATE_OF_BIRTH",
]
PRESIDIO_TIMEOUT = float(os.getenv("PRESIDIO_TIMEOUT", "15.0"))


def download_from_minio(content_ref: str) -> bytes:
    """Download raw bytes from MinIO for an s3://bucket/key reference.

    Blocking boto3 call — must be run via asyncio.to_thread.
    """
    path = content_ref[len("s3://"):] if content_ref.startswith("s3://") else content_ref
    bucket, _, key = path.partition("/")
    if not bucket or not key:
        raise ValueError(f"Invalid content_ref: {content_ref}")
    client = boto3.client(
        "s3",
        endpoint_url=f"http://{MINIO_ENDPOINT}",
        aws_access_key_id=MINIO_ACCESS_KEY,
        aws_secret_access_key=MINIO_SECRET_KEY,
    )
    obj = client.get_object(Bucket=bucket, Key=key)
    return obj["Body"].read()


def get_classification(payload: dict) -> str:
    metadata = payload.get("metadata", {})
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (json.JSONDecodeError, TypeError):
            metadata = {}
    return metadata.get("classification", "internal").lower()


def strip_nulls(obj):
    """Recursively remove NUL bytes from strings inside JSON-serializable structures.

    PostgreSQL TEXT / JSONB reject \\u0000, so every value that ends up in PG must
    pass through this before json.dumps().
    """
    if isinstance(obj, str):
        return obj.replace("\x00", "")
    if isinstance(obj, dict):
        return {k: strip_nulls(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [strip_nulls(v) for v in obj]
    return obj


async def parse_content(
    http: httpx.AsyncClient,
    content_raw: str,
    content_type: str,
    source_type: str,
) -> tuple[str, list[dict] | None]:
    """Parse raw bytes to plain text + structured elements.

    Returns (text, elements | None).
    - text: plain text for full-text search / PII redaction / chunking fallback
    - elements: structured element array for element-aware chunking;
      None means "no structure available, use text-only fallback"
    """
    try:
        raw_bytes = base64.b64decode(content_raw)
    except Exception:
        return content_raw, None

    # Wiki / Gitea / SEC filings: already text, just decode
    if source_type in ("wiki", "gitea", "sec_filing"):
        try:
            text = raw_bytes.decode("utf-8", errors="replace")
        except Exception:
            return f"[Unparseable: {len(raw_bytes)} bytes]", None
        # Lightweight HTML strip if needed
        if source_type == "wiki" and content_type in ("text/html", "text/markdown"):
            text = re.sub(r'<[^>]+>', '', text)
        if source_type == "sec_filing" and content_type == "text/html":
            text = re.sub(r'<[^>]+>', '', text)
        return text, [{"type": "NarrativeText", "text": text}]

    # Nextcloud / binary files: use doc-parser (slim Unstructured drop-in)
    if source_type == "nextcloud":
        if content_type in ("text/plain", "text/markdown"):
            text = raw_bytes.decode("utf-8", errors="replace")
            return text, [{"type": "NarrativeText", "text": text}]
        # Binary formats: call doc-parser
        try:
            resp = await http.post(
                f"{UNSTRUCTURED_URL}/general/v0/general",
                files={"files": ("document", raw_bytes, content_type)},
                timeout=60.0,
            )
            resp.raise_for_status()
            parts = resp.json()
            # Preserve structured elements for element-aware chunking
            elements = [
                {"type": p.get("type", "NarrativeText"),
                 "text": p.get("text", ""),
                 "element_id": p.get("element_id", ""),
                 "metadata": p.get("metadata", {})}
                for p in parts
                if p.get("text", "").strip()
            ]
            text = "\n\n".join(e["text"] for e in elements)
            if text.strip():
                return text, elements
        except Exception as e:
            logger.warning("doc-parser failed for %s: %s", content_type, e)
        # Fallback: try UTF-8 decode
        try:
            text = raw_bytes.decode("utf-8", errors="replace")
            return text, [{"type": "NarrativeText", "text": text}]
        except Exception:
            return f"[Binary {content_type} — {len(raw_bytes)} bytes — needs doc-parser]", None

    # Default: try UTF-8
    try:
        text = raw_bytes.decode("utf-8", errors="replace")
        return text, [{"type": "NarrativeText", "text": text}]
    except Exception:
        return f"[Unparseable: {len(raw_bytes)} bytes]", None


async def redact_pii(
    http: httpx.AsyncClient, text: str, doc_id: str, entities: list[str] | None = None
) -> tuple[str, list[dict], bool]:
    if not text or len(text) < 10:
        return text, [], True
    try:
        # Analyze in windows: a single huge text can OOM the analyzer's NLP model.
        WINDOW = 8000
        wanted = entities or REDACT_ENTITIES
        entities = []
        for start in range(0, len(text), WINDOW):
            window = text[start : start + WINDOW]
            analyze_resp = await http.post(
                f"{PRESIDIO_ANALYZER_URL}/analyze",
                json={"text": window, "language": "en", "entities": wanted},
                timeout=PRESIDIO_TIMEOUT,
            )
            if analyze_resp.status_code != 200:
                return text, [], False
            for e in analyze_resp.json():
                e["start"] += start
                e["end"] += start
                entities.append(e)
        if not entities:
            return text, [], True
        anon_resp = await http.post(
            f"{PRESIDIO_ANONYMIZER_URL}/anonymize",
            json={"text": text, "anonymizers": {"DEFAULT": {"type": "replace", "new_value": "[REDACTED]"}}, "analyzer_results": entities},
            timeout=PRESIDIO_TIMEOUT,
        )
        if anon_resp.status_code == 200:
            redacted = anon_resp.json().get("text", text)
            summary = [{"type": e.get("entity_type", "UNKNOWN"), "score": round(e.get("score", 0.0), 3)} for e in entities]
            return redacted, summary, True
        return text, [], False
    except Exception as e:
        logger.error("Presidio error for %s: %s", doc_id, e)
        return text, [], False


async def mark_failed(pg, doc_id: str, ingestion_job_id, error: str):
    """Mark document failed, count the failure on the job, and append to error_log."""
    try:
        async with pg.acquire() as conn:
            try:
                doc_uuid = uuid.UUID(doc_id)
            except (ValueError, AttributeError, TypeError):
                doc_uuid = None
            if doc_uuid is not None:
                await conn.execute(
                    "UPDATE documents SET pipeline_status = 'failed', error_message = $2, updated_at = NOW() WHERE id = $1",
                    doc_uuid, error[:1000],
                )
    except Exception as e:
        logger.error("Failed to mark document failed for doc_id=%s: %s", doc_id, e)
    await increment_job_progress(
        pg, ingestion_job_id, failed=1,
        error_entry=make_error_entry(doc_id, "normalizer", error),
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

    async with httpx.AsyncClient() as http:
        logger.info("Normalizer worker started. Unstructured: %s", UNSTRUCTURED_URL)

        async def process_event(event):
            payload = event.get("payload", {})
            doc_id = payload.get("doc_id", str(uuid.uuid4()))
            tenant_id = payload.get("tenant_id")
            pipeline_name = payload.get("pipeline_name")
            pipeline_snapshot = payload.get("pipeline_snapshot")
            source_type = payload.get("source_type", "unknown")
            content_type = payload.get("content_type", "text/plain")

            logger.info("Normalizing doc_id=%s type=%s source=%s", doc_id, content_type, source_type)

            try:
                # ── Fetch raw content: MinIO reference (new) or inline base64 (legacy crawler) ──
                content_ref = payload.get("content_ref")
                if content_ref:
                    raw_bytes = await asyncio.to_thread(download_from_minio, content_ref)
                    content_raw = base64.b64encode(raw_bytes).decode("utf-8")
                else:
                    content_raw = payload.get("content_raw_base64", payload.get("content_raw", ""))

                config = await get_ingestion_config(pg, tenant_id, pipeline_name, pipeline_snapshot)
                redaction = config["redaction"]

                # ── Parse ──
                text, elements = await parse_content(http, content_raw, content_type, source_type)
                # PG TEXT columns reject NUL bytes — strip them right after
                # parsing so PII redaction and every downstream stage see clean text.
                text = text.replace("\x00", "")

                # ── PII Scan ──
                classification = get_classification(payload)
                redact_classifications = set(redaction.get("classifications") or REDACT_CLASSIFICATIONS)
                redact_entities = redaction.get("entities") or REDACT_ENTITIES
                should_redact = bool(redaction.get("enabled", True)) and classification in redact_classifications
                pii_entities = []
                pii_redacted_count = 0

                if should_redact and text:
                    redacted, pii_entities, ok = await redact_pii(http, text, doc_id, redact_entities)
                    if ok and pii_entities:
                        pii_redacted_count = text.count("[REDACTED]") - redacted.count("[REDACTED]")  # will be positive
                        pii_redacted_count = max(pii_redacted_count, len(pii_entities))
                        logger.info("PII REDACTED: doc_id=%s classification=%s entities=%d", doc_id, classification, len(pii_entities))
                        text = redacted

                # ── Store in PostgreSQL ──
                doc_uuid = uuid.UUID(doc_id) if len(doc_id) == 36 else uuid.uuid4()
                tenant_uuid = uuid.UUID(tenant_id) if tenant_id and len(tenant_id) == 36 else None

                # Sanitize every text/JSON field before it hits PostgreSQL
                title = strip_nulls(payload.get("title", payload.get("metadata", {}).get("title", "Untitled")))
                source_ref = strip_nulls(payload.get("source_ref", ""))
                metadata_json = json.dumps(strip_nulls(payload.get("metadata", {})))
                acl_json = json.dumps(strip_nulls(payload.get("acl", {})))
                elements_json = json.dumps(strip_nulls(elements)) if elements else None

                await pg.execute(
                    """
                    INSERT INTO documents (id, tenant_id, source_type, source_ref, content_type,
                        title, content_text, content_elements, language, classification, pipeline_status, metadata, acl)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'normalized', $11, $12)
                    ON CONFLICT (id) DO UPDATE SET
                        title = $6, content_text = $7, content_elements = $8,
                        metadata = $11, acl = $12, pipeline_status = 'normalized', updated_at = NOW()
                    """,
                    doc_uuid, tenant_uuid, source_type,
                    source_ref, content_type,
                    title, text, elements_json,
                    payload.get("language", "en"), classification,
                    metadata_json, acl_json,
                )
            except Exception as e:
                logger.exception("Normalizer failed for doc_id=%s: %s", doc_id, e)
                await mark_failed(pg, doc_id, event.get("ingestion_job_id"), str(e))
                return

            # ── Publish reference-only message ──
            normalized = {
                "event_id": str(uuid.uuid4()),
                "event_type": "document_normalized",
                "tenant_id": tenant_id,
                "ingestion_job_id": event.get("ingestion_job_id"),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "payload": {
                    "doc_id": doc_id,
                    "source_type": source_type,
                    "source_ref": payload.get("source_ref", ""),
                    "title": payload.get("title", payload.get("metadata", {}).get("title", "Untitled")),
                    "language": payload.get("language", "en"),
                    "classification": classification,
                    "pii_scan": {
                        "scanned": True,
                        "classification": classification,
                        "redacted": should_redact and pii_redacted_count > 0,
                        "entities_found": len(pii_entities),
                        "redactions_count": pii_redacted_count,
                        "entity_types": list({e["type"] for e in pii_entities}),
                    },
                },
            }
            if pipeline_name:
                normalized["payload"]["pipeline_name"] = pipeline_name
            if pipeline_snapshot:
                normalized["payload"]["pipeline_snapshot"] = pipeline_snapshot

            await producer.send_and_wait(OUTPUT_TOPIC, normalized)
            logger.info("Published normalized ref doc_id=%s (message ~%d bytes)", doc_id, len(json.dumps(normalized)))

            # ── Audit ──
            if pii_entities and pii_redacted_count > 0:
                await producer.send_and_wait(AUDIT_TOPIC, {
                    "event_id": str(uuid.uuid4()),
                    "event_type": "pii_redacted_ingest",
                    "tenant_id": tenant_id,
                    "user_id": "system",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "payload": {
                        "action": "redact", "resource": "document", "resource_id": doc_id,
                        "details": {"classification": classification, "entities_found": len(pii_entities),
                                    "redactions_count": pii_redacted_count,
                                    "entity_types": list({e["type"] for e in pii_entities}),
                                    "stage": "normalizer", "defense_layer": 1},
                        "status": "success",
                    },
                })

        try:
            async for msg in consumer:
                event = msg.value
                payload = event.get("payload") or {}
                doc_id = payload.get("doc_id")
                job_id = event.get("ingestion_job_id")
                # Per-message safety net: transient PG/Redpanda errors get inline
                # retries; a poison message is marked failed and dropped instead of
                # crashing the consumer into a crash-redeliver loop.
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
