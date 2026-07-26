"""
Smart Query Router — classifies queries by complexity and routes to
appropriate model tier. Saves cost by sending simple queries to cheap models.

Tiers:
  cheap    — ollama:deepseek-r1:1.5b  (~0 tokens cost, fast, good for lookup)
  standard — ollama:deepseek-r1:8b    (balanced)
  premium  — ollama:deepseek-r1:70b or cloud gpt-4o (complex reasoning)

Classification heuristics (lightweight, no LLM call):
  1. Query length: <5 words → probably simple lookup
  2. Question type: "what is X" → lookup; "compare X and Y" → complex
  3. Context size: few retrieved chunks → simple; many → complex
  4. Keyword signals: "explain", "analyze", "compare", "why" → complex

Production upgrade: use a tiny classifier model (e.g., BERT-tiny fine-tuned)
instead of heuristics.
"""

import logging
import os
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)

ROUTING_ENABLED = os.getenv("SMART_ROUTING_ENABLED", "true").lower() == "true"

# Model mapping per tier (configurable)
ROUTING_MODELS = {
    "cheap": os.getenv("ROUTING_MODEL_CHEAP", "deepseek-cheap"),
    "standard": os.getenv("ROUTING_MODEL_STANDARD", "deepseek-standard"),
    "premium": os.getenv("ROUTING_MODEL_PREMIUM", "gpt-4o-fallback"),
}

# Complexity features
SIMPLE_PATTERNS = [
    r"^(what|who|where|when)\s+(is|are|was|were)\s",
    r"^(define|definition\s+of)\s",
    r"^(how\s+(many|much|long|often))\s",
    r"^(show|list|find|get|fetch)\s+(me\s+)?(the\s+)?",
    r"\b(policy|policies)\s+(for|on|about)\s",
]

COMPLEX_PATTERNS = [
    r"\b(compare|contrast|versus|vs\.?|difference\s+between)\b",
    r"\b(analyze|analysis|evaluate|assess|critique)\b",
    r"\b(explain|elaborate|describe\s+in\s+detail)\b",
    r"\b(why|how\s+does|how\s+do|what\s+causes?)\b",
    r"\b(summarize|synthesize|overview|breakdown)\b",
    r"\b(implications?|consequences?|impact\s+(of|on))\b",
    r"\b(recommend|suggestion|propose|best\s+practice)\b",
    r"\b(trade.?off|pros?\s+and\s+cons?|advantages?\s+and\s+disadvantages?)\b",
]

MULTI_HOP_SIGNALS = [
    r"\b(then|after\s+that|subsequently|following\s+that)\b",
    r"\b(also|additionally|furthermore|moreover|in\s+addition)\b",
    r"\b(first|second|third|finally|lastly)\b",
    r"\b(both|each|respectively)\b.*\b(and|or)\b.*\b(both|each|respectively)\b",
    r".*\?.*\?.*",  # Multiple question marks
]


class QueryComplexity(Enum):
    SIMPLE = "simple"       # Factual lookup, single hop
    STANDARD = "standard"   # Normal RAG query
    COMPLEX = "complex"     # Multi-hop, reasoning, comparison


@dataclass
class RoutingDecision:
    complexity: QueryComplexity
    model: str
    temperature: float
    max_tokens: int
    reasoning: str
    confidence: float  # 0-1


