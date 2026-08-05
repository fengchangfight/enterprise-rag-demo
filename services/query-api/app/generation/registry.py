"""
Generator registry.

Maps a generator name to a factory. The default is the LiteLLM proxy adapter.
Add new adapters by calling register_generator() at import time or startup.
"""

from __future__ import annotations

import logging
import os
from typing import Callable

from .base import BaseGenerator
from .litellm_generator import LiteLLMGenerator

logger = logging.getLogger(__name__)

GeneratorFactory = Callable[[], BaseGenerator]

_registry: dict[str, GeneratorFactory] = {
    "litellm": lambda: LiteLLMGenerator(
        base_url=os.getenv("LITELLM_URL"),
        api_key=os.getenv("LITELLM_KEY"),
    ),
}

DEFAULT_GENERATOR = os.getenv("RAG_GENERATOR", "litellm")


def register_generator(name: str, factory: GeneratorFactory) -> None:
    """Register a new generator factory."""
    _registry[name] = factory
    logger.info("Registered generator: %s", name)


def get_generator(name: str | None = None) -> BaseGenerator:
    """Return a generator instance by name (default: env RAG_GENERATOR or 'litellm')."""
    key = name or DEFAULT_GENERATOR
    factory = _registry.get(key)
    if factory is None:
        raise ValueError(
            f"Unknown generator '{key}'. Available: {list(_registry.keys())}"
        )
    return factory()


def list_generators() -> list[str]:
    """Return available generator names."""
    return list(_registry.keys())
