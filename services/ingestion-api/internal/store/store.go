package store

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/ragpipeline/ingestion-api/internal/models"
)

// ErrNotFound is returned when a row does not exist.
var ErrNotFound = errors.New("not found")

// ErrSourceBusy is returned when a data source cannot be deleted because a
// running/queued job still references it.
var ErrSourceBusy = errors.New("source has a running ingestion job")

// Store wraps a pgx connection pool.
type Store struct {
	pool *pgxpool.Pool
}

// New creates a Store from an existing pool.
func New(pool *pgxpool.Pool) *Store {
	return &Store{pool: pool}
}

// ConnectWithRetry creates a pool and pings it, retrying while Postgres comes up.
func ConnectWithRetry(ctx context.Context, url string, attempts int, delay time.Duration) (*Store, error) {
	var lastErr error
	for i := 0; i < attempts; i++ {
		pool, err := pgxpool.New(ctx, url)
		if err == nil {
			pingCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
			err = pool.Ping(pingCtx)
			cancel()
		}
		if err == nil {
			return New(pool), nil
		}
		lastErr = err
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(delay):
		}
	}
	return nil, fmt.Errorf("connecting to postgres after %d attempts: %w", attempts, lastErr)
}

// Close closes the underlying pool.
func (s *Store) Close() {
	s.pool.Close()
}

// Pool exposes the underlying connection pool (used by the auth middleware
// for tenant lookups).
func (s *Store) Pool() *pgxpool.Pool {
	return s.pool
}

// ---------------------------------------------------------------- data sources

// CreateDataSource inserts a data_sources row.
func (s *Store) CreateDataSource(ctx context.Context, tenantID uuid.UUID, sourceType, name string, config json.RawMessage, pipelineID *uuid.UUID, schedule string) (*models.DataSource, error) {
	if len(config) == 0 {
		config = json.RawMessage(`{}`)
	}
	var id uuid.UUID
	err := s.pool.QueryRow(ctx, `
		INSERT INTO data_sources (tenant_id, source_type, name, config, pipeline_id, schedule)
		VALUES ($1, $2, $3, $4, $5, NULLIF($6, ''))
		RETURNING id`,
		tenantID, sourceType, name, config, pipelineID, schedule).Scan(&id)
	if err != nil {
		return nil, fmt.Errorf("creating data source: %w", err)
	}
	return s.GetDataSource(ctx, id)
}

// ListDataSources returns all data sources for a tenant.
func (s *Store) ListDataSources(ctx context.Context, tenantID uuid.UUID) ([]models.DataSource, error) {
	rows, err := s.pool.Query(ctx, `
		SELECT ds.id, ds.tenant_id, ds.source_type, ds.name, ds.config, ds.pipeline_id,
		       COALESCE(ds.schedule, ''), ds.status,
		       ds.last_run_at, COALESCE(ds.last_run_status, ''), ds.created_at, ds.updated_at,
		       COALESCE(p.pipeline_name, stp.pipeline_name, dp.pipeline_name) AS pipeline_name
		FROM data_sources ds
		LEFT JOIN pipeline_registry p ON p.id = ds.pipeline_id AND p.is_active
		LEFT JOIN source_type_pipelines stp ON stp.tenant_id = ds.tenant_id AND stp.source_type = ds.source_type
		LEFT JOIN LATERAL (
		    SELECT pipeline_name FROM pipeline_registry
		    WHERE tenant_id = ds.tenant_id AND pipeline_type = 'ingestion' AND is_default AND is_active
		    LIMIT 1
		) dp ON true
		WHERE ds.tenant_id = $1
		ORDER BY ds.created_at DESC`, tenantID)
	if err != nil {
		return nil, fmt.Errorf("listing data sources: %w", err)
	}
	defer rows.Close()

	out := []models.DataSource{}
	for rows.Next() {
		ds, err := scanDataSource(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, *ds)
	}
	return out, rows.Err()
}

