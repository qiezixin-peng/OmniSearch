package security

import (
	"bufio"
	"context"
	"fmt"
	"net"
	"net/http"
	"testing"
	"time"
)

func TestPublicConnect(t *testing.T) {
	for _, tc := range []struct {
		target string
		status int
	}{{"1.1.1.1:443", 200}, {"[2606:4700:4700::1111]:443", 200}, {"8.8.8.8:80", 403}} {
		t.Run(tc.target, func(t *testing.T) {
			ln, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			defer ln.Close()
			t.Setenv("OMNISEARCH_PUBLIC_CONNECT_PROXY", ln.Addr().String())
			done := make(chan error, 1)
			go func() {
				c, err := ln.Accept()
				if err != nil {
					done <- err
					return
				}
				defer c.Close()
				req, err := http.ReadRequest(bufio.NewReader(c))
				if err != nil {
					done <- err
					return
				}
				if req.Method != "CONNECT" || req.Host != tc.target || req.RequestURI != tc.target {
					done <- fmt.Errorf("wrong tunnel %v", req)
					return
				}
				_, err = fmt.Fprintf(c, "HTTP/1.1 %d status\r\n\r\n", tc.status)
				done <- err
			}()
			ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
			defer cancel()
			conn, err := DialPublic(ctx, "tcp", tc.target)
			if conn != nil {
				conn.Close()
			}
			if (err == nil) != (tc.status == 200) {
				t.Fatal(err)
			}
			if err := <-done; err != nil {
				t.Fatal(err)
			}
		})
	}
}
func TestPublicConnectRejectsUnsafeAddresses(t *testing.T) {
	for _, proxy := range []string{"example.org:8888", "10.0.0.1:80", "127.0.0.1:0", "http://127.0.0.1:8888", ""} {
		if _, err := connectPublicIP(t.Context(), proxy, "1.1.1.1:443"); err == nil || err.Error() != "public CONNECT proxy must be a loopback IP:port" {
			t.Fatal(proxy, err)
		}
	}
	for _, addr := range []string{"127.0.0.1:80", "[::1]:80", "169.254.169.254:80", "192.168.1.1:80", "example.com:80", "1.1.1.1:0"} {
		if _, err := connectPublicIP(t.Context(), "127.0.0.1:17920", addr); err == nil {
			t.Fatal(addr)
		} else if _, ok := err.(*UnsafeURLError); !ok {
			t.Fatal(err)
		}
	}
}
func TestPublicConnectCancellation(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	done := make(chan error, 1)
	go func() { _, err := connectPublicIP(ctx, ln.Addr().String(), "1.1.1.1:443"); done <- err }()
	ln.(*net.TCPListener).SetDeadline(time.Now().Add(2 * time.Second))
	c, err := ln.Accept()
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	cancel()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("expected cancellation")
		}
	case <-time.After(time.Second):
		t.Fatal("handshake blocked")
	}
}
