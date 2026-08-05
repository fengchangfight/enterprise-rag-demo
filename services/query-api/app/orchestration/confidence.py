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
import math
import os
import re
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


def _extract_terms(text: str) -> tuple[set[str], set[tuple[str, str]], set[str]]:
    """Extract unigrams, bigrams, and numeric tokens from lowercase text."""
    words = re.findall(r"\b[a-z0-9][a-z0-9_\-\.]{1,}\b", text.lower())
    unigrams = set(words)
    bigrams = set()
    for i in range(len(words) - 1):
        bigrams.add((words[i], words[i + 1]))
    numbers = set(re.findall(r"\b\d+(?:\.\d+)?(?:[mkbt])?\b", text.lower()))
    return unigrams, bigrams, numbers


def _term_weight(term: str | tuple[str, ...]) -> float:
    """Heuristic term importance: longer/more-specific terms count more."""
    if isinstance(term, tuple):
        # Bigram weight = sum of word weights with a phrase bonus.
        return sum(_term_weight(t) for t in term) * 1.3
    # Base weight 1.0, bonus for length and digits.
    weight = 1.0 + min(len(term) / 10.0, 1.0)
    if any(c.isdigit() for c in term):
        weight += 0.5
    return weight


def compute_answer_confidence(
    answer: str,
    context_chunks: list[str],
    grounding_score: float | None = None,
) -> float:
    """
    Compute an answer confidence score.

    If a grounding_score is provided by the output guard, use it as the primary
    signal. Otherwise fall back to a lexical+entity overlap heuristic that is
    more robust than simple unigram matching:
      - unigram + bigram overlap, weighted by term specificity
      - numeric/entity exact matching (important for table/FAQ answers)
      - coverage of non-trivial answer terms in the retrieved context
    """
    if grounding_score is not None:
        return round(max(0.0, min(1.0, grounding_score)), 4)

    if not context_chunks or not answer:
        return 0.0

    context_text = " ".join(context_chunks).lower()
    context_unigrams, context_bigrams, context_numbers = _extract_terms(context_text)
    answer_unigrams, answer_bigrams, answer_numbers = _extract_terms(answer)

    if not answer_unigrams and not answer_numbers:
        # Very short/non-informative answer: neutral score so the gate can decide.
        return 0.5

    total_weight = 0.0
    matched_weight = 0.0

    # Unigrams and bigrams
    for terms, is_bigram in (
        (answer_unigrams, False),
        (answer_bigrams, True),
    ):
        for term in terms:
            weight = _term_weight(term)
            total_weight += weight
            if is_bigram:
                if term in context_bigrams:
                    matched_weight += weight
            else:
                if term in context_unigrams:
                    matched_weight += weight

    # Numeric tokens: exact matches are strong grounding signals for tables/FAQs.
    for num in answer_numbers:
        weight = 1.5
        total_weight += weight
        if num in context_numbers:
            matched_weight += weight

    # Coverage factor: what fraction of the context chunks contributed terms
    # that also appear in the answer. Prevents a single matching chunk from
    # inflating the score when the answer synthesizes many facts.
    coverage = 0.0
    if answer_unigrams:
        chunk_hits = 0
        for chunk in context_chunks:
            chunk_unigrams, _, chunk_numbers = _extract_terms(chunk)
            if answer_unigrams & chunk_unigrams or answer_numbers & chunk_numbers:
                chunk_hits += 1
        coverage = chunk_hits / len(context_chunks) if context_chunks else 0.0

    if total_weight == 0.0:
        return 0.5

    overlap_score = matched_weight / total_weight
    # Blend overlap with coverage; coverage only helps when overlap is already good.
    confidence = 0.8 * overlap_score + 0.2 * min(coverage, overlap_score)

    # Penalize extremely short answers that lack grounding terms.
    if len(answer.strip()) < 20 and confidence < 0.6:
        confidence *= 0.9

    return round(max(0.0, min(1.0, confidence)), 4)
