-- ============================================================
-- Source-type level pipeline bindings
-- One pipeline per (tenant, source_type); data_sources instances of that
-- type share it unless the instance config overrides with its own
-- pipeline_name. Resolution order at crawl time:
--   instance config.pipeline_name -> this table -> tenant default pipeline.
-- ============================================================

CREATE TABLE IF NOT EXISTS source_type_pipelines (
    tenant_id    UUID NOT NULL REFERENCES tenants(id),
    source_type  VARCHAR(32) NOT NULL,
    pipeline_name VARCHAR(128) NOT NULL,
    updated_at   TIMESTAMPTZ DEFAULT now(),
    PRIMARY KEY (tenant_id, source_type)
);