// GetDataSource fetches one data source by id.
func (s *Store) GetDataSource(ctx context.Context, id uuid.UUID) (*models.DataSource, error) {
	row := s.pool.QueryRow(ctx, `
		SELECT ds.id, ds.tenant_id, ds.source_type, ds.name, ds.config, ds.pipeline_id,
		       COALESCE(ds.schedule, ''), ds.status,
		       ds.last_run_at, COALESCE(ds.last_run_status, ''), ds.created_at, ds.updated_at,
		       COALESCE(p.pipeline_name, stp.pipeline_name, dp.pipeline_name) AS pipeline_name
		FROM data_sources ds
		LEFT JOIN pipeline_registry p ON p.id = ds.pipeline_id AND p.is_active
		LEFT JOIN source_type_pipelines stp ON stp.tenant_id = ds.tenant_id AND stp.source_type = ds.source_type
		LEFT JOIN LATERAL (
		    SELECT pipeline_name FROM pipeline_registry
		    WHERE tenant_id = ds.tenant_id AND pipeline_type = 'ingestion' AND is_default AND is_active
		    LIMIT 1
		) dp ON true
		WHERE ds.id = $1`, id)
	ds, err := scanDataSource(row)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, fmt.Errorf("getting data source: %w", err)
	}
	return ds, nil
}

// GetDataSourceByName fetches one data source by (tenant, source_type, name).
// DeleteDataSource is a hard delete, so no status filtering is needed here.
func (s *Store) GetDataSourceByName(ctx context.Context, tenantID uuid.UUID, sourceType, name string) (*models.DataSource, error) {
	row := s.pool.QueryRow(ctx, `
		SELECT ds.id, ds.tenant_id, ds.source_type, ds.name, ds.config, ds.pipeline_id,
		       COALESCE(ds.schedule, ''), ds.status,
		       ds.last_run_at, COALESCE(ds.last_run_status, ''), ds.created_at, ds.updated_at,
		       COALESCE(p.pipeline_name, stp.pipeline_name, dp.pipeline_name) AS pipeline_name
		FROM data_sources ds
		LEFT JOIN pipeline_registry p ON p.id = ds.pipeline_id AND p.is_active
		LEFT JOIN source_type_pipelines stp ON stp.tenant_id = ds.tenant_id AND stp.source_type = ds.source_type
		LEFT JOIN LATERAL (
		    SELECT pipeline_name FROM pipeline_registry
		    WHERE tenant_id = ds.tenant_id AND pipeline_type = 'ingestion' AND is_default AND is_active
		    LIMIT 1
		) dp ON true
		WHERE ds.tenant_id = $1 AND ds.source_type = $2 AND ds.name = $3`, tenantID, sourceType, name)
	ds, err := scanDataSource(row)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, fmt.Errorf("getting data source by name: %w", err)
	}
	return ds, nil
}

// UpdateDataSource replaces the name, config, and optional pipeline_id of a
// data source (source_type is immutable) and returns the updated row.
func (s *Store) UpdateDataSource(ctx context.Context, id uuid.UUID, name string, config json.RawMessage, pipelineID *uuid.UUID) (*models.DataSource, error) {
	if len(config) == 0 {
		config = json.RawMessage(`{}`)
	}
	tag, err := s.pool.Exec(ctx, `
		UPDATE data_sources
		SET name = $2, config = $3, pipeline_id = $4, updated_at = now()
		WHERE id = $1`,
		id, name, config, pipelineID)
	if err != nil {
		return nil, fmt.Errorf("updating data source: %w", err)
	}
	if tag.RowsAffected() == 0 {
		return nil, ErrNotFound
	}
	return s.GetDataSource(ctx, id)
}

// DeleteDataSource removes a data source, refusing while a queued/running job references it.
func (s *Store) DeleteDataSource(ctx context.Context, id uuid.UUID) error {
	var running int
	err := s.pool.QueryRow(ctx, `
		SELECT COUNT(*) FROM ingestion_jobs
		WHERE status IN ('queued', 'running') AND source_config->>'source_id' = $1`,
		id.String()).Scan(&running)
	if err != nil {
		return fmt.Errorf("checking running jobs: %w", err)
	}
	if running > 0 {
		return ErrSourceBusy
	}

	tag, err := s.pool.Exec(ctx, `DELETE FROM data_sources WHERE id = $1`, id)
	if err != nil {
		return fmt.Errorf("deleting data source: %w", err)
	}
	if tag.RowsAffected() == 0 {
		return ErrNotFound
	}
	return nil
}

func scanDataSource(row pgx.Row) (*models.DataSource, error) {
	var ds models.DataSource
	err := row.Scan(&ds.ID, &ds.TenantID, &ds.SourceType, &ds.Name, &ds.Config, &ds.PipelineID,
		&ds.Schedule, &ds.Status, &ds.LastRunAt, &ds.LastRunStatus, &ds.CreatedAt, &ds.UpdatedAt, &ds.PipelineName)
	if err != nil {
		return nil, err
	}
	return &ds, nil
}

