package jobs

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"path"
	"sync"
	"time"

	"github.com/google/uuid"
	"github.com/minio/minio-go/v7"
	"github.com/ragpipeline/ingestion-api/internal/connectors"
	"github.com/ragpipeline/ingestion-api/internal/kafka"
	"github.com/ragpipeline/ingestion-api/internal/models"
	"github.com/ragpipeline/ingestion-api/internal/store"
)

// RawBucket is the MinIO bucket raw documents are uploaded to.
const RawBucket = "raw-documents"

// ErrModeUnsupported is returned for ingestion modes other than "full" or "failed".
var ErrModeUnsupported = errors.New("only modes \"full\" and \"failed\" are supported")

// ErrSourceBusy is returned when a job for the same source is already running.
var ErrSourceBusy = errors.New("an ingestion job is already running for this source")

// Runner executes ingestion jobs in background goroutines.
type Runner struct {
	store    *store.Store
	producer *kafka.Producer
	factory  *connectors.Factory
	minio    *minio.Client

	mu      sync.Mutex
	running map[string]bool // source dedup key -> running
}

// NewRunner creates a Runner.
func NewRunner(st *store.Store, producer *kafka.Producer, factory *connectors.Factory, minioClient *minio.Client) *Runner {
	return &Runner{
		store:    st,
		producer: producer,
		factory:  factory,
		minio:    minioClient,
		running:  map[string]bool{},
	}
}

// Trigger validates the request and starts the job in a background goroutine.
// sourceKey identifies the source for duplicate-run prevention (typically the
// data_sources id, or an inline-config hash).
func (r *Runner) Trigger(ctx context.Context, job *models.IngestionJob, sourceType string, sourceConfig map[string]any, sourceKey, mode string, filter map[string]any) error {
	if mode == "" {
		mode = "full"
	}
	if mode != "full" && mode != "failed" {
		return ErrModeUnsupported
	}

	r.mu.Lock()
	if r.running[sourceKey] {
		r.mu.Unlock()
		return ErrSourceBusy
	}
	r.running[sourceKey] = true
	r.mu.Unlock()

	go r.run(context.Background(), job, sourceType, sourceConfig, sourceKey, mode, filter)
	return nil
}

