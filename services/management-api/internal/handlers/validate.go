package handlers

import (
	"context"
	"fmt"

	"github.com/google/uuid"
	"github.com/ragpipeline/management-api/internal/store"
)

// FieldError pinpoints one validation problem in a pipeline_config.
type FieldError struct {
	Node    string `json:"node"`
	Message string `json:"message"`
}

func sectionOf(cfg map[string]any, key string) map[string]any {
	if v, ok := cfg[key].(map[string]any); ok {
		return v
	}
	return nil
}

func stringField(m map[string]any, key string) string {
	if v, ok := m[key].(string); ok {
		return v
	}
	return ""
}

func numberField(m map[string]any, key string) (float64, bool) {
	if v, ok := m[key].(float64); ok {
		return v, true
	}
	return 0, false
}

// validatePipelineConfig checks a pipeline_config against the module catalog
// and the tenant's model/prompt registries. It returns one FieldError per
// problem found; an empty slice means the config is valid.
// The pipelineType argument ("ingestion" or "query") controls which sections
// are required.
func validatePipelineConfig(st *store.Store, ctx context.Context, tenantID uuid.UUID, cfg map[string]any, pipelineType string) []FieldError {
	var errs []FieldError
	add := func(node, format string, args ...any) {
		errs = append(errs, FieldError{Node: node, Message: fmt.Sprintf(format, args...)})
	}

	// Required top-level sections depend on pipeline type.
	required := []string{"rewriter", "retriever", "reranker", "generator", "redaction"}
	if pipelineType == "ingestion" {
		required = append(required, "ingestion")
	}
	sections := map[string]map[string]any{}
	for _, key := range required {
		sec := sectionOf(cfg, key)
		if sec == nil {
			add(key, "missing required section '%s'", key)
		}
		sections[key] = sec
	}

	ingestion := sections["ingestion"]
	var chunking, embedding map[string]any
	if pipelineType == "ingestion" && ingestion != nil {
		chunking = sectionOf(ingestion, "chunking")
		if chunking == nil {
			add("chunk", "missing required section 'ingestion.chunking'")
		}
		embedding = sectionOf(ingestion, "embedding")
		if embedding == nil {
			add("embed", "missing required section 'ingestion.embedding'")
		}
		if sectionOf(ingestion, "redaction") == nil {
			add("redact", "missing required section 'ingestion.redaction'")
		}
	}

	models, err := st.ActiveModelTypes(ctx, tenantID)
	if err != nil {
		add("models", "failed to load model_registry: %v", err)
		return errs
	}
	prompts, err := st.ActivePromptNames(ctx, tenantID)
	if err != nil {
		add("prompts", "failed to load prompt_registry: %v", err)
		return errs
	}

	checkModel := func(node, name, wantType string) {
		if name == "" {
			add(node, "model reference is required")
			return
		}
		typ, ok := models[name]
		if !ok {
			add(node, "model '%s' not found or inactive in model_registry", name)
			return
		}
		if typ != wantType {
			add(node, "model '%s' has model_type '%s', need '%s'", name, typ, wantType)
		}
	}

	// Model references.
	if embedding != nil {
		checkModel("embed", stringField(embedding, "model"), "embedding")
	}
	if reranker := sections["reranker"]; reranker != nil {
		checkModel("rerank", stringField(reranker, "model"), "reranker")
	}
	if generator := sections["generator"]; generator != nil {
		checkModel("generate", stringField(generator, "model_name"), "generation")
		if fb := stringField(generator, "fallback_model"); fb != "" {
			checkModel("generate", fb, "generation")
		}
		promptName := stringField(generator, "prompt_name")
		if promptName == "" {
			add("generate", "prompt_name is required")
		} else if !prompts[promptName] {
			add("generate", "prompt '%s' not found or inactive in prompt_registry", promptName)
		}
	}

	checkRange := func(node, field string, v, min, max float64) {
		if v < min || v > max {
			add(node, "%s must be between %g and %g (got %g)", field, min, max, v)
		}
	}

	// Numeric parameter ranges (per catalog params_schema).
	if chunking != nil {
		size, hasSize := numberField(chunking, "chunk_size_chars")
		if hasSize {
			checkRange("chunk", "chunk_size_chars", size, 256, 8192)
		}
		overlap, hasOverlap := numberField(chunking, "chunk_overlap_chars")
		if hasOverlap {
			checkRange("chunk", "chunk_overlap_chars", overlap, 0, 2048)
		}
		if hasSize && hasOverlap && overlap >= size {
			add("chunk", "chunk_overlap_chars (%g) must be smaller than chunk_size_chars (%g)", overlap, size)
		}
	}
	if embedding != nil {
		if v, ok := numberField(embedding, "batch_size"); ok {
			checkRange("embed", "batch_size", v, 1, 128)
		}
	}
	if reranker := sections["reranker"]; reranker != nil {
		if v, ok := numberField(reranker, "top_k"); ok {
			checkRange("rerank", "top_k", v, 1, 20)
		}
	}
	if retriever := sections["retriever"]; retriever != nil {
		if dense := sectionOf(retriever, "dense"); dense != nil {
			if v, ok := numberField(dense, "top_k"); ok {
				checkRange("retrieve", "dense.top_k", v, 1, 200)
			}
			if v, ok := numberField(dense, "similarity_threshold"); ok {
				checkRange("retrieve", "dense.similarity_threshold", v, 0, 1)
			}
		}
		if sparse := sectionOf(retriever, "sparse"); sparse != nil {
			if v, ok := numberField(sparse, "top_k"); ok {
				checkRange("retrieve", "sparse.top_k", v, 1, 200)
			}
		}
		if fusion := sectionOf(retriever, "fusion"); fusion != nil {
			if v, ok := numberField(fusion, "alpha"); ok {
				checkRange("retrieve", "fusion.alpha", v, 0, 1)
			}
			if v, ok := numberField(fusion, "final_k"); ok {
				checkRange("retrieve", "fusion.final_k", v, 1, 100)
			}
		}
	}

	return errs
}