// ---------------------------------------------------------------- source type pipelines

// GetTypeBinding returns the pipeline bound to a (tenant, source_type) pair in
// source_type_pipelines, or "" when no binding exists.
func (s *Store) GetTypeBinding(ctx context.Context, tenantID uuid.UUID, sourceType string) (string, error) {
	var name string
	err := s.pool.QueryRow(ctx, `
		SELECT pipeline_name FROM source_type_pipelines
		WHERE tenant_id = $1 AND source_type = $2`, tenantID, sourceType).Scan(&name)
	if errors.Is(err, pgx.ErrNoRows) {
		return "", nil
	}
	if err != nil {
		return "", fmt.Errorf("getting source type pipeline binding: %w", err)
	}
	return name, nil
}

// GetPipelineNameByID returns the pipeline_name of an active pipeline by id.
func (s *Store) GetPipelineNameByID(ctx context.Context, id uuid.UUID) (string, error) {
	var name string
	err := s.pool.QueryRow(ctx, `
		SELECT pipeline_name FROM pipeline_registry
		WHERE id = $1 AND is_active`, id).Scan(&name)
	if errors.Is(err, pgx.ErrNoRows) {
		return "", nil
	}
	if err != nil {
		return "", fmt.Errorf("getting pipeline by id: %w", err)
	}
	return name, nil
}

// GetPipelineConfigByID returns the pipeline_config of an active pipeline by id.
func (s *Store) GetPipelineConfigByID(ctx context.Context, id uuid.UUID) (json.RawMessage, error) {
	var cfg json.RawMessage
	err := s.pool.QueryRow(ctx, `
		SELECT pipeline_config FROM pipeline_registry
		WHERE id = $1 AND is_active`, id).Scan(&cfg)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("getting pipeline config by id: %w", err)
	}
	return cfg, nil
}

// GetPipelineConfigByName returns the pipeline_config of an active pipeline by name.
func (s *Store) GetPipelineConfigByName(ctx context.Context, tenantID uuid.UUID, name string) (json.RawMessage, error) {
	var cfg json.RawMessage
	err := s.pool.QueryRow(ctx, `
		SELECT pipeline_config FROM pipeline_registry
		WHERE tenant_id = $1 AND pipeline_name = $2 AND is_active`, tenantID, name).Scan(&cfg)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("getting pipeline config by name: %w", err)
	}
	return cfg, nil
}

// GetDefaultIngestionPipeline returns the name of the tenant's default active
// ingestion pipeline, or "" if none exists.
func (s *Store) GetDefaultIngestionPipeline(ctx context.Context, tenantID uuid.UUID) (string, error) {
	var name string
	err := s.pool.QueryRow(ctx, `
		SELECT pipeline_name FROM pipeline_registry
		WHERE tenant_id = $1 AND pipeline_type = 'ingestion' AND is_default AND is_active
		LIMIT 1`, tenantID).Scan(&name)
	if errors.Is(err, pgx.ErrNoRows) {
		return "", nil
	}
	if err != nil {
		return "", fmt.Errorf("getting default ingestion pipeline: %w", err)
	}
	return name, nil
}

// ---------------------------------------------------------------- ingestion jobs

// CreateJob inserts an ingestion_jobs row with status queued. sourceConfig is a
// snapshot of the source config (with source_id injected) used for the run.
// pipelineSnapshot is the resolved pipeline config at crawl time, providing
// reproducibility even if the pipeline is edited later.
// createdBy is the preferred_username of the user who triggered the job.
func (s *Store) CreateJob(ctx context.Context, tenantID uuid.UUID, sourceType string, sourceConfig json.RawMessage, pipelineSnapshot json.RawMessage, createdBy string) (*models.IngestionJob, error) {
	row := s.pool.QueryRow(ctx, `
		INSERT INTO ingestion_jobs (tenant_id, source_type, source_config, pipeline_snapshot, created_by)
		VALUES ($1, $2, $3, $4, $5)
		RETURNING id, tenant_id, source_type, source_config, pipeline_snapshot, status, total_docs,
		          processed_docs, failed_docs, started_at, completed_at, error_log, created_by, created_at`,
		tenantID, sourceType, sourceConfig, pipelineSnapshot, createdBy)
	job, err := scanJob(row)
	if err != nil {
		return nil, fmt.Errorf("creating ingestion job: %w", err)
	}
	return job, nil
}

