"""
Abstract base for LLM generators.

All LLM backends (LiteLLM proxy, direct DeepSeek, Ollama, etc.) implement
BaseGenerator so the RAG pipeline can switch providers without changing
orchestration code.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncIterator


@dataclass
class GenerationRequest:
    """Normalized request to an LLM generator."""

    prompt: str
    model: str
    temperature: float = 0.3
    max_tokens: int = 4096
    stream: bool = False
    # Extra provider-specific params (e.g. top_p, presence_penalty)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class GenerationResponse:
    """Normalized response from an LLM generator."""

    text: str
    model: str = ""
    usage: dict[str, Any] | None = None
    finish_reason: str | None = None


class BaseGenerator(ABC):
    """Provider-agnostic async LLM interface."""

    @abstractmethod
    async def generate(self, req: GenerationRequest) -> GenerationResponse:
        """Generate a complete response for the given prompt."""
        raise NotImplementedError

    @abstractmethod
    async def generate_stream(
        self, req: GenerationRequest
    ) -> AsyncIterator[str]:
        """Stream response tokens for the given prompt."""
        raise NotImplementedError

    async def close(self) -> None:
        """Release resources. Override when the generator holds clients."""
        return None
