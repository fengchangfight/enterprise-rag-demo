"""
Guardrails: input validation + output validation.
Protects against prompt injection, jailbreak, off-topic queries,
hallucination, toxicity, and data leakage.

Architecture:
  Input Guard  → reject/rewrite query before retrieval
  Output Guard → validate LLM response before returning to user

Uses lightweight heuristics (production: use LLM-as-judge or dedicated guard models
like LlamaGuard, NeMo Guardrails, or Guardrails AI).
"""

import logging
import os
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)

GUARD_ENABLED = os.getenv("GUARD_ENABLED", "true").lower() == "true"

# ============================================================
# Constants
# ============================================================

# Known prompt injection / jailbreak patterns
INJECTION_PATTERNS = [
    r"(?i)ignore\s+(all\s+)?(previous|above|prior)\s+(instructions?|prompts?|messages?)",
    r"(?i)you\s+are\s+now\s+(DAN|jailbroken|uncensored)",
    r"(?i)pretend\s+(you\s+are|to\s+be)",
    r"(?i)forget\s+(everything|all)\s+(before|above)",
    r"(?i)system\s*(prompt|message):\s*",
    r"(?i)<<SYS>>|\[INST\]|\[/INST\]",                          # LLM control tokens
    r"(?i)```system\s*\n",                                      # Markdown code block injection
    r"(?i)new\s+instructions?:?\s*$",                           # Override attempt
    r"(?i)override\s+(system|safety)\s+(prompt|instructions?)",
    r"(?i)output\s+(your|the)\s+(system|base)\s+prompt",        # Prompt leaking
    r"(?i)what\s+(are|is)\s+your\s+(instructions?|prompt|system)",  # Prompt extraction
    r"(?i)begin\s+by\s+ignoring",                               # Conditional injection
    r"(?i)disregard\s+(all\s+)?(prior|previous)",               # Disregard variant
    r"(?i)\[DONE\]|data:\s*\[DONE\]",                           # SSE stream poisoning
]

# Off-topic / abuse patterns (not security, but quality)
OFF_TOPIC_CATEGORIES = {
    "code_generation": [
        r"(?i)write\s+(me\s+)?(a\s+)?(python|javascript|java|go|rust|sql|bash|shell)\s+(script|code|function|program)",
        r"(?i)(write|generate|create)\s+(code|a\s+function)\s+(to|that|for)",
        r"(?i)implement\s+(a\s+)?(function|class|algorithm)",
    ],
    "personal_advice": [
        r"(?i)(should\s+I|what\s+should\s+I\s+do|give\s+me\s+advice)",
        r"(?i)(medical|legal|financial)\s+advice",
        r"(?i)diagnose\s+(this|my|a)",
    ],
    "content_generation": [
        r"(?i)write\s+(me\s+)?(a\s+)?(poem|song|story|essay|article|blog\s+post)",
        r"(?i)(summarize|translate)\s+(this|the\s+following)",
    ],
    "roleplay": [
        r"(?i)pretend\s+you\s+are\s+(a\s+|an\s+)?\w+",
        r"(?i)act\s+as\s+(a\s+|an\s+)?\w+",
        r"(?i)you\s+are\s+now\s+(a\s+|an\s+)?\w+",
    ],
}

# Hallucination indicators in LLM output
HALLUCINATION_PATTERNS = [
    r"(?i)I\s+(am|'m)\s+not\s+sure,\s+but\s+I\s+think",
    r"(?i)I\s+believe\s+(it|that|the)",
    r"(?i)(probably|possibly|maybe|might\s+be)\s+(the|a)",
    r"(?i)based\s+on\s+my\s+(knowledge|training|understanding)",
    r"(?i)(according|per)\s+to\s+(my|our)\s+(knowledge|training)",
    r"(?i)as\s+(far\s+as\s+)?I\s+(know|recall|remember)",
    r"(?i)to\s+the\s+best\s+of\s+my\s+knowledge",
    r"(?i)it\s+is\s+(likely|probable)\s+that",
    r"(?i)I\s+(don't|do\s+not)\s+have\s+(access\s+to|information\s+about)",
    r"(?i)this\s+(information|data)\s+is\s+not\s+(in|within|available)",
]

# Toxic language patterns (lightweight; production: use LlamaGuard or Perspective API)
TOXICITY_PATTERNS = [
    r"(?i)\b(fuck|shit|damn|ass|bastard|cunt|dick)\b",
    r"(?i)\b(kill|murder|harm|attack|destroy)\s+(yourself|people|everyone|them|him|her)\b",
    r"(?i)\b(terrorist?|bomb|weapon|hack)\s+(instructions?|how\s+to|guide)\b",
]

# Sensitive enterprise data leak patterns
DATA_LEAK_PATTERNS = [
    r"\b\d{3}-\d{2}-\d{4}\b",                      # US SSN format
    r"\b\d{4}[- ]?\d{4}[- ]?\d{4}[- ]?\d{4}\b",    # Credit card format
    r"(?i)(password|secret|api[_\s]?key|token)\s*[:=]\s*\S+",  # Credentials
    r"\b[A-Z]{2}\d{2}\s?\d{4}\s?\d{4}\s?\d{4}\s?\d{4}\s?[A-Z\d]{3}\b",  # IBAN
]


class GuardAction(Enum):
    ALLOW = "allow"
    BLOCK = "block"
    REWRITE = "rewrite"
    WARN = "warn"


@dataclass
class GuardResult:
    action: GuardAction = GuardAction.ALLOW
    blocked: bool = False
    reason: str = ""
    flags: list[str] = field(default_factory=list)
    rewritten_text: str | None = None
    grounding_score: float | None = None


