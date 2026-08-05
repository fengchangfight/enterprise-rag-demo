"""
Confidence scoring for the RAG pipeline.

Two signals are combined to decide whether the generated answer is reliable
enough to return to the user:

1. retrieval_confidence — quality of the retrieved + reranked chunks.
2. answer_confidence — grounding of the LLM answer in those chunks.

If either signal falls below its configurable threshold, the pipeline returns
a safe fallback answer instead of a potentially hallucinated response.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from ..models.schemas import RetrievedChunk

logger = logging.getLogger(__name__)

RETRIEVAL_CONFIDENCE_THRESHOLD = float(
    os.getenv("RETRIEVAL_CONFIDENCE_THRESHOLD", "0.25")
)
ANSWER_CONFIDENCE_THRESHOLD = float(
    os.getenv("ANSWER_CONFIDENCE_THRESHOLD", "0.25")
)

FALLBACK_ANSWER = (
    "Based on the available documents, I cannot answer this question with confidence."
)


@dataclass
class ConfidenceScores:
    retrieval_confidence: float
    answer_confidence: float
    retrieval_count: int
    reranked_count: int

    @property
    def passed(self) -> bool:
        return (
            self.retrieval_confidence >= RETRIEVAL_CONFIDENCE_THRESHOLD
            and self.answer_confidence >= ANSWER_CONFIDENCE_THRESHOLD
        )


def compute_retrieval_confidence(ranked: list[RetrievedChunk]) -> float:
    """
    Compute a single retrieval confidence score from the top reranked chunks.

    Uses the average of the top-5 scores, dampened by the number of chunks
    retrieved. If no chunks are retrieved, confidence is 0.
    """
    if not ranked:
        return 0.0

    top = ranked[:5]
    avg_score = sum(c.score for c in top) / len(top)
    # Penalize lightly if we have very few chunks to support the answer.
    coverage_factor = min(len(ranked), 5) / 5.0
    confidence = avg_score * (0.7 + 0.3 * coverage_factor)
    return round(max(0.0, min(1.0, confidence)), 4)


def compute_answer_confidence(
    answer: str,
    context_chunks: list[str],
    grounding_score: float | None = None,
) -> float:
    """
    Compute an answer confidence score.

    If a grounding_score is provided by the output guard, use it as the primary
    signal. Otherwise fall back to a lightweight n-gram overlap heuristic.
    """
    if grounding_score is not None:
        return round(max(0.0, min(1.0, grounding_score)), 4)

    if not context_chunks or not answer:
        return 0.0

    # Lightweight fallback: overlap of significant terms.
    import re

    context_text = " ".join(context_chunks).lower()
    resp_words = set(re.findall(r"\b[a-z]{5,}\b", answer.lower()))
    if not resp_words:
        return 0.5

    matches = sum(1 for w in resp_words if w in context_text)
    return round(matches / len(resp_words), 4)
