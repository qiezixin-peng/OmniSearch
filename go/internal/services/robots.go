package services

import (
	"context"
	"fmt"
	"github.com/temoto/robotstxt"
	"net/url"
	"omnisearch/internal/fetchers"
)

func checkRobots(ctx context.Context, http *fetchers.SafeHTTPFetcher, target string) error {
	u, err := url.Parse(target)
	if err != nil {
		return err
	}
	doc, err := http.Fetch(ctx, fetchers.FetchRequest{URL: u.Scheme + "://" + u.Host + "/robots.txt", Mode: fetchers.ModeHTTP, TimeoutMS: 6000, MaxBytes: 1024 * 1024})
	if err != nil {
		return err
	}
	return robotsPolicy(doc.StatusCode, doc.RawHTML, u.RequestURI())
}

func robotsPolicy(status int, body, path string) error {
	if status == 401 || status == 403 {
		return fmt.Errorf("robots.txt denied access (%d)", status)
	}
	if status >= 400 && status < 500 {
		return nil
	}
	rules, err := robotstxt.FromStatusAndBytes(status, []byte(body))
	if err != nil {
		return err
	}
	if !rules.TestAgent(path, "OmniSearch") {
		return fmt.Errorf("robots.txt disallows OmniSearch for %s", path)
	}
	return nil
}
