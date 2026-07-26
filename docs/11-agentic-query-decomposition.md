# 11 — Agentic Query Decomposition Design

## Problem

Current pipeline: single query → single retrieval → single LLM generation.

This breaks on:

| Query type | Example | Failure mode |
|-----------|---------|--------------|
| Multi-hop | "What caused the March outage and has it happened since?" | Single retrieval can't join two facts |
| Comparative | "Compare GDPR vs CCPA breach notification" | Both sides need separate retrieval |
| Multi-entity | "PTO policy for full-time, part-time, and contractors" | Three distinct lookups, one query misses nuances |
| Aggregate | "What were the top 3 revenue drivers in Q4?" | Needs multiple retrievals + numerical reasoning |
| Contradictory | "The runbook says restart Redis. The postmortem says don't. Which is correct?" | Need to retrieve both, detect conflict, resolve |

Simple factual lookups ("What is the PTO policy?") should NOT pay the agent overhead.

## Architecture: Plan-then-Execute with Refinement

```
                    ┌─────────────┐
                    │  User Query  │
                    └──────┬──────┘
                           │
                    ┌──────▼──────┐
                    │  Classifier  │  ← Lightweight: route SIMPLE vs AGENTIC
                    │  (complexity │
                    │   router)    │
                    └──┬────────┬──┘
                       │        │
              SIMPLE   │        │  COMPLEX / MULTI-HOP
                       │        │
              ┌────────▼──┐  ┌──▼───────────┐
              │  Standard │  │  Agent Loop   │
              │  Pipeline │  │  (below)      │
              │  (current)│  └──────────────┘
              └───────────┘
```

### Agent Loop (Plan-then-Execute with 1 Refinement)

```
User Query (complex)
       │
       ▼
┌──────────────────────────────────────────────────────────────┐
│  PHASE 1: PLAN                                               │
│                                                              │
│  Planner LLM (cheap model, e.g. ollama-chat / 1.5B)          │
│                                                              │
│  Input:  user query + available tool descriptions            │
│  Output: execution plan (list of sub-queries)                │
│                                                              │
│  Tools available:                                            │
│    search(query: str, top_k: int) → list[Chunk]             │
│    generate(query: str, context: list[str]) → str            │
│    (future) calculate(expr: str) → float                     │
│    (future) query_db(sql: str) → table                       │
│                                                              │
│  Plan schema:                                                │
│  {                                                           │
│    "decomposed": true,                                       │
│    "reasoning": "This is a comparative query...",            │
│    "sub_queries": [                                          │
│      {"id": 1, "query": "...", "depends_on": [],             │
│       "tool": "search", "purpose": "GDPR requirements"},     │
│      {"id": 2, "query": "...", "depends_on": [],             │
│       "tool": "search", "purpose": "CCPA requirements"},     │
│      {"id": 3, "query": "...", "depends_on": [1, 2],        │
│       "tool": "generate", "purpose": "Synthesize comparison"}│
│    ]                                                         │
│  }                                                           │
└──────────────────────┬───────────────────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────────────────┐
│  PHASE 2: EXECUTE (fan-out independent, chain dependent)     │
│                                                              │
│  For each sub-query (topological order by depends_on):       │
│                                                              │
│  INDEPENDENT sub-queries → run in PARALLEL                   │
│  DEPENDENT sub-queries   → run SEQUENTIALLY (uses prior     │
│                             results in context)              │
│                                                              │
│  Each search() call:                                         │
│    → Hybrid retriever (BM25 + dense, auto-weight fusion)     │
│    → ACL filter (per chunk)                                  │
│    → Cache lookup first (sub-queries are cacheable!)         │
│                                                              │
│  Each generate() call:                                       │
│    → Smart route to appropriate model                        │
│    → LiteLLM with circuit breaker                            │
│                                                              │
│  Results collected in execution context:                     │
│  {                                                           │
│    "sub_query_1": {"chunks": [...], "answer": null},         │
│    "sub_query_2": {"chunks": [...], "answer": null},         │
│    "sub_query_3": {"answer": "comparison text..."}           │
│  }                                                           │
└──────────────────────┬───────────────────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────────────────┐
│  PHASE 3: EVALUATE COMPLETENESS                              │
│                                                              │
│  Evaluator LLM (cheap model)                                 │
│                                                              │
│  Input:  original query + all sub-results                    │
│  Output: {complete: bool, gaps: [str], suggestions: [str]}  │
│                                                              │
│  Decision points:                                            │
│    - Are retrieved chunks sufficient?                        │
│    - Are there contradictions that need resolution?          │
│    - Did we miss a key aspect of the question?               │
│    - Should we refine any search terms?                      │
│                                                              │
│  If complete → PHASE 4                                       │
│  If NOT complete → back to PHASE 1 (refinement, max 1 loop) │
└──────────────────────┬───────────────────────────────────────┘
                       │ (complete)
                       ▼
┌──────────────────────────────────────────────────────────────┐
│  PHASE 4: SYNTHESIZE                                        │
│                                                              │
│  Synthesizer LLM (standard model, e.g. deepseek-r1:8b)      │
│                                                              │
│  Input:  original query + all sub-results + plan             │
│  Output: final answer with source citations                  │
│                                                              │
│  Prompt includes:                                            │
│    - Original user question                                  │
│    - Sub-query results (chunks + intermediate answers)      │
│    - Instruction: "Synthesize a comprehensive answer.       │
│      Cite sources per sub-query. Note any contradictions.    │
│      If information is missing, state what's missing."      │
└──────────────────────┬───────────────────────────────────────┘
                       │
                       ▼
                 Final Response
```

