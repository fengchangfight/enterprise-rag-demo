package connectors

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"strings"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/ragpipeline/ingestion-api/internal/models"
)

// PostgresConnector fetches structured data from PostgreSQL tables.
type PostgresConnector struct {
	pool   *pgxpool.Pool
	config map[string]any
}

// NewPostgresConnector creates a new PostgreSQL connector.
func NewPostgresConnector() *PostgresConnector {
	return &PostgresConnector{}
}

func (c *PostgresConnector) Name() string     { return "PostgreSQL Connector" }
func (c *PostgresConnector) SourceType() string { return "postgres" }

func (c *PostgresConnector) Connect(ctx context.Context, config map[string]any) error {
	dsn, _ := config["dsn"].(string)
	if dsn == "" {
		// Build from individual params
		host, _ := config["host"].(string)
		port, _ := config["port"].(string)
		user, _ := config["user"].(string)
		password, _ := config["password"].(string)
		dbname, _ := config["dbname"].(string)
		if host == "" {
			host = "localhost"
		}
		if port == "" {
			port = "5432"
		}
		dsn = fmt.Sprintf("postgres://%s:%s@%s:%s/%s?sslmode=disable", user, password, host, port, dbname)
	}

	pool, err := pgxpool.New(ctx, dsn)
	if err != nil {
		return fmt.Errorf("postgres connect failed: %w", err)
	}

	if err := pool.Ping(ctx); err != nil {
		return fmt.Errorf("postgres ping failed: %w", err)
	}

	c.pool = pool
	c.config = config
	log.Println("postgres connector connected")
	return nil
}

func (c *PostgresConnector) ListDiscover(ctx context.Context, filter map[string]any) ([]models.SourceRef, error) {
	if c.pool == nil {
		return nil, fmt.Errorf("not connected")
	}

	tableName, _ := c.config["table"].(string)
	idColumn, _ := c.config["id_column"].(string)
	textColumns, _ := c.config["text_columns"].([]any)

	if tableName == "" {
		tableName = "documents" // default
	}
	if idColumn == "" {
		idColumn = "id"
	}

	query := fmt.Sprintf("SELECT %s, created_at, updated_at FROM %s", idColumn, tableName)

	// Apply date filter
	if after, ok := filter["modified_after"].(string); ok {
		query += fmt.Sprintf(" WHERE updated_at > '%s'", after)
	}

	query += " ORDER BY updated_at DESC LIMIT 1000"

	rows, err := c.pool.Query(ctx, query)
	if err != nil {
		return nil, fmt.Errorf("query failed: %w", err)
	}
	defer rows.Close()

	var refs []models.SourceRef
	for rows.Next() {
		var id string
		var createdAt, updatedAt time.Time
		if err := rows.Scan(&id, &createdAt, &updatedAt); err != nil {
			continue
		}

		// Build column names for display
		colNames := textColumns
		if colNames == nil {
			colNames = []any{"title", "content"}
		}

		refs = append(refs, models.SourceRef{
			Ref:         fmt.Sprintf("pg://%s/%s/%s", c.config["dbname"], tableName, id),
			Name:        fmt.Sprintf("%s.%s", tableName, id),
			ContentType: "application/json",
			SizeBytes:   0,
			ModifiedAt:  updatedAt,
			Metadata: map[string]any{
				"table":     tableName,
				"row_id":    id,
				"columns":   colNames,
			},
		})
	}

	return refs, nil
}

func (c *PostgresConnector) Fetch(ctx context.Context, ref models.SourceRef) (*models.RawDocument, error) {
	if c.pool == nil {
		return nil, fmt.Errorf("not connected")
	}

	tableName, _ := ref.Metadata["table"].(string)
	rowID, _ := ref.Metadata["row_id"].(string)
	columns, _ := ref.Metadata["columns"].([]any)

	if tableName == "" || rowID == "" {
		return nil, fmt.Errorf("invalid ref metadata")
	}

	content, err := c.fetchRowJSON(ctx, tableName, rowID, columns)
	if err != nil {
		return nil, err
	}

	docID := uuid.New()
	return &models.RawDocument{
		SourceRef: ref,
		Content:   content,
		DocID:     docID,
	}, nil
}

// FetchByRef fetches a PostgreSQL row by its source_ref URI
// (pg://dbname/table/row_id).
func (c *PostgresConnector) FetchByRef(ctx context.Context, ref string) (*models.RawDocument, error) {
	if c.pool == nil {
		return nil, fmt.Errorf("not connected")
	}

	tableName, rowID, err := parsePostgresRef(ref)
	if err != nil {
		return nil, err
	}

	columns, _ := c.config["text_columns"].([]any)
	content, err := c.fetchRowJSON(ctx, tableName, rowID, columns)
	if err != nil {
		return nil, err
	}

	docID := uuid.New()
	return &models.RawDocument{
		SourceRef: models.SourceRef{
			Ref:         ref,
			Name:        fmt.Sprintf("%s.%s", tableName, rowID),
			ContentType: "application/json",
			SizeBytes:   int64(len(content)),
			Metadata: map[string]any{
				"table":     tableName,
				"row_id":    rowID,
				"columns":   columns,
				"dbname":    c.config["dbname"],
			},
		},
		Content: content,
		DocID:   docID,
	}, nil
}

func (c *PostgresConnector) fetchRowJSON(ctx context.Context, tableName, rowID string, columns []any) ([]byte, error) {
	colList := "*"
	if len(columns) > 0 {
		colList = ""
		for i, col := range columns {
			if i > 0 {
				colList += ", "
			}
			colList += col.(string)
		}
	}

	query := fmt.Sprintf(
		"SELECT row_to_json(t) FROM (SELECT %s FROM %s WHERE id = $1) t",
		colList, tableName,
	)

	var rowJSON map[string]any
	if err := c.pool.QueryRow(ctx, query, rowID).Scan(&rowJSON); err != nil {
		return nil, fmt.Errorf("fetch row failed: %w", err)
	}

	return json.Marshal(rowJSON)
}

func parsePostgresRef(ref string) (tableName, rowID string, err error) {
	// Expected format: pg://dbname/table/row_id
	const prefix = "pg://"
	if !strings.HasPrefix(ref, prefix) {
		return "", "", fmt.Errorf("invalid postgres ref %q", ref)
	}
	parts := strings.SplitN(ref[len(prefix):], "/", 3)
	if len(parts) != 3 {
		return "", "", fmt.Errorf("invalid postgres ref %q", ref)
	}
	return parts[1], parts[2], nil
}

func (c *PostgresConnector) FetchAll(ctx context.Context, filter map[string]any) (<-chan *models.RawDocument, <-chan error) {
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

func (c *PostgresConnector) Close() error {
	if c.pool != nil {
		c.pool.Close()
	}
	return nil
}
