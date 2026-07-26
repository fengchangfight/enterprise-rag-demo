"""
Embedding Worker: consumes chunked.text, calls embedding-service, publishes to embeddings.events.
"""

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timezone

import httpx
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("embedding-worker")

REDPANDA_BROKERS = os.getenv("REDPANDA_BROKERS", "localhost:19092")
EMBEDDING_SERVICE_URL = os.getenv("EMBEDDING_SERVICE_URL", "http://localhost:8400")
INPUT_TOPIC = "chunked.text"
OUTPUT_TOPIC = "embeddings.events"
GROUP_ID = "embedding-group"
BATCH_SIZE = int(os.getenv("EMBEDDING_BATCH_SIZE", "32"))
EMBEDDING_MODEL = "all-MiniLM-L6-v2"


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

    async with httpx.AsyncClient(timeout=60.0) as http:
        logger.info("Embedding worker started. Embedding URL: %s", EMBEDDING_SERVICE_URL)

        try:
            async for msg in consumer:
                event = msg.value
                chunks = event.get("chunks", [])
                doc_id = event.get("doc_id", str(uuid.uuid4()))
                tenant_id = event.get("tenant_id")

                if not chunks:
                    logger.warning("No chunks in event for doc_id=%s", doc_id)
                    continue

                logger.info("Embedding doc_id=%s chunks=%d", doc_id, len(chunks))

                # Extract texts
                texts = [c["content"] for c in chunks]

                # Call embedding service in batches
                all_embeddings = []
                for i in range(0, len(texts), BATCH_SIZE):
                    batch = texts[i:i + BATCH_SIZE]
                    try:
                        resp = await http.post(
                            f"{EMBEDDING_SERVICE_URL}/embed/batch",
                            json={"texts": batch, "normalize": True},
                        )
                        resp.raise_for_status()
                        data = resp.json()
                        all_embeddings.extend(data["embeddings"])
                        logger.debug(
                            "Embedded batch %d-%d/%d (%dms)",
                            i, min(i + BATCH_SIZE, len(texts)), len(texts),
                            int(data.get("latency_ms", 0)),
                        )
                    except Exception as e:
                        logger.error("Embedding batch failed: %s", e)
                        # Fill failed batch with zeros
                        dims = 384
                        all_embeddings.extend([[0.0] * dims] * len(batch))

                # Attach embeddings to chunks
                for idx, chunk in enumerate(chunks):
                    if idx < len(all_embeddings):
                        chunk["embedding"] = all_embeddings[idx]
                    chunk["embedding_model"] = EMBEDDING_MODEL

                embedded_event = {
                    "event_id": str(uuid.uuid4()),
                    "event_type": "chunks_embedded",
                    "tenant_id": tenant_id,
                    "ingestion_job_id": event.get("ingestion_job_id"),
                    "doc_id": doc_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "embedding_model": EMBEDDING_MODEL,
                    "chunks": chunks,
                }

                await producer.send_and_wait(OUTPUT_TOPIC, embedded_event)
                logger.info("Published embedded chunks for doc_id=%s", doc_id)

        finally:
            await consumer.stop()
            await producer.stop()


if __name__ == "__main__":
    asyncio.run(main())
