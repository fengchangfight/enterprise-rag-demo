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
import httpx
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("indexer-worker")

REDPANDA_BROKERS = os.getenv("REDPANDA_BROKERS", "localhost:19092")
QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6334")
OPENFGA_URL = os.getenv("OPENFGA_URL", "http://openfga:8080")
POSTGRES_URL = os.getenv("POSTGRES_URL", "postgresql://ragadmin:changeme_rag_2024@localhost:5432/ragpipeline")
INPUT_TOPIC = "embeddings.events"
OUTPUT_TOPIC = "indexing.events"
GROUP_ID = "indexer-group"


def collection_name(tenant_id: str) -> str:
    return f"rag_{tenant_id.replace('-', '_')}"


async def ensure_collection(qdrant: QdrantClient, tenant_id: str):
    """Create Qdrant collection for tenant if it doesn't exist."""
    coll_name = collection_name(tenant_id)
    try:
        qdrant.get_collection(coll_name)
        logger.debug("Collection %s exists", coll_name)
    except (UnexpectedResponse, Exception):
        qdrant.create_collection(
            collection_name=coll_name,
            vectors_config=models.VectorParams(
                size=384,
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
        logger.info("Created collection %s", coll_name)


async def write_acl_tuples(doc_id: str, tenant_id: str, chunks: list[dict]):
    """Write ACL relationships to OpenFGA for newly indexed document."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            # Get store ID
            stores_resp = await http.get(f"{OPENFGA_URL}/stores")
            if stores_resp.status_code != 200:
                logger.warning("OpenFGA stores list failed")
                return
            stores = stores_resp.json().get("stores", [])
            if not stores:
                logger.debug("No OpenFGA stores available")
                return
            store_id = stores[0]["id"]

            # Build tuples: document belongs to tenant, owner can read
            tuples = [
                {
                    "user": f"tenant:{tenant_id}",
                    "relation": "tenant",
                    "object": f"document:{doc_id}",
                }
            ]

            # Add owner tuple from chunk metadata (first chunk's ACL info)
            if chunks:
                meta = chunks[0].get("metadata", {})
                acl_tags = meta.get("acl_tags", [])
                for tag in acl_tags:
                    if ":" in tag:
                        obj_type, obj_id = tag.split(":", 1)
                        tuples.append({
                            "user": f"user:{obj_id}",
                            "relation": "viewer_dept",
                            "object": f"document:{doc_id}",
                        })
                        break  # one viewer_dept tuple per doc

            # Write to OpenFGA
            body = {"writes": {"tuple_keys": tuples}}
            write_resp = await http.post(
                f"{OPENFGA_URL}/stores/{store_id}/write",
                json=body,
                headers={"Content-Type": "application/json"},
            )
            if write_resp.status_code == 200:
                logger.info("OpenFGA: wrote %d ACL tuples for doc_id=%s", len(tuples), doc_id)
            else:
                logger.warning("OpenFGA write failed: %s", write_resp.text[:200])

    except Exception as e:
        logger.warning("OpenFGA ACL write failed (non-critical): %s", e)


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
            source_type = "unknown"

            if not chunks:
                continue

            logger.info("Indexing doc_id=%s chunks=%d tenant=%s", doc_id, len(chunks), tenant_id)

            coll_name = collection_name(tenant_id)
            await ensure_collection(qdrant, tenant_id)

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

                # Update document status
                await conn.execute(
                    """
                    UPDATE documents SET pipeline_status = 'indexed', updated_at = NOW()
                    WHERE id = $1
                    """,
                    uuid.UUID(doc_id),
                )

            # Write ACL tuples to OpenFGA
            await write_acl_tuples(doc_id, tenant_id, chunks)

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