// GetJob fetches one ingestion job by id.
func (s *Store) GetJob(ctx context.Context, id uuid.UUID) (*models.IngestionJob, error) {
	row := s.pool.QueryRow(ctx, `
		SELECT id, tenant_id, source_type, source_config, pipeline_snapshot, status, total_docs,
		       processed_docs, failed_docs, started_at, completed_at, error_log, created_by, created_at
		FROM ingestion_jobs WHERE id = $1`, id)
	job, err := scanJob(row)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, fmt.Errorf("getting ingestion job: %w", err)
	}
	return job, nil
}

// FindActiveJobForSource returns the newest queued/running ingestion job that
// references the given data source (via the source_id injected into the job's
// source_config snapshot), or (nil, nil) when none is active. Unlike the
// runner's in-memory lock, this check survives restarts and stays true until
// the job reaches a terminal state.
func (s *Store) FindActiveJobForSource(ctx context.Context, tenantID, sourceID uuid.UUID) (*models.IngestionJob, error) {
	row := s.pool.QueryRow(ctx, `
		SELECT id, tenant_id, source_type, source_config, pipeline_snapshot, status, total_docs,
		       processed_docs, failed_docs, started_at, completed_at, error_log, created_by, created_at
		FROM ingestion_jobs
		WHERE tenant_id = $1 AND status IN ('queued', 'running')
		  AND source_config->>'source_id' = $2
		ORDER BY created_at DESC, id
		LIMIT 1`, tenantID, sourceID.String())
	job, err := scanJob(row)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("finding active job for source: %w", err)
	}
	return job, nil
}

// ListJobs returns the most recent ingestion jobs for a tenant (created_at
// DESC) plus the total number of jobs. limit defaults to 20 and caps at 100.
func (s *Store) ListJobs(ctx context.Context, tenantID uuid.UUID, limit int) ([]models.IngestionJob, int, error) {
	if limit <= 0 || limit > 100 {
		limit = 20
	}

	var total int
	if err := s.pool.QueryRow(ctx,
		`SELECT COUNT(*) FROM ingestion_jobs WHERE tenant_id = $1`, tenantID).Scan(&total); err != nil {
		return nil, 0, fmt.Errorf("counting ingestion jobs: %w", err)
	}

	rows, err := s.pool.Query(ctx, `
		SELECT id, tenant_id, source_type, source_config, pipeline_snapshot, status, total_docs,
		       processed_docs, failed_docs, started_at, completed_at, error_log, created_by, created_at
		FROM ingestion_jobs
		WHERE tenant_id = $1
		ORDER BY created_at DESC, id
		LIMIT $2`, tenantID, limit)
	if err != nil {
		return nil, 0, fmt.Errorf("listing ingestion jobs: %w", err)
	}
	defer rows.Close()

	items := []models.IngestionJob{}
	for rows.Next() {
		j, err := scanJob(rows)
		if err != nil {
			return nil, 0, err
		}
		items = append(items, *j)
	}
	if err := rows.Err(); err != nil {
		return nil, 0, err
	}
	return items, total, nil
}

// UpdateJobStatus sets the job status (and completed_at for terminal states).
func (s *Store) UpdateJobStatus(ctx context.Context, id uuid.UUID, status string) error {
	_, err := s.pool.Exec(ctx, `
		UPDATE ingestion_jobs
		SET status = $2,
		    completed_at = CASE WHEN $2 IN ('completed', 'failed', 'cancelled') THEN now() ELSE completed_at END
		WHERE id = $1`, id, status)
	return err
}

// SetJobRunning marks the job running and presets total_docs.
func (s *Store) SetJobRunning(ctx context.Context, id uuid.UUID, totalDocs int) error {
	_, err := s.pool.Exec(ctx, `
		UPDATE ingestion_jobs
		SET status = 'running', started_at = COALESCE(started_at, now()), total_docs = $2
		WHERE id = $1`, id, totalDocs)
	return err
}

// FinalizeJobTotal sets the definitive total_docs after the crawl has delivered
// every message. Completion itself is signalled by the indexer worker.
func (s *Store) FinalizeJobTotal(ctx context.Context, id uuid.UUID, total int) error {
	_, err := s.pool.Exec(ctx, `UPDATE ingestion_jobs SET total_docs = $2 WHERE id = $1`, id, total)
	return err
}