## Routing: When to Decompose

The existing `QueryRouter` gets a new mode: `AGENTIC` (currently has SIMPLE/STANDARD/COMPLEX).

```
SIMPLE     → current linear pipeline (no agent overhead)
              "What is the PTO policy?"
              "Who is the data protection officer?"

STANDARD   → current linear pipeline (agent overkill)
              "Explain our revenue recognition process"

AGENTIC    → agent loop
              Multi-hop:    "What caused the March outage and has it happened since?"
              Comparative:  "Compare GDPR vs CCPA requirements"
              Multi-entity: "PTO for full-time, part-time, and contractors"
              Aggregate:    "What were the revenue drivers in Q4?"
              Contradictory:"Runbook says X, postmortem says Y. Which is right?"
```

**Classification heuristics for AGENTIC:**

| Signal | Weight | Direction |
|--------|--------|-----------|
| "and" / "also" linking two distinct questions | +0.6 | → AGENTIC |
| "compare" / "versus" / "difference between" | +0.5 | → AGENTIC |
| Multiple question marks | +0.4 | → AGENTIC |
| Enumeration (first, second, also, additionally) | +0.3 | → AGENTIC |
| "both" / "each" / "respectively" | +0.3 | → AGENTIC |
| Word count > 25 | +0.2 | → AGENTIC |
| "and has it" / "did it also" / "what about" | +0.5 | → AGENTIC (follow-up signal) |

Threshold: score > 0.5 → route to AGENTIC pipeline.

## Cost Model: LLM Calls Per Agentic Query

| Phase | Model | Tokens (est.) | Cost note |
|-------|-------|---------------|-----------|
| Classifier | None (heuristic) | 0 | Free |
| Planner | ollama-chat (1.5B) | ~500 in, ~200 out | ~700 tokens |
| Execute (search) | None (retrieval only) | 0 | Just Qdrant + PG |
| Execute (generate) | Per sub-query, if needed | Variable | Only if sub-query needs intermediate answer |
| Evaluator | ollama-chat (1.5B) | ~800 in, ~100 out | ~900 tokens |
| Synthesizer | deepseek-r1:8b | ~3000 in, ~500 out | ~3500 tokens |
| **Total** | | **~5100 tokens** | vs ~3500 for standard pipeline |

Delta: ~1,600 extra tokens (46% more). But if 60% of queries are SIMPLE → standard pipeline, and 20% are AGENTIC → agentic pipeline, weighted average extra cost is ~9%.

On an 8GB local machine with Ollama CPU, the planner + evaluator using 1.5B model adds ~3-4s total. Acceptable for the queries that actually need decomposition. (Agentic decomposition disabled by default in 8GB profile — enable only if 1.5B quality is sufficient.)

## Sub-Query Caching

Sub-queries are EXCELLENT cache candidates. "GDPR breach notification requirements" may have been asked before as a standalone query. Each `search()` call checks the semantic cache first. An agentic query that decomposes into 3 sub-queries could have 3 cache hits → 0 LLM calls beyond planner+synthesizer.

Cache key: `sub_query_text + tenant_id` (same as current semantic cache). The sub-query cache can share the same Qdrant collection as the main semantic cache.

## Agent Tool Definitions

```json
{
  "tools": [
    {
      "name": "search",
      "description": "Search the enterprise document corpus using hybrid BM25+vector retrieval. Returns relevant text chunks with metadata (title, page, classification, score).",
      "parameters": {
        "query": {"type": "string", "description": "Search query string"},
        "top_k": {"type": "integer", "default": 10, "description": "Number of results to return"}
      },
      "returns": "list[Chunk]"
    },
    {
      "name": "generate",
      "description": "Generate a focused answer from provided context chunks. Use this to answer a specific sub-question before synthesizing the full answer.",
      "parameters": {
        "query": {"type": "string", "description": "The sub-question to answer"},
        "context_chunks": {"type": "array", "description": "Relevant text chunks from search() results"}
      },
      "returns": "string"
    }
  ]
}
```

