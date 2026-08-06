-- Migration: drop pipeline_registry.version and add job-time pipeline snapshot.
-- Run this against an existing database that was created before the
-- single-row-per-pipeline refactor.

BEGIN;

-- 1. Decide which row to keep per (tenant_id, pipeline_name): the latest version.
WITH keepers AS (
    SELECT DISTINCT ON (tenant_id, pipeline_name)
        id AS keep_id,
        tenant_id,
        pipeline_name
    FROM pipeline_registry
    WHERE is_active
    ORDER BY tenant_id, pipeline_name, version DESC, updated_at DESC
),
-- 2. Map obsolete pipeline IDs to the kept ID for the same name.
id_map AS (
    SELECT p.id AS old_id, k.keep_id AS new_id
    FROM pipeline_registry p
    JOIN keepers k ON p.tenant_id = k.tenant_id AND p.pipeline_name = k.pipeline_name
    WHERE p.id <> k.keep_id
)
-- 3. Repoint data_sources to the surviving pipeline row.
UPDATE data_sources ds
SET pipeline_id = m.new_id
FROM id_map m
WHERE ds.pipeline_id = m.old_id;

-- 4. Remove obsolete pipeline rows (anything not in keepers).
DELETE FROM pipeline_registry
WHERE id NOT IN (
    SELECT DISTINCT ON (tenant_id, pipeline_name) id
    FROM pipeline_registry
    WHERE is_active
    ORDER BY tenant_id, pipeline_name, version DESC, updated_at DESC
);

-- 5. Drop the version column and tighten the unique constraint.
ALTER TABLE pipeline_registry DROP COLUMN IF EXISTS version;
ALTER TABLE pipeline_registry DROP CONSTRAINT IF EXISTS pipeline_registry_tenant_id_pipeline_name_version_key;
ALTER TABLE pipeline_registry ADD CONSTRAINT pipeline_registry_tenant_id_pipeline_name_key
    UNIQUE (tenant_id, pipeline_name);

-- 6. Add job-time pipeline snapshot column.
ALTER TABLE ingestion_jobs ADD COLUMN IF NOT EXISTS pipeline_snapshot JSONB;

-- 7. Drop obsolete query log version column.
ALTER TABLE query_log DROP COLUMN IF EXISTS pipeline_version;

COMMIT;
