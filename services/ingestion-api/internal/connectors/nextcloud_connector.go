package connectors

import (
	"context"
	"encoding/xml"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"path"
	"strings"
	"time"

	"github.com/ragpipeline/ingestion-api/internal/models"
)

var defaultNextcloudFolders = map[string]string{
	"Engineering": "engineering",
	"Legal":       "legal",
}

// NextcloudConnector crawls Nextcloud folders over WebDAV (PROPFIND + GET).
type NextcloudConnector struct {
	baseURL  string // e.g. http://nextcloud:80
	username string
	password string
	folders  map[string]string // relative path -> acl tag
	client   *http.Client
}

// NewNextcloudConnector creates a new Nextcloud WebDAV connector.
func NewNextcloudConnector() *NextcloudConnector {
	return &NextcloudConnector{
		client: &http.Client{Timeout: 120 * time.Second},
	}
}

func (c *NextcloudConnector) Name() string       { return "Nextcloud WebDAV Connector" }
func (c *NextcloudConnector) SourceType() string { return "nextcloud" }

// Connect reads the source config:
//
//	{base_url, username, password, folders: {"Engineering":"engineering", ...}}
//
// folders keys are paths relative to the user's DAV root; values are the ACL
// tag every document under that path inherits.
func (c *NextcloudConnector) Connect(ctx context.Context, config map[string]any) error {
	baseURL, _ := config["base_url"].(string)
	if baseURL == "" {
		baseURL = "http://nextcloud:80"
	}
	username, _ := config["username"].(string)
	if username == "" {
		username = "admin"
	}
	password, _ := config["password"].(string)
	if password == "" {
		return fmt.Errorf("nextcloud config missing password")
	}

	folders := map[string]string{}
	if raw, ok := config["folders"].(map[string]any); ok {
		for k, v := range raw {
			if tag, ok := v.(string); ok {
				folders[strings.Trim(k, "/")] = tag
			}
		}
	}
	if len(folders) == 0 {
		folders = defaultNextcloudFolders
	}

	c.baseURL = strings.TrimRight(baseURL, "/")
	c.username = username
	c.password = password
	c.folders = folders
	log.Printf("nextcloud connector configured: %s user=%s folders=%d", c.baseURL, c.username, len(c.folders))
	return nil
}

func (c *NextcloudConnector) davRoot() string {
	return fmt.Sprintf("%s/remote.php/dav/files/%s", c.baseURL, url.PathEscape(c.username))
}

// remoteFile is one file discovered during the WebDAV walk.
type remoteFile struct {
	href         string // absolute DAV href (percent-encoded), e.g. /remote.php/dav/files/admin/Engineering/a.pdf
	rel          string // path relative to the DAV root, e.g. Engineering/dataset/a.pdf
	aclTag       string
	size         int64
	contentType  string
	lastModified string
}

// DAV multistatus structures. Tags are matched by local name only — Go's
// encoding/xml does not resolve namespace prefixes in struct tags, and
// Nextcloud prefixes DAV: elements with "d:".
type multistatus struct {
	Responses []davResponse `xml:"response"`
}

type davResponse struct {
	Href      string        `xml:"href"`
	PropStats []davPropStat `xml:"propstat"`
}

type davPropStat struct {
	Prop davProp `xml:"prop"`
}

type davProp struct {
	ContentLength int64  `xml:"getcontentlength"`
	ContentType   string `xml:"getcontenttype"`
	LastModified  string `xml:"getlastmodified"`
	ResourceType  struct {
		Collection *struct{} `xml:"collection"`
	} `xml:"resourcetype"`
}

// walk recursively lists files under folderURL (rel = path relative to the
// DAV root of the folder itself). When limit > 0 it stops early once enough
// files have been collected (used by cheap connection tests).
func (c *NextcloudConnector) walk(ctx context.Context, folderURL, rel, aclTag string, limit int, out *[]remoteFile) error {
	if limit > 0 && len(*out) >= limit {
		return nil
	}
	req, err := http.NewRequestWithContext(ctx, "PROPFIND", folderURL, nil)
	if err != nil {
		return err
	}
	req.Header.Set("Depth", "1")
	req.Header.Set("OCS-APIRequest", "true")
	req.SetBasicAuth(c.username, c.password)

	resp, err := c.client.Do(req)
	if err != nil {
		return fmt.Errorf("propfind %s: %w", rel, err)
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
		return fmt.Errorf("propfind %s: status %d: %s", rel, resp.StatusCode, strings.TrimSpace(string(body)))
	}

	var ms multistatus
	if err := xml.NewDecoder(resp.Body).Decode(&ms); err != nil {
		return fmt.Errorf("parsing propfind response for %s: %w", rel, err)
	}

	selfPath := strings.TrimRight(req.URL.Path, "/")
	for _, r := range ms.Responses {
		if limit > 0 && len(*out) >= limit {
			return nil
		}
		href := r.Href
		if strings.TrimRight(href, "/") == selfPath {
			continue // the collection itself
		}
		if len(r.PropStats) == 0 {
			continue
		}
		prop := r.PropStats[0].Prop
		name := path.Base(strings.TrimRight(href, "/"))
		childRel := name
		if rel != "" {
			childRel = rel + "/" + name
		}
		if prop.ResourceType.Collection != nil {
			if limit > 0 && len(*out) >= limit {
				return nil
			}
			if err := c.walk(ctx, c.baseURL+href, childRel, aclTag, limit, out); err != nil {
				return err
			}
			continue
		}
		if prop.ContentLength == 0 {
			continue
		}
		*out = append(*out, remoteFile{
			href:         href,
			rel:          childRel,
			aclTag:       aclTag,
			size:         prop.ContentLength,
			contentType:  prop.ContentType,
			lastModified: prop.LastModified,
		})
	}
	return nil
}