func (r *Runner) run(ctx context.Context, job *models.IngestionJob, sourceType string, sourceConfig map[string]any, sourceKey, mode string, filter map[string]any) {
	defer func() {
		r.mu.Lock()
		delete(r.running, sourceKey)
		r.mu.Unlock()
	}()
	log.Printf("job %s: starting (%s, source=%s)", job.ID, sourceType, sourceKey)

	// Pipeline resolution priority:
	//   1. job-time pipeline snapshot (taken at crawl creation)
	//   2. data_sources.pipeline_id (instance override, stored in source_config snapshot)
	//   3. source_type_pipelines (type default binding)
	//   4. tenant default ingestion pipeline
	// If none found, workers fall back to their own default.
	var pipelineName string
	var pipelineSnapshot map[string]any
	resolution := ""
	if len(job.PipelineSnapshot) > 0 {
		_ = json.Unmarshal(job.PipelineSnapshot, &pipelineSnapshot)
		if n, _ := pipelineSnapshot["pipeline_name"].(string); n != "" {
			pipelineName = n
		} else {
			pipelineName = "snapshot"
		}
		resolution = "snapshot=" + pipelineName
	}
	if pipelineName == "" {
		if idStr, _ := sourceConfig["pipeline_id"].(string); idStr != "" {
			if id, err := uuid.Parse(idStr); err == nil {
				if name, err := r.store.GetPipelineNameByID(ctx, id); err != nil {
					log.Printf("job %s: instance pipeline lookup failed: %v", job.ID, err)
				} else if name != "" {
					pipelineName = name
					resolution = "instance=" + name
				}
			}
		}
	}
	if pipelineName == "" {
		if bound, err := r.store.GetTypeBinding(ctx, job.TenantID, sourceType); err != nil {
			log.Printf("job %s: type-binding lookup failed, falling back to tenant default: %v", job.ID, err)
		} else if bound != "" {
			pipelineName = bound
			resolution = "type-binding=" + bound
		}
	}
	if pipelineName == "" {
		if def, err := r.store.GetDefaultIngestionPipeline(ctx, job.TenantID); err != nil {
			log.Printf("job %s: default ingestion pipeline lookup failed: %v", job.ID, err)
		} else if def != "" {
			pipelineName = def
			resolution = "tenant-default=" + def
		}
	}
	if resolution == "" {
		resolution = "none"
	}
	log.Printf("job %s: pipeline resolved: %s", job.ID, resolution)

	conn, err := r.factory.Create(sourceType)
	if err != nil {
		r.failJob(job.ID, err)
		return
	}
	defer conn.Close()

	if err := conn.Connect(ctx, sourceConfig); err != nil {
		r.failJob(job.ID, fmt.Errorf("connect: %w", err))
		return
	}

	if err := r.ensureBucket(ctx); err != nil {
		r.failJob(job.ID, fmt.Errorf("minio bucket: %w", err))
		return
	}

	var docCh <-chan *models.RawDocument
	var errCh <-chan error
	var totalDocs int

	if mode == "failed" {
		limit := filterLimit(filter)
		refs, ferr := r.store.ListFailedDocumentsBySource(ctx, job.TenantID, sourceType, limit)
		if ferr != nil {
			r.failJob(job.ID, fmt.Errorf("failed docs lookup: %w", ferr))
			return
		}
		totalDocs = len(refs)
		docCh, errCh = r.fetchByRefs(ctx, conn, refs)
	} else if refs := filterRefs(filter); len(refs) > 0 {
		// Live incremental update: crawl only the explicitly requested refs.
		// No discovery phase — each ref is fetched directly via FetchByRef.
		totalDocs = len(refs)
		docCh, errCh = r.fetchByRefs(ctx, conn, refs)
	} else {
		refs, derr := conn.ListDiscover(ctx, filter)
		if derr != nil {
			r.failJob(job.ID, fmt.Errorf("discover: %w", derr))
			return
		}
		totalDocs = len(refs)
		docCh, errCh = conn.FetchAll(ctx, filter)
	}

	if err := r.store.SetJobRunning(ctx, job.ID, totalDocs); err != nil {
		log.Printf("job %s: failed to mark running: %v", job.ID, err)
	}

	delivered := 0
	failed := 0

	for docCh != nil || errCh != nil {
		select {
		case doc, ok := <-docCh:
			if !ok {
				docCh = nil
				continue
			}
			if err := r.processDocument(ctx, job, doc, pipelineName, pipelineSnapshot); err != nil {
				log.Printf("job %s: %v", job.ID, err)
				if aerr := r.store.AppendJobError(ctx, job.ID, "", "publish", err.Error()); aerr != nil {
					log.Printf("job %s: failed to append error: %v", job.ID, aerr)
				}
				failed++
				continue
			}
			delivered++
			if delivered%50 == 0 {
				log.Printf("job %s: delivered %d documents", job.ID, delivered)
			}
		case err, ok := <-errCh:
			if !ok {
				errCh = nil
				continue
			}
			log.Printf("job %s: document fetch error: %v", job.ID, err)
			if aerr := r.store.AppendJobError(ctx, job.ID, "", "fetch", err.Error()); aerr != nil {
				log.Printf("job %s: failed to append error: %v", job.ID, aerr)
			}
			failed++
		}
	}

	total := delivered + failed
	if err := r.store.FinalizeJobTotal(ctx, job.ID, total); err != nil {
		log.Printf("job %s: failed to finalize total: %v", job.ID, err)
	}
	log.Printf("job %s: crawl done, delivered=%d failed=%d total=%d (completion is signalled by the indexer)", job.ID, delivered, failed, total)
}

