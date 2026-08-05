"""
LiteLLM proxy generator adapter.

Talks to a LiteLLM/OpenAI-compatible `/chat/completions` endpoint.
Supports both sync and streaming generation.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, AsyncIterator

import httpx

from .base import BaseGenerator, GenerationRequest, GenerationResponse

logger = logging.getLogger(__name__)

LITELLM_URL = os.getenv("LITELLM_URL", "http://localhost:4000")
LITELLM_KEY = os.getenv("LITELLM_KEY", "sk-litellm-master-key-change-me")


class LiteLLMGenerator(BaseGenerator):
    """Generator backed by a LiteLLM-compatible proxy."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 90.0,
        stream_timeout: float = 120.0,
    ):
        self.base_url = (base_url or LITELLM_URL).rstrip("/")
        self.api_key = api_key or LITELLM_KEY
        self.timeout = timeout
        self.stream_timeout = stream_timeout
        self._client = httpx.AsyncClient()

    async def generate(self, req: GenerationRequest) -> GenerationResponse:
        body = self._build_body(req)
        for attempt in range(3):
            try:
                resp = await self._client.post(
                    f"{self.base_url}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=body,
                    timeout=self.timeout,
                )
                resp.raise_for_status()
                data = resp.json()
                choice = data.get("choices", [{}])[0]
                message = choice.get("message", {}) if isinstance(choice, dict) else {}
                return GenerationResponse(
                    text=message.get("content", ""),
                    model=data.get("model", req.model),
                    usage=data.get("usage"),
                    finish_reason=choice.get("finish_reason"),
                )
            except Exception as e:
                if attempt < 2:
                    logger.warning("LLM attempt %d/3 failed: %s", attempt + 1, e)
                    import asyncio

                    await asyncio.sleep(2**attempt)
                else:
                    logger.error("LLM generation failed after 3 attempts: %s", e)
                    raise

        # Should never reach here; raise to satisfy type checker.
        raise RuntimeError("Generation failed — exhausted retries")

    async def generate_stream(
        self, req: GenerationRequest
    ) -> AsyncIterator[str]:
        body = self._build_body(req)
        body["stream"] = True

        try:
            async with self._client.stream(
                "POST",
                f"{self.base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json=body,
                timeout=self.stream_timeout,
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    payload = line[6:]
                    if payload in ("[DONE]", ""):
                        continue
                    try:
                        chunk = json.loads(payload)
                        content = (
                            chunk.get("choices", [{}])[0]
                            .get("delta", {})
                            .get("content", "")
                        )
                        if content:
                            yield content
                    except (json.JSONDecodeError, KeyError, IndexError):
                        continue
        except Exception as e:
            logger.error("LLM streaming failed: %s", e)
            yield f"\n[Streaming error: {e}]"

    def _build_body(self, req: GenerationRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": req.model,
            "messages": [{"role": "user", "content": req.prompt}],
            "temperature": req.temperature,
            "max_tokens": req.max_tokens,
        }
        for key in ("top_p", "top_k", "presence_penalty", "frequency_penalty"):
            if key in req.extra:
                body[key] = req.extra[key]
        return body

    async def close(self) -> None:
        await self._client.aclose()
