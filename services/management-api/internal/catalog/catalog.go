// Package catalog defines the static capability catalog of the RAG pipeline:
// which nodes each chain has, which strategies/models each node accepts, and
// the parameter schema of every strategy. It is a mirror of what the workers
// actually implement — a new strategy means worker code first, then an entry
// here. Get() merges the static catalog with the tenant's dynamic model and
// prompt registries.
package catalog

// ModelRow is an active entry of model_registry, exposed so the frontend can
// populate the model dropdowns of kind=model nodes.
type ModelRow struct {
	ModelName string `json:"model_name"`
	ModelType string `json:"model_type"`
	Provider  string `json:"provider"`
	ModelID   string `json:"model_id"`
}

// PromptRow is the latest active version of a prompt_registry entry.
type PromptRow struct {
	PromptName string `json:"prompt_name"`
	Version    int    `json:"version"`
}

var chains = map[string]any{
	"ingestion": []string{"parse", "redact", "chunk", "embed", "index"},
	"query":     []string{"rewrite", "retrieve", "rerank", "generate", "output_redact"},
}

var presidioEntities = []string{
	"PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD", "US_SSN",
	"US_PASSPORT", "IBAN_CODE", "IP_ADDRESS", "DATE_OF_BIRTH",
}

// --- simplified JSON Schema helpers ---
// Every parameter is {type: int|float|bool|string|multi|object, min?, max?,
// default, options?}. "multi" renders as a multi-select over options.

func intParam(min, max, def float64) map[string]any {
	return map[string]any{"type": "int", "min": min, "max": max, "default": def}
}

func floatParam(min, max, def float64) map[string]any {
	return map[string]any{"type": "float", "min": min, "max": max, "default": def}
}

func boolParam(def bool) map[string]any {
	return map[string]any{"type": "bool", "default": def}
}

func multiParam(options, def []string) map[string]any {
	return map[string]any{"type": "multi", "options": options, "default": def}
}

func presidioStrategy() map[string]any {
	return map[string]any{
		"id":    "presidio",
		"label": "Presidio",
		"params_schema": map[string]any{
			"enabled": boolParam(true),
			"classifications": multiParam(
				[]string{"public", "internal", "confidential", "restricted"},
				[]string{"public", "internal"}),
			"entities": multiParam(presidioEntities, presidioEntities),
		},
	}
}

func nodes() map[string]any {
	return map[string]any{
		// --- ingestion chain ---
		"parse": map[string]any{
			"kind":        "fixed",
			"label":       "Doc Parsing",
			"description": "Unstructured.io / text decode",
		},
		"redact": map[string]any{
			"kind":       "strategy",
			"label":      "PII Redaction",
			"strategies": []any{presidioStrategy()},
		},
		"chunk": map[string]any{
			"kind":  "strategy",
			"label": "Chunking",
			"strategies": []any{
				map[string]any{
					"id":    "sliding_window",
					"label": "Sliding window (paragraph-aware)",
					"params_schema": map[string]any{
						"chunk_size_chars":    intParam(256, 8192, 2048),
						"chunk_overlap_chars": intParam(0, 2048, 512),
					},
				},
			},
		},
		"embed": map[string]any{
			"kind":       "model",
			"label":      "Embedding",
			"model_type": "embedding",
			"params_schema": map[string]any{
				"batch_size": intParam(1, 128, 32),
			},
		},
		"index": map[string]any{
			"kind":        "fixed",
			"label":       "Index (Qdrant+PG)",
			"description": "Vectors in Qdrant, full-text & metadata in Postgres",
		},

		// --- query chain ---
		"rewrite": map[string]any{
			"kind":  "strategy",
			"label": "Query Rewrite",
			"strategies": []any{
				map[string]any{
					"id":    "default",
					"label": "Default rewriter",
					"params_schema": map[string]any{
						"expand_acronyms": boolParam(true),
						"max_sub_queries": intParam(1, 5, 3),
					},
				},
				map[string]any{
					"id":            "none",
					"label":         "No rewriting",
					"params_schema": map[string]any{},
				},
			},
		},
		"retrieve": map[string]any{
			"kind":  "strategy",
			"label": "Hybrid Retrieval",
			// Node-level params mirror pipeline_config.retriever dense/sparse;
			// the selected strategy is pipeline_config.retriever.fusion.method.
			"params_schema": map[string]any{
				"dense": map[string]any{
					"top_k":                intParam(1, 200, 50),
					"similarity_threshold": floatParam(0, 1, 0.3),
				},
				"sparse": map[string]any{
					"top_k": intParam(1, 200, 50),
				},
			},
			"strategies": []any{
				map[string]any{
					"id":    "weighted_score",
					"label": "Weighted score fusion",
					"params_schema": map[string]any{
						"alpha":   floatParam(0, 1, 0.6),
						"final_k": intParam(1, 100, 20),
					},
				},
				map[string]any{
					"id":    "reciprocal_rank_fusion",
					"label": "Reciprocal rank fusion",
					"params_schema": map[string]any{
						"k":       intParam(1, 100, 60),
						"final_k": intParam(1, 100, 20),
					},
				},
				map[string]any{
					"id":    "auto_weight",
					"label": "Auto weight (query-adaptive)",
					"params_schema": map[string]any{
						"final_k": intParam(1, 100, 20),
						"auto_config": map[string]any{
							"type": "object",
							"params": map[string]any{
								"min_alpha":             floatParam(0, 1, 0.3),
								"max_alpha":             floatParam(0, 1, 0.85),
								"default_alpha":         floatParam(0, 1, 0.6),
								"keyword_bias_strength": floatParam(0, 1, 0.3),
							},
						},
					},
				},
			},
		},
		"rerank": map[string]any{
			"kind":       "model",
			"label":      "Reranker",
			"model_type": "reranker",
			"params_schema": map[string]any{
				"top_k": intParam(1, 20, 5),
			},
		},
		"generate": map[string]any{
			"kind":          "model",
			"label":         "Generator",
			"model_type":    "generation",
			"params_schema": map[string]any{},
			"extra": map[string]any{
				"prompt_name": map[string]any{
					"type":   "string",
					"source": "prompt_registry",
				},
				"fallback_model": map[string]any{
					"type":       "string",
					"model_type": "generation",
					"optional":   true,
				},
			},
		},
		"output_redact": map[string]any{
			"kind":       "strategy",
			"label":      "Output PII Redaction",
			"strategies": []any{presidioStrategy()},
		},
	}
}

// Get assembles the full catalog response: static chains/nodes plus the
// tenant's active models and latest active prompts.
func Get(models []ModelRow, prompts []PromptRow) map[string]any {
	if models == nil {
		models = []ModelRow{}
	}
	if prompts == nil {
		prompts = []PromptRow{}
	}
	return map[string]any{
		"chains": chains,
		"nodes":  nodes(),
		"models": models,
		"prompts": prompts,
	}
}
