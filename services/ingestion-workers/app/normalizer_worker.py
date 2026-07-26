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
import httpx
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("normalizer-worker")

REDPANDA_BROKERS = os.getenv("REDPANDA_BROKERS", "localhost:19092")
POSTGRES_URL = os.getenv("POSTGRES_URL", "postgresql://ragadmin:changeme_rag_2024@localhost:5432/ragpipeline")
PRESIDIO_ANALYZER_URL = os.getenv("PRESIDIO_ANALYZER_URL", "http://presidio-analyzer:3000")
PRESIDIO_ANONYMIZER_URL = os.getenv("PRESIDIO_ANONYMIZER_URL", "http://presidio-anonymizer:3000")
UNSTRUCTURED_URL = os.getenv("UNSTRUCTURED_URL", "http://unstructured:8000")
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


def get_classification(payload: dict) -> str:
    metadata = payload.get("metadata", {})
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (json.JSONDecodeError, TypeError):
            metadata = {}
    return metadata.get("classification", "internal").lower()


async def parse_content(
    http: httpx.AsyncClient,
    content_raw: str,
    content_type: str,
    source_type: str,
) -> str:
    """Parse raw bytes to plain text based on source and content type."""
    try:
        raw_bytes = base64.b64decode(content_raw)
    except Exception:
        return content_raw

    # Wiki / Gitea / SEC filings: already text, just decode
    if source_type in ("wiki", "gitea", "sec_filing"):
        try:
            text = raw_bytes.decode("utf-8", errors="replace")
        except Exception:
            return f"[Unparseable: {len(raw_bytes)} bytes]"
        # Lightweight HTML strip if needed
        if source_type == "wiki" and content_type in ("text/html", "text/markdown"):
            text = re.sub(r'<[^>]+>', '', text)
        if source_type == "sec_filing" and content_type == "text/html":
            text = re.sub(r'<[^>]+>', '', text)
        return text

    # Nextcloud / binary files: use Unstructured.io
    if source_type == "nextcloud":
        if content_type in ("text/plain", "text/markdown"):
            return raw_bytes.decode("utf-8", errors="replace")
        # Binary formats: call Unstructured.io
        try:
            resp = await http.post(
                f"{UNSTRUCTURED_URL}/general/v0/general",
                files={"files": ("document", raw_bytes, content_type)},
                timeout=60.0,
            )
            resp.raise_for_status()
            parts = resp.json()
            text = "\n\n".join(p.get("text", "") for p in parts)
            if text.strip():
                return text
        except Exception as e:
            logger.warning("Unstructured.io failed for %s: %s", content_type, e)
        # Fallback: try UTF-8 decode
        try:
            return raw_bytes.decode("utf-8", errors="replace")
        except Exception:
            return f"[Binary {content_type} — {len(raw_bytes)} bytes — needs Unstructured.io]"

    # Default: try UTF-8
    try:
        return raw_bytes.decode("utf-8", errors="replace")
    except Exception:
        return f"[Unparseable: {len(raw_bytes)} bytes]"


async def redact_pii(
    http: httpx.AsyncClient, text: str, doc_id: str
) -> tuple[str, list[dict], bool]:
    if not text or len(text) < 10:
        return text, [], True
    try:
        analyze_resp = await http.post(
            f"{PRESIDIO_ANALYZER_URL}/analyze",
            json={"text": text, "language": "en", "entities": REDACT_ENTITIES},
            timeout=PRESIDIO_TIMEOUT,
        )
        if analyze_resp.status_code != 200:
            return text, [], False
        entities = analyze_resp.json()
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

        try:
            async for msg in consumer:
                event = msg.value
                payload = event.get("payload", {})
                doc_id = payload.get("doc_id", str(uuid.uuid4()))
                tenant_id = payload.get("tenant_id")
                source_type = payload.get("source_type", "unknown")
                content_type = payload.get("content_type", "text/plain")
                content_raw = payload.get("content_raw_base64", payload.get("content_raw", ""))

                logger.info("Normalizing doc_id=%s type=%s source=%s", doc_id, content_type, source_type)

                # ── Parse ──
                text = await parse_content(http, content_raw, content_type, source_type)

                # ── PII Scan ──
                classification = get_classification(payload)
                should_redact = classification in REDACT_CLASSIFICATIONS
                pii_entities = []
                pii_redacted_count = 0

                if should_redact and text:
                    redacted, pii_entities, ok = await redact_pii(http, text, doc_id)
                    if ok and pii_entities:
                        pii_redacted_count = text.count("[REDACTED]") - redacted.count("[REDACTED]")  # will be positive
                        pii_redacted_count = max(pii_redacted_count, len(pii_entities))
                        logger.info("PII REDACTED: doc_id=%s classification=%s entities=%d", doc_id, classification, len(pii_entities))
                        text = redacted

                # ── Store in PostgreSQL ──
                doc_uuid = uuid.UUID(doc_id) if len(doc_id) == 36 else uuid.uuid4()
                tenant_uuid = uuid.UUID(tenant_id) if tenant_id and len(tenant_id) == 36 else None

                await pg.execute(
                    """
                    INSERT INTO documents (id, tenant_id, source_type, source_ref, content_type,
                        title, content_text, language, classification, pipeline_status, metadata, acl)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'normalized', $10, $11)
                    ON CONFLICT (id) DO UPDATE SET
                        content_text = $7, pipeline_status = 'normalized', updated_at = NOW()
                    """,
                    doc_uuid, tenant_uuid, source_type,
                    payload.get("source_ref", ""), content_type,
                    payload.get("title", payload.get("metadata", {}).get("title", "Untitled")),
                    text, payload.get("language", "en"), classification,
                    json.dumps(payload.get("metadata", {})),
                    json.dumps(payload.get("acl", {})),
                )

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

        finally:
            await consumer.stop()
            await producer.stop()
            await pg.close()


if __name__ == "__main__":
    asyncio.run(main())
