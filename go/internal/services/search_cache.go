package services

import (
	"context"
	"fmt"
	"strings"
	"time"

	"omnisearch/internal/domain"
	"omnisearch/internal/providers"
)

const retryCooldown = 10 * time.Second

type cacheEntry struct {
	expiresAt time.Time
	outcome   searchOutcome
	cooldown  bool
}
type cacheCounters struct{ hits, misses, cooldowns, shared uint64 }

func (s *MultiSourceSearchService) cacheDiagnostics() map[string]any {
	s.cacheMu.Lock()
	defer s.cacheMu.Unlock()
	stats := s.cacheStats
	return map[string]any{
		"entries": len(s.cache), "max_entries": s.cacheMaxEntries,
		"ttl_seconds": s.cacheTTL.Seconds(), "cooldown_seconds": min(retryCooldown, s.cacheTTL).Seconds(),
		"hits": stats.hits, "misses": stats.misses,
		"cooldown_hits": stats.cooldowns, "shared_calls": stats.shared,
	}
}

func cancelledSearch(source, adapter string, err error) searchOutcome {
	return searchOutcome{failure: &domain.SourceFailure{SourceID: source, AdapterID: adapter, Code: "CANCELLED", Message: err.Error(), Retryable: true}}
}

func searchKey(source string, cmd domain.QuickSearchCommand) string {
	return fmt.Sprintf("%q|%q|%q|%d|%q", source, strings.Join(strings.Fields(strings.ToLower(cmd.Query)), " "), strings.ToLower(cmd.Language), cmd.MaxResultsPerSource, strings.ToLower(cmd.Domain))
}

func (s *MultiSourceSearchService) cached(key string, explicit bool) (searchOutcome, bool) {
	s.cacheMu.Lock()
	defer s.cacheMu.Unlock()
	entry, ok := s.cache[key]
	if !ok {
		return searchOutcome{}, false
	}
	if !time.Now().Before(entry.expiresAt) {
		delete(s.cache, key)
		return searchOutcome{}, false
	}
	if entry.cooldown {
		if explicit {
			return searchOutcome{}, false
		}
		s.cacheStats.cooldowns++
		failure := *entry.outcome.failure
		failure.Message = "Recent source failure (retry cooldown): " + failure.Message
		return searchOutcome{failure: &failure}, true
	}
	s.cacheStats.hits++
	return entry.outcome, true
}

func (s *MultiSourceSearchService) remember(key string, oc searchOutcome, browser bool) {
	ttl := s.cacheTTL
	if ttl <= 0 {
		return
	}
	cooldown := false
	if f := oc.failure; f != nil {
		if len(oc.records) == 0 {
			browserFailure := browser && f.Retryable && (f.Code == "TIMEOUT" || f.Code == "BROWSER_ERROR")
			if !browserFailure && f.Code != "ACCESS_DENIED" && f.Code != "RATE_LIMITED" {
				return
			}
			cooldown = true
		}
		// Degraded or stale evidence must not mask recovery for the full TTL.
		ttl = min(ttl, retryCooldown)
	}
	s.cacheMu.Lock()
	defer s.cacheMu.Unlock()
	now := time.Now()
	if _, exists := s.cache[key]; !exists && len(s.cache) >= s.cacheMaxEntries {
		var oldest string
		var first time.Time
		for k, v := range s.cache {
			if !v.expiresAt.After(now) {
				delete(s.cache, k)
				continue
			}
			if first.IsZero() || v.expiresAt.Before(first) {
				oldest, first = k, v.expiresAt
			}
		}
		if len(s.cache) >= s.cacheMaxEntries {
			delete(s.cache, oldest)
		}
	}
	s.cache[key] = cacheEntry{expiresAt: now.Add(ttl), outcome: oc, cooldown: cooldown}
}

func (s *MultiSourceSearchService) searchCached(ctx context.Context, sid string, cmd domain.QuickSearchCommand, a providers.ProviderAdapter) searchOutcome {
	key := searchKey(sid, cmd)
	explicit := len(cmd.Sources) == 1
	caps := a.Capabilities()
	for {
		if err := ctx.Err(); err != nil {
			return cancelledSearch(sid, caps.AdapterID, err)
		}
		if oc, ok := s.cached(key, explicit); ok {
			return oc
		}
		ch := s.flight.DoChan(key, func() (any, error) {
			// Recheck after winning the flight and publish before releasing waiters.
			if oc, ok := s.cached(key, explicit); ok {
				return oc, nil
			}
			s.cacheMu.Lock()
			s.cacheStats.misses++
			s.cacheMu.Unlock()
			oc := s.searchUncached(ctx, sid, cmd, a)
			oc.keys = s.canonicalKeys(ctx, oc.records)
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			if sid != "wikipedia" || len(oc.records) > 0 || oc.failure != nil {
				s.remember(key, oc, caps.Channel == domain.ChannelBrowser)
			}
			return oc, nil
		})
		select {
		case <-ctx.Done():
			return cancelledSearch(sid, caps.AdapterID, ctx.Err())
		case res := <-ch:
			if res.Err != nil {
				continue
			} // A cancelled leader must not cancel other callers.
			if res.Shared {
				s.cacheMu.Lock()
				s.cacheStats.shared++
				s.cacheMu.Unlock()
			}
			return res.Val.(searchOutcome)
		}
	}
}