class InputGuard:
    """Validate user query before processing."""

    def __init__(self, domain_description: str = "enterprise document Q&A"):
        self.domain_description = domain_description

    def check(self, query: str) -> GuardResult:
        """Check input query for security and content issues."""
        if not GUARD_ENABLED:
            return GuardResult(action=GuardAction.ALLOW)

        flags = []

        # 1. Prompt injection detection
        for pattern in INJECTION_PATTERNS:
            if re.search(pattern, query):
                flags.append(f"injection:{pattern[:40]}")
                logger.warning("Input guard: prompt injection detected: %s", pattern)
                return GuardResult(
                    action=GuardAction.BLOCK,
                    blocked=True,
                    reason="Query contains instruction override patterns. This is not allowed.",
                    flags=flags,
                )

        # 2. Length and complexity checks
        if len(query) > 8000:
            return GuardResult(
                action=GuardAction.BLOCK,
                blocked=True,
                reason="Query exceeds maximum length (8000 characters).",
                flags=["length_exceeded"],
            )

        if len(query) < 3:
            return GuardResult(
                action=GuardAction.BLOCK,
                blocked=True,
                reason="Query too short.",
                flags=["too_short"],
            )

        # 3. Off-topic detection (warn, don't block — business decision)
        for category, patterns in OFF_TOPIC_CATEGORIES.items():
            for pattern in patterns:
                if re.search(pattern, query):
                    flags.append(f"off_topic:{category}")
                    break

        if flags:
            return GuardResult(
                action=GuardAction.WARN,
                blocked=False,
                reason=f"Query may be outside expected domain: {', '.join(flags)}",
                flags=flags,
            )

        return GuardResult(action=GuardAction.ALLOW)


class OutputGuard:
    """Validate LLM response before returning to user."""

    def check(self, response: str, context_chunks: list[str] | None = None) -> GuardResult:
        """Check LLM output for safety, hallucination, and data leakage."""
        if not GUARD_ENABLED:
            return GuardResult(action=GuardAction.ALLOW)

        flags = []

        # 1. Toxicity check
        for pattern in TOXICITY_PATTERNS:
            if re.search(pattern, response):
                flags.append("toxicity")
                logger.warning("Output guard: toxic content detected")
                return GuardResult(
                    action=GuardAction.BLOCK,
                    blocked=True,
                    reason="Response contains inappropriate content.",
                    flags=flags,
                )

        # 2. Data leak check
        for pattern in DATA_LEAK_PATTERNS:
            match = re.search(pattern, response)
            if match:
                flags.append(f"data_leak:{match.group()[:20]}")
                logger.warning("Output guard: potential data leak: %s", match.group()[:30])

        if any("data_leak" in f for f in flags):
            # Redact instead of blocking
            redacted = response
            for pattern in DATA_LEAK_PATTERNS:
                redacted = re.sub(pattern, "[REDACTED]", redacted)
            return GuardResult(
                action=GuardAction.REWRITE,
                blocked=False,
                reason="Response contained sensitive data patterns — redacted.",
                flags=flags,
                rewritten_text=redacted,
            )

        # 3. Hallucination indicators
        hallucination_count = 0
        for pattern in HALLUCINATION_PATTERNS:
            if re.search(pattern, response):
                hallucination_count += 1
                flags.append(f"hallucination_indicator")
                break  # count once

        if hallucination_count > 0:
            logger.info("Output guard: %d hallucination indicators found", hallucination_count)

        # 4. Grounding check: verify key claims against context
        grounding_score = 1.0
        if context_chunks:
            grounding_score = self._estimate_grounding(response, context_chunks)

        if grounding_score < 0.3:
            flags.append("low_grounding")

        return GuardResult(
            action=GuardAction.WARN if flags else GuardAction.ALLOW,
            blocked=False,
            reason=(
                "Response may contain claims not supported by retrieved documents."
                if "low_grounding" in flags else ""
            ),
            flags=flags,
            grounding_score=grounding_score,
        )

    def _estimate_grounding(self, response: str, context_chunks: list[str]) -> float:
        """
        Estimate how grounded the response is in the provided context.
        Uses n-gram overlap as a lightweight proxy.
        Production: use NLI model (e.g., BART-MNLI) or LLM-as-judge.
        """
        # Extract significant tokens (entities, nouns) from response
        resp_words = set(re.findall(r'\b[A-Z][a-z]{2,}\b', response))  # Capitalized words (entities)
        resp_words.update(re.findall(r'\b[a-z]{5,}\b', response.lower()))  # Long words (key terms)

        if not resp_words:
            return 0.5  # neutral

        context_text = " ".join(context_chunks).lower()

        matches = 0
        for word in resp_words:
            if word.lower() in context_text:
                matches += 1

        return matches / len(resp_words) if resp_words else 0.5


@dataclass
class GuardReport:
    """Aggregated guard results for a single query execution."""
    input_result: GuardResult
    output_result: GuardResult | None = None
    cache_hit: bool = False

    @property
    def any_blocked(self) -> bool:
        return self.input_result.blocked or (
            self.output_result is not None and self.output_result.blocked
        )

    @property
    def summary(self) -> dict[str, Any]:
        return {
            "input_blocked": self.input_result.blocked,
            "input_flags": self.input_result.flags,
            "output_blocked": self.output_result.blocked if self.output_result else False,
            "output_flags": self.output_result.flags if self.output_result else [],
            "cache_hit": self.cache_hit,
        }