// processDocument uploads one raw document to MinIO and publishes its
// envelope to raw.documents. pipelineName is optional: when non-empty it is
// included in the payload so workers use that pipeline instead of the
// tenant default. pipelineSnapshot is the job-time config snapshot.
func (r *Runner) processDocument(ctx context.Context, job *models.IngestionJob, doc *models.RawDocument, pipelineName string, pipelineSnapshot map[string]any) error {
	ref := doc.SourceRef

	// Deterministic doc id: re-crawling the same file yields the same id,
	// making re-ingestion idempotent downstream.
	docID := uuid.NewSHA1(uuid.NameSpaceURL, []byte(sourceTypeOf(job)+":"+ref.Ref))

	aclTag, _ := ref.Metadata["acl_tag"].(string)
	lastModified, _ := ref.Metadata["last_modified"].(string)

	key := fmt.Sprintf("%s/%s/%s", job.TenantID, docID, path.Base(ref.Ref))
	contentRef := fmt.Sprintf("s3://%s/%s", RawBucket, key)

	_, err := r.minio.PutObject(ctx, RawBucket, key, bytes.NewReader(doc.Content), int64(len(doc.Content)),
		minio.PutObjectOptions{ContentType: ref.ContentType})
	if err != nil {
		return fmt.Errorf("doc %s: minio upload: %w", ref.Ref, err)
	}

	sizeBytes := int64(len(doc.Content))
	if sizeBytes == 0 {
		sizeBytes = ref.SizeBytes
	}

	envelope := map[string]any{
		"event_id":         uuid.NewString(),
		"event_type":       "document_ingested",
		"ingestion_job_id": job.ID.String(),
		"timestamp":        time.Now().UTC().Format(time.RFC3339),
		"payload": map[string]any{
			"doc_id":       docID.String(),
			"tenant_id":    job.TenantID.String(),
			"source_type":  sourceTypeOf(job),
			"source_ref":   ref.Ref,
			"content_type": ref.ContentType,
			"title":        ref.Name,
			"language":     "en",
			"content_ref":  contentRef,
			"size_bytes":   sizeBytes,
			"metadata": mergeMaps(ref.Metadata, map[string]any{
				"acl_tags":       []string{aclTag},
				"classification": "internal",
				"title":          ref.Name,
				"source_type":    sourceTypeOf(job),
				"source_ref":     ref.Ref,
				"content_type":   ref.ContentType,
				"size_bytes":     sizeBytes,
				"modified_at":    lastModified,
			}),
			"acl": map[string]any{
				"groups": []string{aclTag},
				"users":  []string{},
			},
		},
	}

	if pipelineName != "" {
		envelope["payload"].(map[string]any)["pipeline_name"] = pipelineName
	}
	if pipelineSnapshot != nil {
		envelope["payload"].(map[string]any)["pipeline_snapshot"] = pipelineSnapshot
	}

	if err := r.producer.PublishRawDocument(ctx, envelope); err != nil {
		return fmt.Errorf("doc %s: kafka publish: %w", ref.Ref, err)
	}
	return nil
}

func (r *Runner) failJob(jobID uuid.UUID, cause error) {
	log.Printf("job %s: failed: %v", jobID, cause)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := r.store.FailJob(ctx, jobID, cause); err != nil {
		log.Printf("job %s: failed to mark failed: %v", jobID, err)
	}
}

func (r *Runner) ensureBucket(ctx context.Context) error {
	exists, err := r.minio.BucketExists(ctx, RawBucket)
	if err != nil {
		return err
	}
	if exists {
		return nil
	}
	return r.minio.MakeBucket(ctx, RawBucket, minio.MakeBucketOptions{})
}

func sourceTypeOf(job *models.IngestionJob) string {
	return job.SourceType
}