// FailJob marks the job failed with a top-level error appended to error_log.
func (s *Store) FailJob(ctx context.Context, id uuid.UUID, cause error) error {
	if err := s.AppendJobError(ctx, id, "", "connector", cause.Error()); err != nil {
		return err
	}
	return s.UpdateJobStatus(ctx, id, "failed")
}

// AppendJobError appends one entry to error_log (jsonb array, capped at 100
// entries, oldest dropped) and increments failed_docs.
func (s *Store) AppendJobError(ctx context.Context, id uuid.UUID, docID, stage, errMsg string) error {
	entry, err := json.Marshal(models.JobError{
		DocID: docID,
		Stage: stage,
		Error: errMsg,
		Time:  time.Now().UTC(),
	})
	if err != nil {
		return err
	}
	_, err = s.pool.Exec(ctx, `
		UPDATE ingestion_jobs
		SET failed_docs = failed_docs + 1,
		    error_log = COALESCE((
		        SELECT jsonb_agg(e) FROM (
		            SELECT e FROM jsonb_array_elements(error_log || $2::jsonb) AS e
		            OFFSET GREATEST(jsonb_array_length(error_log) + 1 - 100, 0)
		        ) s
		    ), '[]'::jsonb)
		WHERE id = $1`, id, string(entry))
	return err
}

func scanJob(row pgx.Row) (*models.IngestionJob, error) {
	var j models.IngestionJob
	err := row.Scan(&j.ID, &j.TenantID, &j.SourceType, &j.SourceConfig, &j.PipelineSnapshot,
		&j.Status, &j.TotalDocs, &j.ProcessedDocs, &j.FailedDocs, &j.StartedAt, &j.CompletedAt,
		&j.ErrorLog, &j.CreatedBy, &j.CreatedAt)
	if err != nil {
		return nil, err
	}
	return &j, nil
}

// ---------------------------------------------------------------- documents

// DocumentPage is a cursor-paginated slice of documents.
type DocumentPage struct {
	Items      []models.Document
	Total      int64
	NextCursor string
	HasMore    bool
}

// ListDocuments returns a page of documents for a tenant, optionally filtered
// by pipeline_status. The cursor is a simple opaque offset.
func (s *Store) ListDocuments(ctx context.Context, tenantID uuid.UUID, status, cursor string, limit int) (*DocumentPage, error) {
	if limit <= 0 || limit > 100 {
		limit = 20
	}
	offset := 0
	if cursor != "" {
		n, err := strconv.Atoi(cursor)
		if err != nil || n < 0 {
			return nil, fmt.Errorf("invalid cursor")
		}
		offset = n
	}

	where := `tenant_id = $1`
	args := []any{tenantID}
	if status != "" {
		where += ` AND pipeline_status = $2`
		args = append(args, status)
	}

	var total int64
	countQuery := `SELECT COUNT(*) FROM documents WHERE ` + where
	if err := s.pool.QueryRow(ctx, countQuery, args...).Scan(&total); err != nil {
		return nil, fmt.Errorf("counting documents: %w", err)
	}

	listQuery := `
		SELECT id, tenant_id, source_type, COALESCE(source_ref, ''), COALESCE(content_type, ''),
		       COALESCE(title, ''), COALESCE(language, ''), COALESCE(file_size_bytes, 0),
		       COALESCE(classification, ''), metadata, acl, pipeline_status,
		       COALESCE(error_message, ''), created_at, updated_at
		FROM documents
		WHERE ` + where + `
		ORDER BY created_at DESC, id
		LIMIT $` + strconv.Itoa(len(args)+1) + ` OFFSET $` + strconv.Itoa(len(args)+2)
	args = append(args, limit, offset)

	rows, err := s.pool.Query(ctx, listQuery, args...)
	if err != nil {
		return nil, fmt.Errorf("listing documents: %w", err)
	}
	defer rows.Close()

	items := []models.Document{}
	for rows.Next() {
		d, err := scanDocument(rows)
		if err != nil {
			return nil, err
		}
		items = append(items, *d)
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}

	page := &DocumentPage{Items: items, Total: total}
	if int64(offset+len(items)) < total {
		page.NextCursor = strconv.Itoa(offset + len(items))
		page.HasMore = true
	}
	return page, nil
}

