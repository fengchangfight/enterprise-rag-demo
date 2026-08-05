-- ============================================================
-- Source-type level pipeline bindings
-- One ingestion pipeline per (tenant, source_type); data_sources instances of
-- that type share it unless they set their own pipeline_id.
-- Resolution order at crawl time:
--   data_sources.pipeline_id -> source_type_pipelines.pipeline_name -> tenant default ingestion pipeline.
-- ============================================================

-- Backfill pipeline_type for deployments that existed before the type split.
-- All pre-existing pipelines are treated as ingestion pipelines.
ALTER TABLE pipeline_registry ADD COLUMN IF NOT EXISTS pipeline_type VARCHAR(32) DEFAULT 'ingestion';
UPDATE pipeline_registry SET pipeline_type = 'ingestion' WHERE pipeline_type IS NULL;
ALTER TABLE pipeline_registry ALTER COLUMN pipeline_type SET NOT NULL;
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'chk_pipeline_type'
    ) THEN
        ALTER TABLE pipeline_registry ADD CONSTRAINT chk_pipeline_type
            CHECK (pipeline_type IN ('ingestion', 'query'));
    END IF;
END $$;

-- Per-instance ingestion pipeline override.
ALTER TABLE data_sources ADD COLUMN IF NOT EXISTS pipeline_id UUID REFERENCES pipeline_registry(id);

CREATE TABLE IF NOT EXISTS source_type_pipelines (
    tenant_id     UUID NOT NULL REFERENCES tenants(id),
    source_type   VARCHAR(32) NOT NULL,
    pipeline_name VARCHAR(128) NOT NULL,
    updated_at    TIMESTAMPTZ DEFAULT now(),
    PRIMARY KEY (tenant_id, source_type)
);