class QueryRouter:
    """
    Classify query complexity and route to model tier.
    Goal: 70%+ of queries go to cheap model, saving cost.
    """

    def __init__(self):
        self.stats: dict[str, int] = {"simple": 0, "standard": 0, "complex": 0}

    def classify(
        self,
        query: str,
        num_retrieved_chunks: int = 0,
        avg_chunk_score: float = 0.0,
    ) -> RoutingDecision:
        """
        Classify query complexity based on heuristics.
        Returns RoutingDecision with model + params.
        """
        if not ROUTING_ENABLED:
            return RoutingDecision(
                complexity=QueryComplexity.STANDARD,
                model=ROUTING_MODELS["standard"],
                temperature=0.3,
                max_tokens=4096,
                reasoning="Smart routing disabled. Using default model.",
                confidence=1.0,
            )

        query_lower = query.lower().strip()
        word_count = len(query_lower.split())
        signals = []

        # ── Signal 1: Query length ──
        if word_count <= 5:
            signals.append(("short_query", -1, 0.6))  # (signal, direction, weight)
        elif word_count >= 20:
            signals.append(("long_query", +1, 0.3))

        # ── Signal 2: Question patterns ──
        simple_matches = 0
        for pattern in SIMPLE_PATTERNS:
            if re.search(pattern, query_lower):
                simple_matches += 1
        if simple_matches > 0:
            signals.append(("simple_pattern", -1, min(simple_matches * 0.3, 0.8)))

        complex_matches = 0
        for pattern in COMPLEX_PATTERNS:
            if re.search(pattern, query_lower):
                complex_matches += 1
        if complex_matches > 0:
            signals.append(("complex_pattern", +1, min(complex_matches * 0.4, 1.0)))

        # ── Signal 3: Multi-hop indicators ──
        multi_hop_matches = 0
        for pattern in MULTI_HOP_SIGNALS:
            if re.search(pattern, query_lower):
                multi_hop_matches += 1
        if multi_hop_matches > 0:
            signals.append(("multi_hop", +2, min(multi_hop_matches * 0.5, 1.0)))

        # ── Signal 4: Query has question mark ──
        if query.strip().endswith("?"):
            signals.append(("explicit_question", -0.5, 0.2))

        # ── Signal 5: Retrieval quality ──
        if num_retrieved_chunks < 5 and avg_chunk_score < 0.4:
            signals.append(("low_retrieval_quality", +0.5, 0.3))

        # ── Compute complexity score ──
        if not signals:
            return RoutingDecision(
                complexity=QueryComplexity.STANDARD,
                model=ROUTING_MODELS["standard"],
                temperature=0.3,
                max_tokens=4096,
                reasoning="No strong signals. Defaulting to standard.",
                confidence=0.5,
            )

        total_score = sum(direction * weight for _, direction, weight in signals)
        total_weight = sum(abs(weight) for _, _, weight in signals)
        normalized = total_score / total_weight if total_weight > 0 else 0

        signal_desc = ", ".join(f"{s}({d:+d}×{w:.1f})" for s, d, w in signals)

        # ── Decision ──
        if normalized <= -0.3:
            complexity = QueryComplexity.SIMPLE
            model = ROUTING_MODELS["cheap"]
            temperature = 0.1
            max_tokens = 1024
            reasoning = f"Simple lookup detected: {signal_desc} (score={normalized:.2f})"
        elif normalized >= 0.3:
            complexity = QueryComplexity.COMPLEX
            model = ROUTING_MODELS["premium"]
            temperature = 0.5
            max_tokens = 8192
            reasoning = f"Complex reasoning needed: {signal_desc} (score={normalized:.2f})"
        else:
            complexity = QueryComplexity.STANDARD
            model = ROUTING_MODELS["standard"]
            temperature = 0.3
            max_tokens = 4096
            reasoning = f"Standard query: {signal_desc} (score={normalized:.2f})"

        self.stats[complexity.value] += 1
        confidence = min(abs(normalized) * 2, 1.0)

        logger.info(
            "Router: %s → %s model=%s (conf=%.2f) — %s",
            complexity.value, model, model, confidence, reasoning,
        )

        return RoutingDecision(
            complexity=complexity,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            reasoning=reasoning,
            confidence=confidence,
        )

    def get_stats(self) -> dict[str, Any]:
        total = sum(self.stats.values()) or 1
        return {
            "total_routed": total,
            "simple_pct": round(self.stats["simple"] / total * 100, 1),
            "standard_pct": round(self.stats["standard"] / total * 100, 1),
            "complex_pct": round(self.stats["complex"] / total * 100, 1),
            "cheap_model_hit_rate": round(self.stats["simple"] / total * 100, 1),
            "estimated_cost_saved": f"{self.stats['simple'] * 0.8 + self.stats['standard'] * 0.2:.1f}x vs all-premium",
        }
