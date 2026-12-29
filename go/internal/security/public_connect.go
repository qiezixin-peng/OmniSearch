package security

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"time"
)

// connectPublicIP tunnels only a validated literal address. The caller's HTTP
// transport still performs end-to-end TLS using the original URL hostname.
func connectPublicIP(ctx context.Context, proxy, target string) (net.Conn, error) {
	endpoint, err := netip.ParseAddrPort(proxy)
	if err != nil || !endpoint.Addr().IsLoopback() || endpoint.Addr().Zone() != "" || endpoint.Port() == 0 {
		return nil, fmt.Errorf("public CONNECT proxy must be a loopback IP:port")
	}
	dest, err := netip.ParseAddrPort(target)
	if err != nil || !IsGlobalIP(dest.Addr()) || dest.Port() == 0 {
		return nil, &UnsafeURLError{Message: "invalid public CONNECT target"}
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	c, err := (&net.Dialer{}).DialContext(ctx, "tcp", endpoint.String())
	if err != nil {
		return nil, err
	}
	ok := false
	defer func() {
		if !ok {
			c.Close()
		}
	}()
	stop := context.AfterFunc(ctx, func() { c.Close() })
	defer stop()
	if _, err = fmt.Fprintf(c, "CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n", dest, dest); err != nil {
		return nil, err
	}
	reader := bufio.NewReader(io.LimitReader(c, 32768))
	resp, err := http.ReadResponse(reader, &http.Request{Method: http.MethodConnect})
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != http.StatusOK || reader.Buffered() != 0 {
		return nil, fmt.Errorf("invalid proxy CONNECT response (status %d)", resp.StatusCode)
	}
	if !stop() {
		return nil, ctx.Err()
	}
	ok = true
	return c, nil
}
