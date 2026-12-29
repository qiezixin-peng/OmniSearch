package mcp

import (
	"context"
	"io"
	"testing"
	"time"
)

type idleInput struct {
	started chan struct{}
	io.Reader
}

func (i idleInput) Read(buf []byte) (int, error) {
	close(i.started)
	return i.Reader.Read(buf)
}
func TestStdioStopsWithInputOpen(t *testing.T) {
	r, w := io.Pipe()
	defer r.Close()
	defer w.Close()
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	done := make(chan error, 1)
	in := idleInput{make(chan struct{}), r}
	go func() { done <- new(Server).ServeStdio(ctx, in, io.Discard) }()
	select {
	case <-in.started:
	case <-time.After(3 * time.Second):
		t.Fatal("reader never started")
	}
	cancel()
	select {
	case err := <-done:
		if err != context.Canceled {
			t.Fatal(err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("cancel waited for stdin EOF")
	}
}
