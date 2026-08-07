package handlers

import (
	"context"
	"encoding/json"
	"log"
	"net/http"
	"sync"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"github.com/ragpipeline/ingestion-api/internal/jobs"
)

// ── Outline webhook ────────────────────────────────────────────────────────
// Outline can POST to /api/v1/webhooks/outline?tenant_id=...&source_id=...
// on document create / update / delete events.
//
// Expected payload:
//
//	{"model":"documents", "id":"<doc-uuid>", "event":"documents.create"}
//
// Incoming create/update events are batched per source with a 5-second window:
// rapid edits to the same wiki page produce a single incremental crawl job.
// Deletes are processed immediately.

const batchWindow = 5 * time.Second

type outlineWebhookPayload struct {
	Model string `json:"model"`
	ID    string `json:"id"`
	Event string `json:"event"`
}

// webhookBatcher accumulates document refs per source and flushes them as a
// single incremental crawl job after batchWindow of inactivity.
type webhookBatcher struct {
	mu      sync.Mutex
	batches map[string]*refBatch // key = "tenant_id:source_id"
}

type refBatch struct {
	tenantID     uuid.UUID
	sourceID     uuid.UUID
	sourceConfig map[string]any
	refs         map[string]bool
	timer        *time.Timer
	handler      *Handler
}

var batcher = &webhookBatcher{batches: make(map[string]*refBatch)}

func (b *webhookBatcher) enqueue(tenantID, sourceID uuid.UUID, sourceConfig map[string]any, ref string, h *Handler) {
	b.mu.Lock()
	defer b.mu.Unlock()

	key := tenantID.String() + ":" + sourceID.String()
	batch, ok := b.batches[key]
	if !ok {
		batch = &refBatch{
			tenantID:     tenantID,
			sourceID:     sourceID,
			sourceConfig: sourceConfig,
			refs:         make(map[string]bool),
			handler:      h,
		}
		b.batches[key] = batch
	}

	// Dedup: if the ref is already queued, reset the timer but don't duplicate.
	batch.refs[ref] = true

	// Reset the debounce timer on every event.
	if batch.timer != nil {
		batch.timer.Stop()
	}
	batch.timer = time.AfterFunc(batchWindow, func() { batch.flush(key) })

	log.Printf("webhook: batched ref=%s for source %s (%d pending)", ref, sourceID, len(batch.refs))
}

func (batch *refBatch) flush(key string) {
	batcher.mu.Lock()
	delete(batcher.batches, key)
	batcher.mu.Unlock()

	refs := make([]string, 0, len(batch.refs))
	for r := range batch.refs {
		refs = append(refs, r)
	}

	ctx, cancel := contextWithTimeout(30 * time.Second)
	defer cancel()

	sourceConfigJSON, _ := json.Marshal(batch.sourceConfig)
	pipelineSnapshot := jobs.ResolvePipelineSnapshot(ctx, batch.handler.store, batch.tenantID, "outline", batch.sourceConfig)
	job, err := batch.handler.store.CreateJob(ctx, batch.tenantID, "outline", sourceConfigJSON, pipelineSnapshot, "webhook")
	if err != nil {
		log.Printf("webhook batch: create job failed: %v", err)
		return
	}

	filter := map[string]any{"refs": toStringAny(refs)}
	if err := batch.handler.runner.Trigger(ctx, job, "outline", batch.sourceConfig,
		"source:"+batch.sourceID.String(), "", filter); err != nil {
		_ = batch.handler.store.FailJob(ctx, job.ID, err)
		log.Printf("webhook batch: trigger failed: %v", err)
		return
	}

	log.Printf("webhook batch: flushed %d refs → job %s", len(refs), job.ID)
}

// HandleOutlineWebhook receives webhook events from an Outline Wiki instance.
func (h *Handler) HandleOutlineWebhook(c *gin.Context) {
	tenantID, err := uuid.Parse(c.Query("tenant_id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "missing or invalid tenant_id"})
		return
	}
	sourceID, err := uuid.Parse(c.Query("source_id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "missing or invalid source_id"})
		return
	}

	var p outlineWebhookPayload
	if err := c.ShouldBindJSON(&p); err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid webhook payload"})
		return
	}
	if p.Model != "documents" {
		c.JSON(http.StatusOK, gin.H{"status": "ignored", "model": p.Model})
		return
	}
	if p.ID == "" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "missing document id"})
		return
	}

	ctx := c.Request.Context()

	ds, err := h.store.GetDataSource(ctx, sourceID)
	if err != nil {
		c.JSON(http.StatusNotFound, gin.H{"error": "data source not found"})
		return
	}
	if ds.TenantID != tenantID || ds.SourceType != "outline" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "source mismatch"})
		return
	}

	var sourceConfig map[string]any
	if ds.Config != nil {
		json.Unmarshal(ds.Config, &sourceConfig)
	}
	if sourceConfig == nil {
		sourceConfig = map[string]any{}
	}

	switch p.Event {
	case "documents.create", "documents.update":
		// Batch create/update events: rapid edits to the same wiki produce one job.
		batcher.enqueue(tenantID, sourceID, sourceConfig, p.ID, h)
		c.JSON(http.StatusAccepted, gin.H{"status": "batched", "ref": p.ID})

	case "documents.delete":
		// Deletes are processed immediately — no benefit to batching.
		doc, err := h.store.FindDocumentByRef(ctx, tenantID, p.ID)
		if err != nil {
			log.Printf("webhook outline: delete ref=%s → not found, skipping", p.ID)
			c.JSON(http.StatusOK, gin.H{"status": "already_deleted"})
			return
		}
		h.deleteFromQdrant(tenantID, doc.ID)
		if err := h.store.DeleteDocument(ctx, doc.ID); err != nil {
			log.Printf("webhook outline: delete doc %s failed: %v", doc.ID, err)
			c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
			return
		}
		log.Printf("webhook outline: delete doc=%s ref=%s", doc.ID, p.ID)
		c.JSON(http.StatusOK, gin.H{"status": "deleted", "document_id": doc.ID})

	default:
		c.JSON(http.StatusOK, gin.H{"status": "ignored", "event": p.Event})
	}
}

func toStringAny(ss []string) []any {
	out := make([]any, len(ss))
	for i, s := range ss {
		out[i] = s
	}
	return out
}

func contextWithTimeout(d time.Duration) (context.Context, func()) {
	return context.WithTimeout(context.Background(), d)
}
