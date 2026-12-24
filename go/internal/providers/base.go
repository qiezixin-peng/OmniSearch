package providers

import (
	"context"
	"fmt"
	"time"

	"omnisearch/internal/domain"
)

type ProviderError struct {
	Code      string
	Message   string
	Retryable bool
}

func (e *ProviderError) Error() string {
	return fmt.Sprintf("%s: %s", e.Code, e.Message)
}

func NewProviderError(code, message string, retryable bool) *ProviderError {
	return &ProviderError{Code: code, Message: message, Retryable: retryable}
}

type ProviderAdapter interface {
	Capabilities() domain.ProviderCapabilities
	Configured() bool
	MinInterval() time.Duration
	Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error)
	Healthcheck(ctx context.Context) bool
}
