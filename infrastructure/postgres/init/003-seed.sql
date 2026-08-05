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
    ('00000000-0000-0000-0000-000000000001', 'reranker-marco', 'reranker', 'sentence-transformers', 'cross-encoder/ms-marco-MiniLM-L-6-v2',
     '{"top_k": 5}', 0.0),
    -- Modules referenced by seeded pipelines (kept in sync so pipeline validation passes)
    ('00000000-0000-0000-0000-000000000001', 'zhipu-embedding-2', 'embedding', 'zhipuai', 'embedding-2',
     '{"dimensions": 1024, "normalize": true}', 0.0),
    ('00000000-0000-0000-0000-000000000001', 'cross-encoder/ms-marco-MiniLM-L-6-v2', 'reranker', 'sentence-transformers', 'cross-encoder/ms-marco-MiniLM-L-6-v2',
     '{"top_k": 5}', 0.0),
    ('00000000-0000-0000-0000-000000000001', 'gpt-4o-fallback', 'generation', 'openai', 'gpt-4o',
     '{"temperature": 0.3, "max_tokens": 4096, "via": "litellm"}', 0.01)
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

-- Register default ingestion pipeline (auto-weight hybrid retrieval)
INSERT INTO pipeline_registry (tenant_id, pipeline_name, pipeline_type, description, pipeline_config, version, is_default) VALUES
    ('00000000-0000-0000-0000-000000000001', 'default-pipeline', 'ingestion', 'Standard RAG ingestion pipeline with auto-weight hybrid retrieval (BM25 + vector)',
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
       },
       "vector_space": "general",
       "query_enabled": true,
       "ingestion": {
         "chunking": {"chunk_size_chars": 2048, "chunk_overlap_chars": 512},
         "embedding": {"model": "zhipu-embedding-2", "batch_size": 32},
         "redaction": {
           "enabled": true,
           "classifications": ["public", "internal"],
           "entities": ["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD", "US_SSN", "US_PASSPORT", "IBAN_CODE", "IP_ADDRESS", "DATE_OF_BIRTH"]
         }
       }
     }', 1, true)
ON CONFLICT (tenant_id, pipeline_name, version) DO NOTHING;

-- Register keyword-heavy pipeline (BM25 bias for ticket/code lookups)
INSERT INTO pipeline_registry (tenant_id, pipeline_name, pipeline_type, description, pipeline_config, version, is_default) VALUES
    ('00000000-0000-0000-0000-000000000001', 'keyword-pipeline', 'ingestion', 'BM25-biased pipeline for ticket IDs, error codes, and exact-match lookups',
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
       "redaction": {"enabled": true, "entities": ["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD", "US_SSN"]},
       "vector_space": "general",
       "query_enabled": true,
       "ingestion": {
         "chunking": {"chunk_size_chars": 2048, "chunk_overlap_chars": 512},
         "embedding": {"model": "zhipu-embedding-2", "batch_size": 32},
         "redaction": {"enabled": true, "classifications": ["public", "internal"],
           "entities": ["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD", "US_SSN", "US_PASSPORT", "IBAN_CODE", "IP_ADDRESS", "DATE_OF_BIRTH"]}
       }
     }', 1, false)
ON CONFLICT (tenant_id, pipeline_name, version) DO NOTHING;

-- Register semantic-heavy pipeline (vector bias for NL questions and explanations)
INSERT INTO pipeline_registry (tenant_id, pipeline_name, pipeline_type, description, pipeline_config, version, is_default) VALUES
    ('00000000-0000-0000-0000-000000000001', 'semantic-pipeline', 'ingestion', 'Vector-biased pipeline for natural language questions and explanations',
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
       "redaction": {"enabled": true, "entities": ["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD", "US_SSN"]},
       "vector_space": "general",
       "query_enabled": true,
       "ingestion": {
         "chunking": {"chunk_size_chars": 2048, "chunk_overlap_chars": 512},
         "embedding": {"model": "zhipu-embedding-2", "batch_size": 32},
         "redaction": {"enabled": true, "classifications": ["public", "internal"],
           "entities": ["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD", "US_SSN", "US_PASSPORT", "IBAN_CODE", "IP_ADDRESS", "DATE_OF_BIRTH"]}
       }
     }', 1, false)
ON CONFLICT (tenant_id, pipeline_name, version) DO NOTHING;

-- Register default query pipeline. Query pipelines are not bound to data sources;
-- they aggregate retrieval targets from active ingestion pipelines.
INSERT INTO pipeline_registry (tenant_id, pipeline_name, pipeline_type, description, pipeline_config, version, is_default) VALUES
    ('00000000-0000-0000-0000-000000000001', 'default-query', 'query', 'Default query pipeline (rewrite → retrieve → rerank → generate)',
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
       },
       "output_redact": {
         "enabled": true,
         "classifications": ["public", "internal"],
         "entities": ["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD", "US_SSN", "US_PASSPORT", "IBAN_CODE", "IP_ADDRESS", "DATE_OF_BIRTH"]
       }
     }', 1, true)
ON CONFLICT (tenant_id, pipeline_name, version) DO NOTHING;

-- Register Nextcloud group-folders source (crawled via WebDAV; folder boundary = ACL tag)
INSERT INTO data_sources (tenant_id, source_type, name, config, schedule, status) VALUES
    ('00000000-0000-0000-0000-000000000001', 'nextcloud', 'Nextcloud Group Folders (Engineering/Legal)',
     '{
       "base_url": "http://nextcloud:80",
       "username": "admin",
       "password": "changeme123",
       "folders": {"Engineering": "engineering", "Legal": "legal"}
     }',
     NULL, 'active')
ON CONFLICT DO NOTHING;
