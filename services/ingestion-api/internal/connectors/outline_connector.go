package connectors

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"strings"
	"time"

	"github.com/ragpipeline/ingestion-api/internal/models"
)

// OutlineConnector crawls Outline wiki pages via the REST API.
type OutlineConnector struct {
	apiBaseURL  string // internal URL for API calls (e.g. http://outline:3003)
	publicURL   string // browser-facing URL for citations (e.g. http://localhost:6030)
	token       string
	client      *http.Client

	// collectionID -> acl tag
	collections map[string]string
	// collectionID -> collection name (for logging)
	collectionNames map[string]string
}

// NewOutlineConnector creates a new Outline wiki connector.
func NewOutlineConnector() *OutlineConnector {
	return &OutlineConnector{
		client: &http.Client{Timeout: 60 * time.Second},
	}
}

func (c *OutlineConnector) Name() string       { return "Outline Wiki Connector" }
func (c *OutlineConnector) SourceType() string { return "outline" }

// Connect reads the source config:
//
//	{api_base_url, public_url, api_token, collections: {"Engineering": "engineering", ...}}
//
// If api_base_url/public_url are omitted, sensible Docker defaults are used.
// If collections is omitted, all collections visible to the token are crawled
// and the collection name (lowercased) is used as the ACL tag.
func (c *OutlineConnector) Connect(ctx context.Context, config map[string]any) error {
	apiURL, _ := config["api_base_url"].(string)
	if apiURL == "" {
		apiURL = "http://outline:3003"
	}
	publicURL, _ := config["public_url"].(string)
	if publicURL == "" {
		publicURL = "http://localhost:6030"
	}
	token, _ := config["api_token"].(string)
	if token == "" {
		return fmt.Errorf("outline config missing api_token")
	}

	c.apiBaseURL = strings.TrimRight(apiURL, "/")
	c.publicURL = strings.TrimRight(publicURL, "/")
	c.token = token

	// Build collection -> acl tag mapping.
	configured := map[string]string{}
	if raw, ok := config["collections"].(map[string]any); ok {
		for k, v := range raw {
			if tag, ok := v.(string); ok {
				configured[k] = tag
			}
		}
	}

	cols, err := c.listCollections(ctx)
	if err != nil {
		return fmt.Errorf("list collections: %w", err)
	}

	c.collections = make(map[string]string, len(cols))
	c.collectionNames = make(map[string]string, len(cols))
	for _, col := range cols {
		c.collectionNames[col.ID] = col.Name
		if tag, ok := configured[col.Name]; ok {
			c.collections[col.ID] = tag
		} else if tag, ok := configured[col.ID]; ok {
			c.collections[col.ID] = tag
		} else if len(configured) == 0 {
			// No explicit mapping: derive ACL tag from collection name.
			c.collections[col.ID] = strings.ToLower(col.Name)
		}
	}

	log.Printf("outline connector configured: api=%s public=%s collections=%d", c.apiBaseURL, c.publicURL, len(c.collections))
	return nil
}

// outlineCollection is a minimal representation of collections.list response.
type outlineCollection struct {
	ID   string `json:"id"`
	Name string `json:"name"`
}

// outlineDocument is a minimal representation of documents.list/info response.
type outlineDocument struct {
	ID           string `json:"id"`
	URL          string `json:"url"`
	URLID        string `json:"urlId"`
	Title        string `json:"title"`
	Text         string `json:"text"`
	CollectionID string `json:"collectionId"`
	UpdatedAt    string `json:"updatedAt"`
}

// outlineListResponse is the common pagination wrapper.
type outlineListResponse struct {
	Pagination struct {
		Limit    int    `json:"limit"`
		Offset   int    `json:"offset"`
		NextPath string `json:"nextPath"`
		Total    int    `json:"total"`
	} `json:"pagination"`
	Data json.RawMessage `json:"data"`
}

func (c *OutlineConnector) apiURL(path string) string {
	return c.apiBaseURL + "/api" + path
}

func (c *OutlineConnector) apiRequest(ctx context.Context, method, path string, body, out any) error {
	var bodyReader io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return err
		}
		bodyReader = bytes.NewReader(b)
	}

	req, err := http.NewRequestWithContext(ctx, method, c.apiURL(path), bodyReader)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")

	resp, err := c.client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()

	respBody, err := io.ReadAll(io.LimitReader(resp.Body, 16<<20))
	if err != nil {
		return err
	}
	if resp.StatusCode >= 400 {
		return fmt.Errorf("outline %s %s: status %d: %s", method, path, resp.StatusCode, strings.TrimSpace(string(respBody)))
	}
	if out != nil {
		if err := json.Unmarshal(respBody, out); err != nil {
			return fmt.Errorf("decoding outline response for %s: %w", path, err)
		}
	}
	return nil
}

func (c *OutlineConnector) listCollections(ctx context.Context) ([]outlineCollection, error) {
	var resp outlineListResponse
	if err := c.apiRequest(ctx, http.MethodPost, "/collections.list", map[string]any{}, &resp); err != nil {
		return nil, err
	}
	var cols []outlineCollection
	if err := json.Unmarshal(resp.Data, &cols); err != nil {
		return nil, err
	}
	return cols, nil
}

