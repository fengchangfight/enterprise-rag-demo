-- ============================================================
-- Seed Data for POC Demo
-- ============================================================

-- Create tenants (3-tenant model: corrected from earlier 6-tenant design)
INSERT INTO tenants (id, name, display_name, realm_id, settings) VALUES
    ('00000000-0000-0000-0000-000000000001', 'acmecorp', 'AcmeCorp — 8,500 employees', 'acmecorp', '{"default_language": "en", "retention_days": 90, "max_users": 10000}'),
    ('00000000-0000-0000-0000-000000000002', 'auditpartners', 'AuditPartners LLC — External Auditors', 'acmecorp', '{"default_language": "en", "retention_days": 365, "max_users": 20, "cross_tenant_read": ["acmecorp"]}'),
    ('00000000-0000-0000-0000-000000000003', 'platform', 'Platform Operations — System Administrators', 'acmecorp', '{"default_language": "en", "retention_days": 90, "max_users": 200}')
ON CONFLICT (name) DO NOTHING;

-- Register default models (DeepSeek API — no local GPU needed)
INSERT INTO model_registry (tenant_id, model_name, model_type, provider, model_id, config, cost_per_1k) VALUES
    ('00000000-0000-0000-0000-000000000001', 'deepseek-cheap', 'generation', 'deepseek', 'deepseek-chat',
     '{"temperature": 0.1, "max_tokens": 1024, "context_window": 8192}', 0.00014),
    ('00000000-0000-0000-0000-000000000001', 'deepseek-standard', 'generation', 'deepseek', 'deepseek-v4-pro',
     '{"temperature": 0.3, "max_tokens": 4096, "context_window": 32768}', 0.00028),
    ('00000000-0000-0000-0000-000000000001', 'embedding-minilm', 'embedding', 'sentence-transformers', 'all-MiniLM-L6-v2',
     '{"dimensions": 384, "normalize": true}', 0.0),
    ('00000000-0000-0000-0000-000000000001', 'reranker-marco', 'reranker', 'sentence-transformers', 'cross-encoder/ms-marco-MiniLM-L-6-v2',
     '{"top_k": 5}', 0.0)
ON CONFLICT (tenant_id, model_name) DO NOTHING;

-- Register default prompt
INSERT INTO prompt_registry (tenant_id, prompt_name, prompt_type, template, variables, version) VALUES
    ('00000000-0000-0000-0000-000000000001', 'default-rag-system', 'system',
     E'You are an enterprise AI assistant. Answer questions based ONLY on the provided context.\nIf the context does not contain the answer, say "I cannot find this information in the available documents."\n\nContext:\n{% for chunk in chunks %}\n--- [{{ chunk.title }}] ---\n{{ chunk.content }}\n{% endfor %}\n\nUser Question: {{ query }}\n\nAnswer:',
     '["chunks", "query"]', 1),
    ('00000000-0000-0000-0000-000000000001', 'strict-rag-system', 'system',
     E'You are a compliance-focused AI assistant. You MUST answer ONLY from the provided context.\nIf you cannot find explicit support in the context, respond: "Based on the available documents, I cannot confirm this."\nNever speculate or use outside knowledge.\n\nRelevant Documents:\n{% for chunk in chunks %}\n[Document: {{ chunk.title }}]\n{{ chunk.content }}\n{% endfor %}\n\nQuestion: {{ query }}',
     '["chunks", "query"]', 1)
ON CONFLICT (tenant_id, prompt_name, version) DO NOTHING;

