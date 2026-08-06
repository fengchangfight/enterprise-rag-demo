package connectors

import (
	"context"

	"github.com/google/uuid"
	"github.com/ragpipeline/ingestion-api/internal/models"
)

// Connector is the interface all data source connectors must implement.
type Connector interface {
	// Name returns a human-readable connector name.
	Name() string

	// SourceType returns the source type identifier (e.g. "minio", "postgres").
	SourceType() string

	// Connect establishes connection to the data source.
	Connect(ctx context.Context, config map[string]any) error

	// ListDiscover returns available documents/resources from the source.
	ListDiscover(ctx context.Context, filter map[string]any) ([]models.SourceRef, error)

	// Fetch retrieves a single document/resource by reference.
	Fetch(ctx context.Context, ref models.SourceRef) (*models.RawDocument, error)

	// FetchByRef retrieves a single document/resource by its source-native
	// reference string (the value stored in documents.source_ref). This is used
	// for re-crawling failed documents without re-discovering the source.
	FetchByRef(ctx context.Context, ref string) (*models.RawDocument, error)

	// FetchAll retrieves all documents matching the filter.
	FetchAll(ctx context.Context, filter map[string]any) (<-chan *models.RawDocument, <-chan error)

	// Close closes the connection.
	Close() error
}

// Factory creates a connector by source type.
type Factory struct {
	connectors map[string]func() Connector
}

// NewFactory creates a connector factory with registered connector types.
func NewFactory() *Factory {
	f := &Factory{
		connectors: make(map[string]func() Connector),
	}
	f.Register("minio", func() Connector { return NewS3Connector() })
	f.Register("postgres", func() Connector { return NewPostgresConnector() })
	f.Register("nextcloud", func() Connector { return NewNextcloudConnector() })
	f.Register("outline", func() Connector { return NewOutlineConnector() })
	return f
}

// Register adds a connector constructor for a source type.
func (f *Factory) Register(sourceType string, ctor func() Connector) {
	f.connectors[sourceType] = ctor
}

// Create instantiates a connector for the given source type.
func (f *Factory) Create(sourceType string) (Connector, error) {
	ctor, ok := f.connectors[sourceType]
	if !ok {
		return nil, &ErrUnsupportedSource{SourceType: sourceType}
	}
	return ctor(), nil
}

// ErrUnsupportedSource is returned for unknown source types.
type ErrUnsupportedSource struct {
	SourceType string
}

func (e *ErrUnsupportedSource) Error() string {
	return "unsupported source type: " + e.SourceType
}

// Ensure uuid is used (for go mod tidy)
var _ = uuid.Nil
