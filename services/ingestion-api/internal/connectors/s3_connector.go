package connectors

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"log"
	"strings"

	"github.com/google/uuid"
	"github.com/minio/minio-go/v7"
	"github.com/minio/minio-go/v7/pkg/credentials"
	"github.com/ragpipeline/ingestion-api/internal/models"
)

// S3Connector fetches documents from MinIO (S3-compatible) buckets.
type S3Connector struct {
	client *minio.Client
	bucket string
	prefix string
}

// NewS3Connector creates a new S3/MinIO connector.
func NewS3Connector() *S3Connector {
	return &S3Connector{}
}

func (c *S3Connector) Name() string     { return "S3/MinIO Connector" }
func (c *S3Connector) SourceType() string { return "minio" }

func (c *S3Connector) Connect(ctx context.Context, config map[string]any) error {
	endpoint, _ := config["endpoint"].(string)
	accessKey, _ := config["access_key"].(string)
	secretKey, _ := config["secret_key"].(string)
	bucket, _ := config["bucket"].(string)
	prefix, _ := config["prefix"].(string)
	useSSL := false
	if v, ok := config["use_ssl"].(bool); ok {
		useSSL = v
	}

	client, err := minio.New(endpoint, &minio.Options{
		Creds:  credentials.NewStaticV4(accessKey, secretKey, ""),
		Secure: useSSL,
	})
	if err != nil {
		return fmt.Errorf("s3 connect failed: %w", err)
	}

	// Verify bucket exists
	exists, err := client.BucketExists(ctx, bucket)
	if err != nil {
		return fmt.Errorf("s3 bucket check failed: %w", err)
	}
	if !exists {
		return fmt.Errorf("s3 bucket %q does not exist", bucket)
	}

	c.client = client
	c.bucket = bucket
	c.prefix = prefix
	log.Printf("s3 connector connected to %s/%s", endpoint, bucket)
	return nil
}

func (c *S3Connector) ListDiscover(ctx context.Context, filter map[string]any) ([]models.SourceRef, error) {
	if c.client == nil {
		return nil, fmt.Errorf("not connected")
	}

	extensions := []string{".pdf", ".docx", ".txt", ".md", ".html", ".csv", ".json"}
	if exts, ok := filter["file_extensions"].([]any); ok {
		extensions = nil
		for _, e := range exts {
			if s, ok := e.(string); ok {
				extensions = append(extensions, s)
			}
		}
	}

	var refs []models.SourceRef
	objCh := c.client.ListObjects(ctx, c.bucket, minio.ListObjectsOptions{
		Prefix:    c.prefix,
		Recursive: true,
	})

	for obj := range objCh {
		if obj.Err != nil {
			return nil, fmt.Errorf("listing objects: %w", obj.Err)
		}

		// Filter by extension
		if !hasMatchingExt(obj.Key, extensions) {
			continue
		}

		refs = append(refs, models.SourceRef{
			Ref:         fmt.Sprintf("s3://%s/%s", c.bucket, obj.Key),
			Name:        objectName(obj.Key),
			ContentType: extToMIME(obj.Key),
			SizeBytes:   obj.Size,
			ModifiedAt:  obj.LastModified,
		})
	}

	return refs, nil
}

func (c *S3Connector) Fetch(ctx context.Context, ref models.SourceRef) (*models.RawDocument, error) {
	if c.client == nil {
		return nil, fmt.Errorf("not connected")
	}

	key := refToKey(ref.Ref, c.bucket)
	content, err := c.download(ctx, key)
	if err != nil {
		return nil, err
	}

	return &models.RawDocument{
		SourceRef: ref,
		Content:   content,
		DocID:     uuid.New(),
	}, nil
}

// FetchByRef fetches an S3 object by its source_ref URI (s3://bucket/key).
func (c *S3Connector) FetchByRef(ctx context.Context, ref string) (*models.RawDocument, error) {
	if c.client == nil {
		return nil, fmt.Errorf("not connected")
	}
	key := refToKey(ref, c.bucket)
	content, err := c.download(ctx, key)
	if err != nil {
		return nil, err
	}
	name := objectName(key)
	return &models.RawDocument{
		SourceRef: models.SourceRef{
			Ref:         ref,
			Name:        name,
			ContentType: extToMIME(name),
			SizeBytes:   int64(len(content)),
		},
		Content: content,
		DocID:   uuid.New(),
	}, nil
}

func (c *S3Connector) download(ctx context.Context, key string) ([]byte, error) {
	obj, err := c.client.GetObject(ctx, c.bucket, key, minio.GetObjectOptions{})
	if err != nil {
		return nil, fmt.Errorf("fetching object %s: %w", key, err)
	}
	defer obj.Close()

	var buf bytes.Buffer
	if _, err := io.Copy(&buf, obj); err != nil {
		return nil, fmt.Errorf("reading object %s: %w", key, err)
	}
	return buf.Bytes(), nil
}

func (c *S3Connector) FetchAll(ctx context.Context, filter map[string]any) (<-chan *models.RawDocument, <-chan error) {
	docCh := make(chan *models.RawDocument, 10)
	errCh := make(chan error, 1)

	go func() {
		defer close(docCh)
		defer close(errCh)

		refs, err := c.ListDiscover(ctx, filter)
		if err != nil {
			errCh <- err
			return
		}

		for _, ref := range refs {
			select {
			case <-ctx.Done():
				errCh <- ctx.Err()
				return
			default:
			}

			doc, err := c.Fetch(ctx, ref)
			if err != nil {
				log.Printf("skipping %s: %v", ref.Ref, err)
				continue
			}
			docCh <- doc
		}
	}()

	return docCh, errCh
}

func (c *S3Connector) Close() error {
	c.client = nil
	return nil
}

// Helpers

func hasMatchingExt(key string, exts []string) bool {
	for _, ext := range exts {
		if strings.HasSuffix(strings.ToLower(key), ext) {
			return true
		}
	}
	return false
}

func objectName(key string) string {
	parts := strings.Split(key, "/")
	return parts[len(parts)-1]
}

func refToKey(ref, bucket string) string {
	prefix := "s3://" + bucket + "/"
	return strings.TrimPrefix(ref, prefix)
}

func extToMIME(key string) string {
	lk := strings.ToLower(key)
	switch {
	case strings.HasSuffix(lk, ".pdf"):
		return "application/pdf"
	case strings.HasSuffix(lk, ".docx"):
		return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
	case strings.HasSuffix(lk, ".txt"):
		return "text/plain"
	case strings.HasSuffix(lk, ".md"):
		return "text/markdown"
	case strings.HasSuffix(lk, ".html"):
		return "text/html"
	case strings.HasSuffix(lk, ".csv"):
		return "text/csv"
	case strings.HasSuffix(lk, ".json"):
		return "application/json"
	default:
		return "application/octet-stream"
	}
}
