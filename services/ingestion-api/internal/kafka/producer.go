package kafka

import (
	"context"
	"encoding/json"
	"fmt"

	"github.com/segmentio/kafka-go"
)

// TopicRawDocuments is the topic raw source documents are published to.
const TopicRawDocuments = "raw.documents"

// Producer publishes envelopes to Redpanda/Kafka.
type Producer struct {
	writer *kafka.Writer
}

// NewProducer creates a producer for the given broker list (host:port,...).
func NewProducer(brokers []string) *Producer {
	return &Producer{
		writer: &kafka.Writer{
			Addr:     kafka.TCP(brokers...),
			Topic:    TopicRawDocuments,
			Balancer: &kafka.LeastBytes{},
		},
	}
}

// PublishRawDocument marshals the envelope and writes it to raw.documents.
func (p *Producer) PublishRawDocument(ctx context.Context, envelope any) error {
	data, err := json.Marshal(envelope)
	if err != nil {
		return fmt.Errorf("marshaling envelope: %w", err)
	}
	if err := p.writer.WriteMessages(ctx, kafka.Message{Value: data}); err != nil {
		return fmt.Errorf("publishing to %s: %w", TopicRawDocuments, err)
	}
	return nil
}

// Close closes the underlying writer.
func (p *Producer) Close() error {
	return p.writer.Close()
}
