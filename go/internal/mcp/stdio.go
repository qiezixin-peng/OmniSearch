package mcp

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"strings"
)

// ServeStdio keeps dispatch synchronous so runtime shutdown cannot race a handler.
// Only the input pump may remain blocked until the caller closes the input stream.
func (s *Server) ServeStdio(ctx context.Context, r io.Reader, w io.Writer) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	lines := make(chan string)
	scan := bufio.NewScanner(r)
	scan.Buffer(make([]byte, 0, 1024*1024), 16*1024*1024)
	go func() {
		defer close(lines)
		for scan.Scan() {
			select {
			case <-ctx.Done():
				return
			case lines <- scan.Text():
			}
		}
	}()
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case line, ok := <-lines:
			if !ok {
				return scan.Err()
			}
			if ctx.Err() != nil {
				return ctx.Err()
			}
			line = strings.TrimSpace(line)
			if line == "" {
				continue
			}
			if resp, hasResp := s.HandleJSONRPC(ctx, []byte(line)); hasResp {
				if _, err := fmt.Fprintf(w, "%s\n", resp); err != nil {
					return err
				}
			}
		}
	}
}