// GetDocument fetches one document including its chunk count.
func (s *Store) GetDocument(ctx context.Context, id uuid.UUID) (*models.Document, error) {
	row := s.pool.QueryRow(ctx, `
		SELECT d.id, d.tenant_id, d.source_type, COALESCE(d.source_ref, ''), COALESCE(d.content_type, ''),
		       COALESCE(d.title, ''), COALESCE(d.language, ''), COALESCE(d.file_size_bytes, 0),
		       COALESCE(d.classification, ''), d.metadata, d.acl, d.pipeline_status,
		       COALESCE(d.error_message, ''), d.created_at, d.updated_at,
		       (SELECT COUNT(*) FROM chunks c WHERE c.doc_id = d.id) AS chunks_count
		FROM documents d WHERE d.id = $1`, id)
	var d models.Document
	err := row.Scan(&d.ID, &d.TenantID, &d.SourceType, &d.SourceRef, &d.ContentType,
		&d.Title, &d.Language, &d.FileSizeBytes, &d.Classification, &d.Metadata, &d.ACL,
		&d.PipelineStatus, &d.ErrorMessage, &d.CreatedAt, &d.UpdatedAt, &d.ChunksCount)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, fmt.Errorf("getting document: %w", err)
	}
	return &d, nil
}

// FindDocumentByRef looks up a document by its source_ref within a tenant.
// Primarily used by webhook handlers to locate documents for deletion.
func (s *Store) FindDocumentByRef(ctx context.Context, tenantID uuid.UUID, ref string) (*models.Document, error) {
	row := s.pool.QueryRow(ctx, `
		SELECT d.id, d.tenant_id, d.source_type, COALESCE(d.source_ref, ''), COALESCE(d.content_type, ''),
		       COALESCE(d.title, ''), COALESCE(d.language, ''), COALESCE(d.file_size_bytes, 0),
		       COALESCE(d.classification, ''), d.metadata, d.acl, d.pipeline_status,
		       COALESCE(d.error_message, ''), d.created_at, d.updated_at,
		       (SELECT COUNT(*) FROM chunks c WHERE c.doc_id = d.id) AS chunks_count
		FROM documents d WHERE d.tenant_id = $1 AND d.source_ref = $2
		ORDER BY d.created_at DESC LIMIT 1`, tenantID, ref)
	var d models.Document
	err := row.Scan(&d.ID, &d.TenantID, &d.SourceType, &d.SourceRef, &d.ContentType,
		&d.Title, &d.Language, &d.FileSizeBytes, &d.Classification, &d.Metadata, &d.ACL,
		&d.PipelineStatus, &d.ErrorMessage, &d.CreatedAt, &d.UpdatedAt, &d.ChunksCount)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, fmt.Errorf("finding document by ref: %w", err)
	}
	return &d, nil
}

// ListFailedDocumentsBySource returns the source_ref values of documents in the
// failed state for a given tenant and source type. limit <= 0 means no limit.
func (s *Store) ListFailedDocumentsBySource(ctx context.Context, tenantID uuid.UUID, sourceType string, limit int) ([]string, error) {
	query := `
		SELECT source_ref FROM documents
		WHERE tenant_id = $1 AND source_type = $2 AND pipeline_status = 'failed'
		ORDER BY updated_at DESC`
	args := []any{tenantID, sourceType}
	if limit > 0 {
		query += ` LIMIT $3`
		args = append(args, limit)
	}

	rows, err := s.pool.Query(ctx, query, args...)
	if err != nil {
		return nil, fmt.Errorf("listing failed documents: %w", err)
	}
	defer rows.Close()

	var refs []string
	for rows.Next() {
		var ref string
		if err := rows.Scan(&ref); err != nil {
			return nil, err
		}
		if ref != "" {
			refs = append(refs, ref)
		}
	}
	return refs, rows.Err()
}

// DeleteDocument removes a document row (chunks cascade).
func (s *Store) DeleteDocument(ctx context.Context, id uuid.UUID) error {
	tag, err := s.pool.Exec(ctx, `DELETE FROM documents WHERE id = $1`, id)
	if err != nil {
		return fmt.Errorf("deleting document: %w", err)
	}
	if tag.RowsAffected() == 0 {
		return ErrNotFound
	}
	return nil
}

func scanDocument(row pgx.Row) (*models.Document, error) {
	var d models.Document
	err := row.Scan(&d.ID, &d.TenantID, &d.SourceType, &d.SourceRef, &d.ContentType,
		&d.Title, &d.Language, &d.FileSizeBytes, &d.Classification, &d.Metadata, &d.ACL,
		&d.PipelineStatus, &d.ErrorMessage, &d.CreatedAt, &d.UpdatedAt)
	if err != nil {
		return nil, err
	}
	return &d, nil
}