-- Register default pipeline (auto-weight hybrid retrieval)
INSERT INTO pipeline_registry (tenant_id, pipeline_name, description, pipeline_config, version, is_default) VALUES
    ('00000000-0000-0000-0000-000000000001', 'default-pipeline', 'Standard RAG pipeline with auto-weight hybrid retrieval (BM25 + vector)',
     '{
       "rewriter": {"type": "default", "expand_acronyms": true, "max_sub_queries": 3},
       "retriever": {
         "type": "hybrid",
         "dense": {"top_k": 50, "similarity_threshold": 0.3},
         "sparse": {"top_k": 50, "tsquery_expansion": true},
         "fusion": {
           "method": "auto_weight",
           "final_k": 20,
           "auto_config": {
             "min_alpha": 0.3,
             "max_alpha": 0.85,
             "default_alpha": 0.6,
             "keyword_bias_strength": 0.3
           }
         }
       },
       "reranker": {"model": "cross-encoder/ms-marco-MiniLM-L-6-v2", "top_k": 5},
       "generator": {
         "model_name": "deepseek-standard",
         "prompt_name": "default-rag-system",
         "fallback_model": "gpt-4o-fallback",
         "fallback_conditions": {"max_latency_ms": 30000, "max_retries": 2}
       },
       "redaction": {
         "enabled": true,
         "entities": ["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD", "US_SSN"]
       }
     }', 1, true)
ON CONFLICT (tenant_id, pipeline_name, version) DO NOTHING;

-- Register keyword-heavy pipeline (BM25 bias for ticket/code lookups)
INSERT INTO pipeline_registry (tenant_id, pipeline_name, description, pipeline_config, version, is_default) VALUES
    ('00000000-0000-0000-0000-000000000001', 'keyword-pipeline', 'BM25-biased pipeline for ticket IDs, error codes, and exact-match lookups',
     '{
       "rewriter": {"type": "default", "expand_acronyms": true, "max_sub_queries": 3},
       "retriever": {
         "type": "hybrid",
         "dense": {"top_k": 30, "similarity_threshold": 0.3},
         "sparse": {"top_k": 80, "tsquery_expansion": true},
         "fusion": {"method": "weighted_score", "alpha": 0.25, "final_k": 20}
       },
       "reranker": {"model": "cross-encoder/ms-marco-MiniLM-L-6-v2", "top_k": 5},
       "generator": {"model_name": "deepseek-standard", "prompt_name": "default-rag-system"},
       "redaction": {"enabled": true, "entities": ["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD", "US_SSN"]}
     }', 1, false)
ON CONFLICT (tenant_id, pipeline_name, version) DO NOTHING;

-- Register semantic-heavy pipeline (vector bias for NL questions and explanations)
INSERT INTO pipeline_registry (tenant_id, pipeline_name, description, pipeline_config, version, is_default) VALUES
    ('00000000-0000-0000-0000-000000000001', 'semantic-pipeline', 'Vector-biased pipeline for natural language questions and explanations',
     '{
       "rewriter": {"type": "default", "expand_acronyms": true, "max_sub_queries": 5},
       "retriever": {
         "type": "hybrid",
         "dense": {"top_k": 80, "similarity_threshold": 0.3},
         "sparse": {"top_k": 30, "tsquery_expansion": true},
         "fusion": {"method": "weighted_score", "alpha": 0.85, "final_k": 20}
       },
       "reranker": {"model": "cross-encoder/ms-marco-MiniLM-L-6-v2", "top_k": 5},
       "generator": {"model_name": "deepseek-standard", "prompt_name": "default-rag-system"},
       "redaction": {"enabled": true, "entities": ["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD", "US_SSN"]}
     }', 1, false)
ON CONFLICT (tenant_id, pipeline_name, version) DO NOTHING;

-- Register sample data source (MinIO)
INSERT INTO data_sources (tenant_id, source_type, name, config, schedule, status) VALUES
    ('00000000-0000-0000-0000-000000000001', 'minio', 'Corporate Documents (MinIO)',
     '{
       "endpoint": "minio:9000",
       "bucket": "corporate-docs",
       "prefix": "",
       "access_key": "minioadmin",
       "secret_key": "changeme_minio_2024",
       "file_extensions": [".pdf", ".docx", ".txt", ".md"],
       "recursive": true
     }',
     '0 2 * * *', 'active')
ON CONFLICT DO NOTHING;