## Failure Modes & Safeguards

| Failure | How agent handles it |
|---------|---------------------|
| Planner produces bad sub-queries | Evaluator catches gaps, triggers 1 refinement loop |
| Sub-query returns 0 results | Evaluator sees empty result, suggests alternative search terms |
| Planner hallucinates a non-existent document | search() returns empty → Evaluator flags missing info |
| Agent loops forever | Hard cap: max 1 refinement loop (plan→execute→evaluate→plan→execute→synthesize) |
| Sub-query is actually a prompt injection | Each sub-query runs through InputGuard before execution |
| Sub-query retrieves restricted docs | ACL filter applied per sub-query, same as main pipeline |
| Planner uses too many tokens | Max 5 sub-queries. Max 500 output tokens for plan. |
| Synthesizer fabricates sources | OutputGuard grounding check on final answer |

## Integration with Existing Pipeline

The agent REPLACES only the middle of the pipeline. The outer layers remain:

```
rate_limit → input_guard → hybrid_retrieve → ACL_filter →
degradation_check → rerank → cache_lookup → smart_route →
generate → output_guard → redact → cache_store → structured_log
                         ↑
                    THIS BLOCK becomes:
                         │
              ┌──────────▼──────────┐
              │  SIMPLE?             │
              │  → standard pipeline │
              │  AGENTIC?           │
              │  → agent loop       │
              └──────────────────────┘
                         │
                    ↓ continues to:
              output_guard → redact → cache_store → structured_log
```

The agent loop reuses existing components:
- `search()` tool → calls HybridRetriever (BM25 + dense, auto-weight fusion)
- ACL filter → applied per sub-query chunk result
- Input guard → applied to each sub-query string
- Semantic cache → checked per sub-query
- Circuit breakers → protect Qdrant and LiteLLM calls within the loop

## Streaming Consideration

Agentic queries are inherently NOT streaming-friendly. The user sees nothing until the full plan executes. Two options:

1. **Buffer-then-stream**: Execute all sub-queries, synthesize, then stream the final answer. User sees spinner for 3-8s, then streaming starts.

2. **Progressive reveal**: Stream plan as it's made, stream sub-query progress, stream synthesis. More engaging but complex.
   ```
   event: plan
   data: {"sub_queries": 3, "reasoning": "Comparative query..."}
   
   event: progress
   data: {"sub_query": 1, "status": "completed", "chunks": 8}
   
   event: progress
   data: {"sub_query": 2, "status": "completed", "chunks": 12}
   
   event: synthesizing
   data: {}
   
   event: token
   data: {"token": "Comparing", "index": 0}
   ```

**Recommendation**: Option 2 (Progressive reveal). Users hate staring at spinners. Showing progress builds trust. SSE events are already in our streaming route.

## Configuration in Pipeline Registry

```json
{
  "pipeline_config": {
    "agent": {
      "enabled": true,
      "max_sub_queries": 5,
      "max_refinement_loops": 1,
      "parallel_execution": true,
      "planner_model": "ollama-chat",
      "evaluator_model": "ollama-chat",
      "synthesizer_model": "deepseek-small",
      "complexity_threshold": 0.5,
      "sub_query_cache": true,
      "stream_progress": true
    }
  }
}
```

## Open Questions for Discussion

1. **CoT inside agent?** Should the planner output chain-of-thought reasoning before the plan? Helps debugging, increases token count.

2. **Sub-query fusion weight?** When the planner generates "search('PTO policy')", should we use the same auto-weight fusion? Or should sub-queries default to specific alpha values? The planner could specify: `search("PTO policy", alpha=0.4)` for exact-match-heavy sub-queries.

3. **Cross-sub-query dedup?** If sub-query 1 and sub-query 2 both retrieve the same chunk, should we dedup before sending to synthesizer? Avoids "the same paragraph twice" problem.

4. **Agent-only mode?** Should we offer an endpoint that ALWAYS uses the agent (for debugging), bypassing the classifier? `POST /api/v1/query?agent_mode=force`

5. **Planner model selection?** Should the planner model be chosen based on query complexity? Simple decomposition (2 sub-queries, independent) → 1.5B model. Complex decomposition (5 sub-queries with dependencies) → 8B model.

6. **Memory across agent steps?** If the evaluator says "needs more info" and we re-plan, does the planner see the previous plan + results? Or start fresh? Seeing previous results enables smarter refinement. But adds context window pressure.
