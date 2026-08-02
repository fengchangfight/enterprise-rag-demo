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

// ErrModeUnsupported is returned for ingestion modes other than "full".
var ErrModeUnsupported = errors.New("only mode \"full\" is supported")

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
	if mode != "full" {
		return ErrModeUnsupported
	}

	r.mu.Lock()
	if r.running[sourceKey] {
		r.mu.Unlock()
		return ErrSourceBusy
	}
	r.running[sourceKey] = true
	r.mu.Unlock()

	go r.run(context.Background(), job, sourceType, sourceConfig, sourceKey, filter)
	return nil
}

func (r *Runner) run(ctx context.Context, job *models.IngestionJob, sourceType string, sourceConfig map[string]any, sourceKey string, filter map[string]any) {
	defer func() {
		r.mu.Lock()
		delete(r.running, sourceKey)
		r.mu.Unlock()
	}()
	log.Printf("job %s: starting (%s, source=%s)", job.ID, sourceType, sourceKey)

	// Pipeline resolution priority: ① instance override from the source
	// config, ② source-type binding from source_type_pipelines, ③ no
	// pipeline_name (workers fall back to the tenant's default pipeline).
	pipelineName, _ := sourceConfig["pipeline_name"].(string)
	resolution := ""
	if pipelineName != "" {
		resolution = "instance=" + pipelineName
	} else if bound, err := r.store.GetTypeBinding(ctx, job.TenantID, sourceType); err != nil {
		log.Printf("job %s: type-binding lookup failed, falling back to tenant default: %v", job.ID, err)
	} else if bound != "" {
		pipelineName = bound
		resolution = "type-binding=" + bound
	}
	if resolution == "" {
		resolution = "tenant-default"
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

	refs, err := conn.ListDiscover(ctx, filter)
	if err != nil {
		r.failJob(job.ID, fmt.Errorf("discover: %w", err))
		return
	}
	if err := r.store.SetJobRunning(ctx, job.ID, len(refs)); err != nil {
		log.Printf("job %s: failed to mark running: %v", job.ID, err)
	}

	docCh, errCh := conn.FetchAll(ctx, filter)
	delivered := 0
	failed := 0

	for docCh != nil || errCh != nil {
		select {
		case doc, ok := <-docCh:
			if !ok {
				docCh = nil
				continue
			}
			if err := r.processDocument(ctx, job, doc, pipelineName); err != nil {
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
// tenant default.
func (r *Runner) processDocument(ctx context.Context, job *models.IngestionJob, doc *models.RawDocument, pipelineName string) error {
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
			"metadata": map[string]any{
				"acl_tags":       []string{aclTag},
				"classification": "internal",
				"title":          ref.Name,
				"source_type":    sourceTypeOf(job),
				"source_ref":     ref.Ref,
				"content_type":   ref.ContentType,
				"size_bytes":     sizeBytes,
				"modified_at":    lastModified,
			},
			"acl": map[string]any{
				"groups": []string{aclTag},
				"users":  []string{},
			},
		},
	}

	if pipelineName != "" {
		envelope["payload"].(map[string]any)["pipeline_name"] = pipelineName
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

// SourceConfigSnapshot builds the source_config snapshot stored on the job:
// the source config plus identifying fields used for dedup and deletion checks.
func SourceConfigSnapshot(sourceID, name string, config json.RawMessage) json.RawMessage {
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
	out, _ := json.Marshal(m)
	return out
}