// fetchByRefs fetches specific documents by their source_ref. Used by both
// "failed" mode (re-crawl failed docs from DB) and live incremental updates
// (re-crawl files specified via filter["refs"]).
func (r *Runner) fetchByRefs(ctx context.Context, conn connectors.Connector, refs []string) (<-chan *models.RawDocument, <-chan error) {
	docCh := make(chan *models.RawDocument, 4)
	errCh := make(chan error, 128)

	go func() {
		defer close(docCh)
		defer close(errCh)

		for _, ref := range refs {
			if ctx.Err() != nil {
				errCh <- ctx.Err()
				return
			}
			doc, err := conn.FetchByRef(ctx, ref)
			if err != nil {
				select {
				case errCh <- fmt.Errorf("fetch %s: %w", ref, err):
				default:
					log.Printf("failed-crawl: error channel full, dropping error for %s: %v", ref, err)
				}
				continue
			}
			select {
			case docCh <- doc:
			case <-ctx.Done():
				errCh <- ctx.Err()
				return
			}
		}
	}()

	return docCh, errCh
}

func filterLimit(filter map[string]any) int {
	switch v := filter["limit"].(type) {
	case float64:
		return int(v)
	case int:
		return v
	case int64:
		return int(v)
	case string:
		var n int
		fmt.Sscanf(v, "%d", &n)
		return n
	}
	return 0
}

func filterRefs(filter map[string]any) []string {
	raw, ok := filter["refs"]
	if !ok || raw == nil {
		return nil
	}
	arr, ok := raw.([]any)
	if !ok {
		return nil
	}
	var refs []string
	for _, v := range arr {
		if s, ok := v.(string); ok && s != "" {
			refs = append(refs, s)
		}
	}
	return refs
}

// ResolvePipelineSnapshot resolves the effective ingestion pipeline config for a
// source using the same priority as the runner: instance pipeline_id, then
// source-type binding, then tenant default. It returns nil when no pipeline is
// found (workers will fall back to their own defaults).
func ResolvePipelineSnapshot(ctx context.Context, st *store.Store, tenantID uuid.UUID, sourceType string, sourceConfig map[string]any) json.RawMessage {
	var cfg json.RawMessage
	var name string
	if idStr, _ := sourceConfig["pipeline_id"].(string); idStr != "" {
		if id, err := uuid.Parse(idStr); err == nil {
			cfg, _ = st.GetPipelineConfigByID(ctx, id)
			if cfg != nil {
				if n, _ := st.GetPipelineNameByID(ctx, id); n != "" {
					name = n
				}
			}
		}
	}
	if cfg == nil && sourceType != "" {
		if bound, err := st.GetTypeBinding(ctx, tenantID, sourceType); err == nil && bound != "" {
			cfg, _ = st.GetPipelineConfigByName(ctx, tenantID, bound)
			if cfg != nil {
				name = bound
			}
		}
	}
	if cfg == nil {
		if def, err := st.GetDefaultIngestionPipeline(ctx, tenantID); err == nil && def != "" {
			cfg, _ = st.GetPipelineConfigByName(ctx, tenantID, def)
			if cfg != nil {
				name = def
			}
		}
	}
	if cfg == nil {
		return nil
	}
	var m map[string]any
	_ = json.Unmarshal(cfg, &m)
	if m == nil {
		m = map[string]any{}
	}
	if name != "" {
		m["pipeline_name"] = name
	}
	out, _ := json.Marshal(m)
	return out
}

// SourceConfigSnapshot builds the source_config snapshot stored on the job:
// the source config plus identifying fields used for dedup and deletion checks.
func SourceConfigSnapshot(sourceID, name string, pipelineID *uuid.UUID, config json.RawMessage) json.RawMessage {
	m := map[string]any{}
	if len(config) > 0 {
		_ = json.Unmarshal(config, &m)
	}
	if sourceID != "" {
		m["source_id"] = sourceID
	}
	if name != "" {
		m["source_name"] = name
	}
	if pipelineID != nil {
		m["pipeline_id"] = pipelineID.String()
	}
	out, _ := json.Marshal(m)
	return out
}

// mergeMaps returns a new map containing all keys from base, overwritten by
// those from override. It allows connector-specific metadata (e.g. url, href,
// collection) to flow through while keeping standard fields consistent.
func mergeMaps(base, override map[string]any) map[string]any {
	out := make(map[string]any, len(base)+len(override))
	for k, v := range base {
		out[k] = v
	}
	for k, v := range override {
		out[k] = v
	}
	return out
}
