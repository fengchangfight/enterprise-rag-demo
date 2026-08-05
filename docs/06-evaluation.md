# 06 — Offline Evaluation System

## 1. Purpose

Measure RAG pipeline quality objectively before deploying changes.
Run evaluations to compare pipelines, models, chunking strategies, and prompts.

## 2. Evaluation Framework: RAGAS

**Library**: [RAGAS](https://docs.ragas.io/) (v0.1+)
**Why**: De facto standard for RAG evaluation. Measures retrieval + generation quality.

### Metrics:

| Metric | Type | Range | What It Measures |
|--------|------|-------|-----------------|
| **Faithfulness** | Generation | 0-1 | Is the answer grounded in retrieved context? No hallucination? |
| **Answer Relevance** | Generation | 0-1 | Does the answer address the question? |
| **Context Precision** | Retrieval | 0-1 | Are relevant chunks ranked high? (signal-to-noise in top-K) |
| **Context Recall** | Retrieval | 0-1 | Are all relevant chunks retrieved? (coverage) |
| **Context Relevancy** | Retrieval | 0-1 | Are retrieved chunks actually relevant to the question? |
| **Answer Correctness** | Generation | 0-1 | Factual accuracy against ground truth (optional, needs reference) |

### POC Target Thresholds:
- Faithfulness > 0.7
- Answer Relevance > 0.6
- Context Precision > 0.5
- Context Recall > 0.6

## 3. Evaluation Dataset Format

### JSONL file (`evaluation/app/datasets/sample-eval-dataset.jsonl`):

```jsonl
{"question": "What is the company's data retention policy?", "ground_truth": "Documents must be retained for 7 years per SEC regulations.", "relevant_doc_ids": ["doc-uuid-1", "doc-uuid-2"], "classification": "policy"}
{"question": "Who is responsible for GDPR compliance?", "ground_truth": "The Data Protection Officer (DPO), currently Jane Smith.", "relevant_doc_ids": ["doc-uuid-3"], "classification": "compliance"}
{"question": "What is the PTO accrual rate?", "ground_truth": "Employees accrue 4.62 hours of PTO per pay period.", "relevant_doc_ids": ["doc-uuid-4"], "classification": "hr"}
```

### Dataset Curation:
- 50 Q&A pairs for POC
- Mix of: policy questions (40%), factual lookup (30%), multi-hop (20%), edge cases (10%)
- Derived from ingested SEC filings + support ticket data
- `classification` field enables per-category metric breakdown

## 4. Eval Runner Architecture

```python
# evaluation/app/eval_runner.py

import asyncio
from dataclasses import dataclass
from ragas import evaluate
from ragas.metrics import (
    faithfulness,
    answer_relevancy,
    context_precision,
    context_recall,
    context_relevancy,
)
from datasets import Dataset

@dataclass
class EvalResult:
    run_id: str
    pipeline_id: str
    dataset_id: str
    metrics: dict[str, float]  # {metric_name: score}
    per_question: list[dict]   # individual scores
    latency_stats: dict        # p50, p95, p99
    created_at: str

class EvalRunner:
    def __init__(self, query_api_url: str):
        self.query_api = query_api_url

    async def run(
        self,
        dataset: list[dict],
        pipeline_id: str,
        tenant_id: str
    ) -> EvalResult:
        results = []

        for item in dataset:
            # 1. Execute query
            response = await self.query(item["question"], pipeline_id, tenant_id)

            # 2. Collect RAGAS inputs
            results.append({
                "question": item["question"],
                "answer": response["answer"],
                "contexts": [s["content_snippet"] for s in response["sources"]],
                "ground_truth": item.get("ground_truth", ""),
            })

        # 3. Build RAGAS Dataset
        ragas_dataset = Dataset.from_dict({
            "question": [r["question"] for r in results],
            "answer": [r["answer"] for r in results],
            "contexts": [r["contexts"] for r in results],
            "ground_truth": [r["ground_truth"] for r in results],
        })

        # 4. Evaluate
        scores = evaluate(
            ragas_dataset,
            metrics=[
                faithfulness,
                answer_relevancy,
                context_precision,
                context_recall,
                context_relevancy,
            ],
        )

        return EvalResult(
            run_id=str(uuid.uuid4()),
            pipeline_id=pipeline_id,
            dataset_id=dataset[0].get("dataset_id", "unknown"),
            metrics=scores,
            per_question=scores.to_pandas().to_dict("records"),
            latency_stats=self._compute_latency(results),
            created_at=datetime.now().isoformat(),
        )

    def _compute_latency(self, results: list) -> dict:
        latencies = [r.get("latency_ms", 0) for r in results]
        latencies.sort()
        n = len(latencies)
        return {
            "p50": latencies[n // 2] if n > 0 else 0,
            "p95": latencies[int(n * 0.95)] if n > 1 else latencies[-1] if n > 0 else 0,
            "p99": latencies[int(n * 0.99)] if n > 1 else latencies[-1] if n > 0 else 0,
            "mean": sum(latencies) / n if n > 0 else 0,
            "min": latencies[0] if n > 0 else 0,
            "max": latencies[-1] if n > 0 else 0,
        }
```

## 5. Evaluation Scenarios

### Scenario A: Compare Chunking Strategies
```bash
# Pipeline 1: sliding window 512/128
# Pipeline 2: semantic chunking (by section)
# Pipeline 3: sliding window 256/64

# Run eval against all three, compare context recall + precision
```

### Scenario B: Compare Embedding Models
```bash
# Model A: all-MiniLM-L6-v2 (384d)
# Model B: nomic-embed-text (768d, via Ollama)
# Model C: text-embedding-3-small (OpenAI, external)

# Run eval, compare retrieval metrics + cost
```

### Scenario C: Compare LLMs
```bash
# LLM A: deepseek-r1:8b (local)
# LLM B: llama3:8b (local)
# LLM C: deepseek-v4-pro (cloud, via LiteLLM)

# Run eval, compare faithfulness + answer correctness + latency
```

### Scenario D: A/B Test Prompt Templates
```bash
# Prompt 1: standard RAG (context → instruction → query)
# Prompt 2: chain-of-thought RAG (context → step-by-step reasoning → query)
# Prompt 3: strict RAG (answer ONLY from context, refuse otherwise)

# Run eval, compare faithfulness + answer relevance
```

## 6. Evaluation Dashboard (Grafana)

### Panel: "Eval Run Comparison"
- Bar chart: metrics by pipeline version
- Dropdown selector: choose eval runs to compare

### Panel: "Per-Question Analysis"
- Table: question | faithfulness | answer relevance | context recall
- Sortable, filterable by classification

### Panel: "Metric Over Time"
- Line chart: faithfulness over pipeline versions
- Trend line to detect regressions

## 7. Integration with CI/CD (Future)

```yaml
# .github/workflows/eval.yaml (future)
name: RAG Evaluation
on:
  pull_request:
    paths:
      - 'services/query-api/**'
      - 'services/ingestion-workers/**'
      - 'evaluation/**'

jobs:
  eval:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Start services
        run: docker compose -f infrastructure/docker-compose.yml up -d
      - name: Run evaluation
        run: docker compose run eval-runner
      - name: Check thresholds
        run: |
          faithfulness=$(jq '.metrics.faithfulness' results.json)
          if (( $(echo "$faithfulness < 0.65" | bc -l) )); then
            echo "Faithfulness dropped below threshold!"
            exit 1
          fi
```

## 8. Human Evaluation (Optional)

For critical domains, complement RAGAS with human review:

### Sample Rating Form:
| Dimension | 1 (Poor) | 2 | 3 (OK) | 4 | 5 (Excellent) |
|-----------|----------|---|--------|---|----------------|
| Accuracy | Contains major factual errors | | Minor inaccuracies | | Fully accurate |
| Completeness | Misses key information | | Covers main points | | Exhaustive |
| Conciseness | Verbose, off-topic | | Some fluff | | Precise and dense |
| Sourcing | No citations | | Some sources | | Every claim sourced |

### Inter-Annotator Agreement:
- 3 reviewers per response
- Fleiss' Kappa > 0.6 = acceptable agreement

## 9. Continuous Improvement Loop

```
┌──────────────────────────────────────────────────────────────┐
│                    EVAL-DRIVEN DEVELOPMENT                    │
│                                                               │
│  1. Establish baseline metrics (run eval on current pipeline) │
│                          │                                    │
│                          ▼                                    │
│  2. Hypothesize improvement (change chunk, prompt, model)     │
│                          │                                    │
│                          ▼                                    │
│  3. Run A/B eval (baseline vs candidate pipeline)             │
│                          │                                    │
│                    ┌─────┴─────┐                              │
│                    │ Better?   │                              │
│                    └─────┬─────┘                              │
│                   No     │    Yes                             │
│                    │     │     │                               │
│                    ▼     │     ▼                               │
│  4a. Discard      │     │  4b. Deploy to staging              │
│  Re-hypothesize   │     │  Monitor online metrics             │
│                    │     │  If stable → deploy to prod         │
│                    │     │     │                               │
│                    └─────┴─────┘                               │
│                          │                                    │
│                          ▼                                    │
│  5. Add hard cases to eval dataset (regression prevention)    │
└──────────────────────────────────────────────────────────────┘
```

## 10. POC Evaluation Checklist

- [ ] 50 Q&A pairs curated and stored in `evaluation/app/datasets/`
- [ ] RAGAS eval runner containerized
- [ ] Baseline metrics recorded for default pipeline
- [ ] At least 2 pipeline variants compared
- [ ] Results logged to `eval_runs` PostgreSQL table
- [ ] Grafana dashboard shows eval comparison charts
- [ ] Faithfulness > 0.7 on sample dataset
- [ ] All metrics above defined thresholds