// listCollectionDocuments returns all documents under a collection, paginated.
func (c *OutlineConnector) listCollectionDocuments(ctx context.Context, collectionID string) ([]outlineDocument, error) {
	const pageSize = 100
	var docs []outlineDocument
	offset := 0
	for {
		var resp outlineListResponse
		body := map[string]any{
			"collectionId": collectionID,
			"limit":        pageSize,
			"offset":       offset,
		}
		if err := c.apiRequest(ctx, http.MethodPost, "/documents.list", body, &resp); err != nil {
			return nil, err
		}
		var page []outlineDocument
		if err := json.Unmarshal(resp.Data, &page); err != nil {
			return nil, err
		}
		docs = append(docs, page...)
		if resp.Pagination.NextPath == "" || len(page) < pageSize {
			break
		}
		offset += pageSize
	}
	return docs, nil
}

// ListDiscover enumerates pages from the configured collections.
// Supported filters: filter["collection_id"] (crawl only that collection),
// filter["limit"] (cap total documents returned).
func (c *OutlineConnector) ListDiscover(ctx context.Context, filter map[string]any) ([]models.SourceRef, error) {
	if c.apiBaseURL == "" {
		return nil, fmt.Errorf("not connected")
	}

	limit := filterLimit(filter)

	collectionIDs := make([]string, 0, len(c.collections))
	if cid, ok := filter["collection_id"].(string); ok && cid != "" {
		if _, ok := c.collections[cid]; !ok {
			return nil, fmt.Errorf("unknown collection %q", cid)
		}
		collectionIDs = append(collectionIDs, cid)
	} else {
		for cid := range c.collections {
			collectionIDs = append(collectionIDs, cid)
		}
	}

	var refs []models.SourceRef
	for _, cid := range collectionIDs {
		docs, err := c.listCollectionDocuments(ctx, cid)
		if err != nil {
			return nil, fmt.Errorf("list documents for collection %s: %w", cid, err)
		}
		aclTag := c.collections[cid]
		for _, d := range docs {
			refs = append(refs, models.SourceRef{
				Ref:         d.ID,
				Name:        d.Title,
				ContentType: "text/markdown",
				ModifiedAt:  parseOutlineTime(d.UpdatedAt),
				Metadata: map[string]any{
					"acl_tag":       aclTag,
					"collection_id": cid,
					"collection":    c.collectionNames[cid],
					"url":           c.publicURL + d.URL,
					"updated_at":    d.UpdatedAt,
				},
			})
			if limit > 0 && len(refs) >= limit {
				refs = refs[:limit]
				return refs, nil
			}
		}
	}
	return refs, nil
}

// Fetch retrieves a document by SourceRef.
func (c *OutlineConnector) Fetch(ctx context.Context, ref models.SourceRef) (*models.RawDocument, error) {
	if c.apiBaseURL == "" {
		return nil, fmt.Errorf("not connected")
	}
	doc, err := c.getDocument(ctx, ref.Ref)
	if err != nil {
		return nil, err
	}
	return c.rawFromDoc(doc, ref.Metadata), nil
}

// FetchByRef retrieves a document by its source ref (document ID).
func (c *OutlineConnector) FetchByRef(ctx context.Context, ref string) (*models.RawDocument, error) {
	if c.apiBaseURL == "" {
		return nil, fmt.Errorf("not connected")
	}
	doc, err := c.getDocument(ctx, ref)
	if err != nil {
		return nil, err
	}
	aclTag := ""
	if c.collections[doc.CollectionID] != "" {
		aclTag = c.collections[doc.CollectionID]
	}
	meta := map[string]any{
		"acl_tag":       aclTag,
		"collection_id": doc.CollectionID,
		"collection":    c.collectionNames[doc.CollectionID],
		"url":           c.publicURL + doc.URL,
		"updated_at":    doc.UpdatedAt,
	}
	return c.rawFromDoc(doc, meta), nil
}

func (c *OutlineConnector) getDocument(ctx context.Context, id string) (*outlineDocument, error) {
	var wrapper struct {
		Data outlineDocument `json:"data"`
	}
	if err := c.apiRequest(ctx, http.MethodPost, "/documents.info", map[string]any{"id": id}, &wrapper); err != nil {
		return nil, err
	}
	return &wrapper.Data, nil
}

func (c *OutlineConnector) rawFromDoc(doc *outlineDocument, meta map[string]any) *models.RawDocument {
	return &models.RawDocument{
		SourceRef: models.SourceRef{
			Ref:         doc.ID,
			Name:        doc.Title,
			ContentType: "text/markdown",
			ModifiedAt:  parseOutlineTime(doc.UpdatedAt),
			Metadata:    meta,
		},
		Content: []byte(doc.Text),
	}
}

// FetchAll streams all documents matching the filter.
func (c *OutlineConnector) FetchAll(ctx context.Context, filter map[string]any) (<-chan *models.RawDocument, <-chan error) {
	docCh := make(chan *models.RawDocument, 4)
	errCh := make(chan error, 128)

	go func() {
		defer close(docCh)
		defer close(errCh)

		refs, err := c.ListDiscover(ctx, filter)
		if err != nil {
			errCh <- err
			return
		}

		for _, ref := range refs {
			if ctx.Err() != nil {
				errCh <- ctx.Err()
				return
			}
			doc, err := c.Fetch(ctx, ref)
			if err != nil {
				select {
				case errCh <- fmt.Errorf("fetch %s: %w", ref.Ref, err):
				default:
					log.Printf("outline: error channel full, dropping error for %s: %v", ref.Ref, err)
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

// Close releases resources.
func (c *OutlineConnector) Close() error {
	return nil
}

func parseOutlineTime(s string) time.Time {
	if s == "" {
		return time.Time{}
	}
	if t, err := time.Parse(time.RFC3339, s); err == nil {
		return t
	}
	return time.Time{}
}
