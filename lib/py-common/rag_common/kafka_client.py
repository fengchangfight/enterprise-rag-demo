"""
Redpanda/Kafka client wrapper for RAG Pipeline.
Handles message serialization, topic creation, and consumer group management.
"""

import asyncio
import json
import logging
from typing import Any, AsyncIterator, Callable

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.errors import KafkaError
from pydantic import BaseModel

logger = logging.getLogger(__name__)


class KafkaClient:
    """Wrapper around aiokafka producer/consumer for RAG pipeline events."""

    def __init__(self, bootstrap_servers: str, client_id: str = "rag-pipeline"):
        self.bootstrap_servers = bootstrap_servers
        self.client_id = client_id
        self._producer: AIOKafkaProducer | None = None

    async def start_producer(self) -> None:
        self._producer = AIOKafkaProducer(
            bootstrap_servers=self.bootstrap_servers,
            client_id=f"{self.client_id}-producer",
            value_serializer=lambda v: json.dumps(v, default=str).encode("utf-8"),
            compression_type="gzip",
            acks="all",
            max_in_flight_requests_per_connection=5,
            retry_backoff_ms=100,
        )
        await self._producer.start()
        logger.info("Kafka producer started: %s", self.bootstrap_servers)

    async def stop_producer(self) -> None:
        if self._producer:
            await self._producer.stop()
            logger.info("Kafka producer stopped")

    async def publish(
        self,
        topic: str,
        event: BaseModel | dict[str, Any],
        key: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Publish an event to a Redpanda topic."""
        if not self._producer:
            raise RuntimeError("Producer not started. Call start_producer() first.")

        if isinstance(event, BaseModel):
            value = event.model_dump(mode="json")
        else:
            value = event

        key_bytes = key.encode("utf-8") if key else None
        header_tuples = [
            (k.encode("utf-8"), v.encode("utf-8")) for k, v in (headers or {}).items()
        ]

        try:
            await self._producer.send_and_wait(
                topic, value=value, key=key_bytes, headers=header_tuples
            )
        except KafkaError as e:
            logger.error("Failed to publish to %s: %s", topic, e)
            raise

    async def publish_batch(
        self,
        topic: str,
        events: list[BaseModel | dict[str, Any]],
        key_fn: Callable[[Any], str] | None = None,
    ) -> None:
        """Publish multiple events to a Redpanda topic."""
        if not self._producer:
            raise RuntimeError("Producer not started.")

        batch = self._producer.create_batch()
        for event in events:
            if isinstance(event, BaseModel):
                value = event.model_dump(mode="json")
            else:
                value = event

            key_bytes = key_fn(event).encode("utf-8") if key_fn else None
            value_bytes = json.dumps(value, default=str).encode("utf-8")

            metadata = batch.append(key=key_bytes, value=value_bytes, timestamp=None)
            if metadata is None:
                # Batch full, send and create new
                await self._producer.send_batch(batch, topic)
                batch = self._producer.create_batch()
                batch.append(key=key_bytes, value=value_bytes, timestamp=None)

        if batch.record_count() > 0:
            await self._producer.send_batch(batch, topic)

    async def create_consumer(
        self,
        topic: str,
        group_id: str,
        auto_offset_reset: str = "earliest",
        enable_auto_commit: bool = True,
        max_poll_records: int = 100,
    ) -> AIOKafkaConsumer:
        """Create a consumer for a specific topic and consumer group."""
        consumer = AIOKafkaConsumer(
            topic,
            bootstrap_servers=self.bootstrap_servers,
            group_id=group_id,
            client_id=f"{self.client_id}-{group_id}",
            auto_offset_reset=auto_offset_reset,
            enable_auto_commit=enable_auto_commit,
            max_poll_records=max_poll_records,
            value_deserializer=lambda v: json.loads(v.decode("utf-8")),
            session_timeout_ms=30000,
            heartbeat_interval_ms=3000,
            max_poll_interval_ms=300000,
        )
        await consumer.start()
        logger.info("Consumer started: topic=%s group=%s", topic, group_id)
        return consumer

    async def consume(
        self,
        topic: str,
        group_id: str,
        handler: Callable[[dict[str, Any]], Any],
        max_retries: int = 3,
    ) -> None:
        """Consume messages and process with handler. Never exits."""
        consumer = await self.create_consumer(topic, group_id)
        try:
            async for msg in consumer:
                retries = 0
                while retries <= max_retries:
                    try:
                        await handler(msg.value)
                        break
                    except Exception as e:
                        retries += 1
                        if retries > max_retries:
                            logger.error(
                                "Handler failed after %d retries for topic %s: %s",
                                max_retries,
                                topic,
                                e,
                            )
                            # Publish to DLQ
                            await self.publish(
                                f"{topic}.dlq",
                                {
                                    "original_topic": topic,
                                    "error": str(e),
                                    "message": msg.value,
                                    "timestamp": msg.timestamp,
                                },
                            )
                        else:
                            backoff = 2**retries
                            logger.warning(
                                "Handler retry %d/%d in %ds: %s",
                                retries,
                                max_retries,
                                backoff,
                                e,
                            )
                            await asyncio.sleep(backoff)
        finally:
            await consumer.stop()