// ListDiscover enumerates files under the configured folders. Supported
// filters: filter["folder"] (walk only that folder key), filter["limit"]
// (cap the number of files returned).
func (c *NextcloudConnector) ListDiscover(ctx context.Context, filter map[string]any) ([]models.SourceRef, error) {
	if c.baseURL == "" {
		return nil, fmt.Errorf("not connected")
	}

	folders := c.folders
	if f, ok := filter["folder"].(string); ok && f != "" {
		tag, ok := c.folders[f]
		if !ok {
			return nil, fmt.Errorf("unknown folder %q (configured: %v)", f, keys(c.folders))
		}
		folders = map[string]string{f: tag}
	}

	limit := filterLimit(filter)

	var files []remoteFile
	for folder, aclTag := range folders {
		if err := c.walk(ctx, c.davRoot()+"/"+folder, folder, aclTag, limit, &files); err != nil {
			return nil, err
		}
	}

	if limit > 0 && len(files) > limit {
		files = files[:limit]
	}

	refs := make([]models.SourceRef, 0, len(files))
	for _, f := range files {
		contentType := f.contentType
		if contentType == "" {
			contentType = "application/octet-stream"
		}
		refs = append(refs, models.SourceRef{
			Ref:         f.rel,
			Name:        path.Base(f.rel),
			ContentType: contentType,
			SizeBytes:   f.size,
			ModifiedAt:  parseWebDAVTime(f.lastModified),
			Metadata: map[string]any{
				"acl_tag":       f.aclTag,
				"content_type":  contentType,
				"last_modified": f.lastModified,
				"href":          f.href,
			},
		})
	}
	return refs, nil
}

// Fetch downloads a single file discovered by ListDiscover.
func (c *NextcloudConnector) Fetch(ctx context.Context, ref models.SourceRef) (*models.RawDocument, error) {
	if c.baseURL == "" {
		return nil, fmt.Errorf("not connected")
	}
	href, _ := ref.Metadata["href"].(string)
	if href == "" {
		return nil, fmt.Errorf("source ref %q has no href metadata (was it produced by ListDiscover?)", ref.Ref)
	}

	content, _, err := c.download(ctx, href, ref.Ref)
	if err != nil {
		return nil, err
	}

	return &models.RawDocument{
		SourceRef: ref,
		Content:   content,
	}, nil
}

// FetchByRef downloads a file by its source_ref path (e.g. "Engineering/a.pdf").
// It reconstructs the DAV href and therefore does not require metadata from
// ListDiscover.
func (c *NextcloudConnector) FetchByRef(ctx context.Context, ref string) (*models.RawDocument, error) {
	if c.baseURL == "" {
		return nil, fmt.Errorf("not connected")
	}
	if ref == "" {
		return nil, fmt.Errorf("empty source ref")
	}
	href := c.davRoot() + "/" + strings.TrimLeft(ref, "/")
	name := path.Base(ref)
	content, contentType, err := c.download(ctx, href, ref)
	if err != nil {
		return nil, err
	}
	if contentType == "" {
		contentType = extToMIME(name)
	}

	// Derive ACL tag from the longest matching configured folder prefix.
	aclTag := ""
	for folder, tag := range c.folders {
		prefix := strings.Trim(folder, "/") + "/"
		if strings.HasPrefix(strings.Trim(ref, "/")+"/", prefix) {
			aclTag = tag
			break
		}
	}

	return &models.RawDocument{
		SourceRef: models.SourceRef{
			Ref:         ref,
			Name:        name,
			ContentType: contentType,
			SizeBytes:   int64(len(content)),
			Metadata: map[string]any{
				"href":         href,
				"content_type": contentType,
				"acl_tag":      aclTag,
			},
		},
		Content: content,
	}, nil
}

func (c *NextcloudConnector) download(ctx context.Context, href, ref string) ([]byte, string, error) {
	// PROPFIND responses return absolute paths (no scheme/host); normalize to a
	// full URL so http.Client.Do can route the request.
	if !strings.HasPrefix(href, "http://") && !strings.HasPrefix(href, "https://") {
		href = c.baseURL + href
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, href, nil)
	if err != nil {
		return nil, "", err
	}
	req.SetBasicAuth(c.username, c.password)

	resp, err := c.client.Do(req)
	if err != nil {
		return nil, "", fmt.Errorf("downloading %s: %w", ref, err)
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return nil, "", fmt.Errorf("downloading %s: status %d", ref, resp.StatusCode)
	}

	content, err := io.ReadAll(resp.Body)
	if err != nil {
		return nil, "", fmt.Errorf("reading %s: %w", ref, err)
	}
	return content, resp.Header.Get("Content-Type"), nil
}

// FetchAll streams all documents matching the filter. Per-document download
// failures are reported on the error channel (best effort, non-blocking) and
// iteration continues; a discovery failure is reported and ends the stream.
func (c *NextcloudConnector) FetchAll(ctx context.Context, filter map[string]any) (<-chan *models.RawDocument, <-chan error) {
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
					log.Printf("nextcloud: error channel full, dropping error for %s: %v", ref.Ref, err)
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

// Close releases resources (http.Client needs no explicit close).
func (c *NextcloudConnector) Close() error {
	return nil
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

func keys(m map[string]string) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	return out
}

// parseWebDAVTime parses HTTP-date style timestamps (RFC1123 with GMT),
// returning the zero time on failure.
func parseWebDAVTime(s string) time.Time {
	for _, layout := range []string{time.RFC1123, http.TimeFormat, time.RFC3339} {
		if t, err := time.Parse(layout, s); err == nil {
			return t
		}
	}
	return time.Time{}
}
