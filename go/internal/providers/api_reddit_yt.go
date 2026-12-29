package providers

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"
	"golang.org/x/oauth2/clientcredentials"

	"omnisearch/internal/domain"
	"omnisearch/internal/jobobject"
)

// RedditOAuthAdapter replaces Python PRAW using standard OAuth2 client-credentials HTTP.
type RedditOAuthAdapter struct {
	clientID     string
	clientSecret string
	userAgent    string
	fallback     ProviderAdapter
}

func NewRedditOAuthAdapter(clientID, clientSecret, userAgent string, fallback ProviderAdapter) *RedditOAuthAdapter {
	if userAgent == "" {
		userAgent = "OmniSearch/0.5.2 research engine"
	}
	return &RedditOAuthAdapter{
		clientID:     clientID,
		clientSecret: clientSecret,
		userAgent:    userAgent,
		fallback:     fallback,
	}
}

func (a *RedditOAuthAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("reddit", "reddit_oauth2", domain.CategoryCommunity, domain.ChannelAPI, "reddit_oauth2", []string{"post", "comment", "community"}, true, false, false, 1, domain.ReliabilityCredentialedAPI)
}
func (a *RedditOAuthAdapter) Configured() bool             { return a.clientID != "" && a.clientSecret != "" }
func (a *RedditOAuthAdapter) MinInterval() time.Duration   { return time.Second }
func (a *RedditOAuthAdapter) Healthcheck(context.Context) bool { return a.Configured() }
func (a *RedditOAuthAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	if !a.Configured() {
		return nil, NewProviderError("NOT_CONFIGURED", "Reddit OAuth credentials are not configured", false)
	}
	cfg := clientcredentials.Config{
		ClientID:     a.clientID,
		ClientSecret: a.clientSecret,
		TokenURL:     "https://www.reddit.com/api/v1/access_token",
	}
	client := cfg.Client(ctx)
	client.Timeout = 12 * time.Second
	u := "https://oauth.reddit.com/search?" + url.Values{
		"q":        {req.Query},
		"limit":    {strconv.Itoa(req.MaxResults)},
		"sort":     {"relevance"},
		"t":        {"all"},
		"raw_json": {"1"},
	}.Encode()
	hReq, _ := httpNewRequest(ctx, "GET", u, map[string]string{"User-Agent": a.userAgent})
	resp, err := client.Do(hReq)
	if err != nil {
		if a.fallback != nil {
			return a.fallback.Search(ctx, req)
		}
		return nil, NewProviderError("REDDIT_API_ERROR", err.Error(), true)
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		if a.fallback != nil {
			return a.fallback.Search(ctx, req)
		}
		return nil, NewProviderError("REDDIT_API_ERROR", fmt.Sprintf("HTTP %d", resp.StatusCode), true)
	}
	var payload struct {
		Data struct {
			Children []struct {
				Data struct {
					Name        string  `json:"name"`
					Title       string  `json:"title"`
					Permalink   string  `json:"permalink"`
					SelfText    string  `json:"selftext"`
					Author      string  `json:"author"`
					Subreddit   string  `json:"subreddit"`
					Score       int     `json:"score"`
					NumComments int     `json:"num_comments"`
					CreatedUTC  float64 `json:"created_utc"`
				} `json:"data"`
			} `json:"children"`
		} `json:"data"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		return nil, NewProviderError("INVALID_RESPONSE", err.Error(), false)
	}
	out := make([]domain.SearchResult, 0, len(payload.Data.Children))
	for _, ch := range payload.Data.Children {
		d := ch.Data
		if d.Permalink == "" {
			continue
		}
		snip := d.SelfText
		if len(snip) > 1000 {
			snip = truncateUTF8(snip,1000)
		}
		var pub *time.Time
		if d.CreatedUTC > 0 {
			t := time.Unix(int64(d.CreatedUTC), 0).UTC()
			pub = &t
		}
		ext := map[string]string{}
		if d.Name != "" {
			ext["reddit_post_id"] = d.Name
		}
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "reddit", AdapterID: "reddit_oauth2", Channel: domain.ChannelAPI,
			ResultType: "post", Title: d.Title, URL: "https://www.reddit.com" + d.Permalink,
			Snippet: strPtr(snip), PublishedAt: pub, RetrievedAt: nowUTC(), Authors: []string{d.Author},
			ExternalIdentifiers: ext,
			RawPayload:          map[string]any{"subreddit": d.Subreddit, "score": d.Score, "num_comments": d.NumComments},
		})
	}
	return out, nil
}

// YtDlpYouTubeAdapter calls the standalone yt-dlp CLI binary with --dump-single-json --flat-playlist.
type YtDlpYouTubeAdapter struct {
	executable string
	fallback   ProviderAdapter
	job        *jobobject.Job
}

func DiscoverYtDlp(explicit string) string {
	if explicit != "" {
		if st, err := os.Stat(explicit); err == nil && !st.IsDir() {
			return explicit
		}
	}
	if p, err := exec.LookPath("yt-dlp"); err == nil {
		return p
	}
	candidates := []string{
		filepath.Join(".venv", "Scripts", "yt-dlp.exe"),
		filepath.Join("..", ".venv", "Scripts", "yt-dlp.exe"),
	}
	for _, c := range candidates {
		if st, err := os.Stat(c); err == nil && !st.IsDir() {
			if abs, err := filepath.Abs(c); err == nil {
				return abs
			}
			return c
		}
	}
	return ""
}

func NewYtDlpYouTubeAdapter(executable string, fallback ProviderAdapter, job *jobobject.Job) *YtDlpYouTubeAdapter {
	return &YtDlpYouTubeAdapter{executable: DiscoverYtDlp(executable), fallback: fallback, job: job}
}

func (a *YtDlpYouTubeAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("youtube", "youtube_yt_dlp", domain.CategoryWeb, domain.ChannelAPI, "yt_dlp", []string{"video", "channel", "first_party_statement"}, false, false, false, 1, domain.ReliabilitySourceClient)
}
func (a *YtDlpYouTubeAdapter) Configured() bool           { return a.executable != "" }
func (a *YtDlpYouTubeAdapter) MinInterval() time.Duration { return time.Second }
func (a *YtDlpYouTubeAdapter) Healthcheck(context.Context) bool { return a.Configured() }
func (a *YtDlpYouTubeAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	if a.executable == "" {
		if a.fallback != nil {
			return a.fallback.Search(ctx, req)
		}
		return nil, NewProviderError("SOURCE_CLIENT_ERROR", "yt-dlp executable not found", false)
	}
	runCtx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	cmd := exec.CommandContext(runCtx, a.executable,
		"--dump-single-json", "--flat-playlist", "--no-warnings", "--skip-download",
		"--socket-timeout", "10", "--retries", "1",
		fmt.Sprintf("ytsearch%d:%s", req.MaxResults, req.Query),
	)
	jobobject.HideConsole(cmd)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	if err := cmd.Start(); err != nil {
		if a.fallback != nil {
			return a.fallback.Search(ctx, req)
		}
		return nil, NewProviderError("SOURCE_CLIENT_ERROR", err.Error(), true)
	}
	if a.job != nil {
		_ = a.job.AssignCmd(cmd)
	}
	if err := cmd.Wait(); err != nil {
		if a.fallback != nil {
			return a.fallback.Search(ctx, req)
		}
		return nil, NewProviderError("SOURCE_CLIENT_ERROR", strings.TrimSpace(stderr.String()), true)
	}
	var payload struct {
		Entries []struct {
			ID           string  `json:"id"`
			Title        string  `json:"title"`
			Description  string  `json:"description"`
			Channel      string  `json:"channel"`
			Uploader     string  `json:"uploader"`
			ChannelID    string  `json:"channel_id"`
			Duration     float64 `json:"duration"`
			ViewCount    int64   `json:"view_count"`
			Availability string  `json:"availability"`
			Timestamp    float64 `json:"timestamp"`
		} `json:"entries"`
	}
	if err := json.Unmarshal(stdout.Bytes(), &payload); err != nil {
		return nil, NewProviderError("INVALID_RESPONSE", err.Error(), false)
	}
	out := make([]domain.SearchResult, 0, len(payload.Entries))
	for _, it := range payload.Entries {
		if it.ID == "" || it.Title == "" {
			continue
		}
		author := it.Channel
		if author == "" {
			author = it.Uploader
		}
		var pub *time.Time
		if it.Timestamp > 0 {
			t := time.Unix(int64(it.Timestamp), 0).UTC()
			pub = &t
		}
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "youtube", AdapterID: "youtube_yt_dlp", Channel: domain.ChannelAPI,
			ResultType: "video", Title: it.Title, URL: "https://www.youtube.com/watch?v=" + it.ID,
			Snippet: strPtr(it.Description), PublishedAt: pub, RetrievedAt: nowUTC(),
			Authors: []string{author}, ExternalIdentifiers: map[string]string{"youtube_video_id": it.ID},
			RawPayload: map[string]any{"channel_id": it.ChannelID, "duration": it.Duration, "view_count": it.ViewCount, "availability": it.Availability},
		})
		if len(out) >= req.MaxResults {
			break
		}
	}
	return out, nil
}

type YouTubeDataAPIAdapter struct {
	http     *HTTPHelper
	apiKey   string
	fallback ProviderAdapter
}

func NewYouTubeDataAPIAdapter(apiKey string, fallback ProviderAdapter) *YouTubeDataAPIAdapter {
	return &YouTubeDataAPIAdapter{http: NewHTTPHelper("OmniSearch/0.5.2", 12*time.Second, false, 2, nil), apiKey: apiKey, fallback: fallback}
}
func (a *YouTubeDataAPIAdapter) Capabilities() domain.ProviderCapabilities {
	return makeAdapter("youtube", "youtube_data_api", domain.CategoryWeb, domain.ChannelAPI, "youtube_data_api_v3", []string{"video", "channel", "first_party_statement"}, true, true, false, 2, domain.ReliabilityCredentialedAPI)
}
func (a *YouTubeDataAPIAdapter) Configured() bool             { return a.apiKey != "" }
func (a *YouTubeDataAPIAdapter) MinInterval() time.Duration   { return 0 }
func (a *YouTubeDataAPIAdapter) Healthcheck(context.Context) bool { return a.Configured() }
func (a *YouTubeDataAPIAdapter) Search(ctx context.Context, req domain.SearchRequest) ([]domain.SearchResult, error) {
	if a.apiKey == "" {
		return nil, NewProviderError("NOT_CONFIGURED", "YouTube API key is not configured", false)
	}
	maxRes := req.MaxResults
	if maxRes > 50 {
		maxRes = 50
	}
	var payload struct {
		Items []struct {
			ID struct {
				VideoID string `json:"videoId"`
			} `json:"id"`
			Snippet struct {
				Title        string `json:"title"`
				Description  string `json:"description"`
				PublishedAt  string `json:"publishedAt"`
				ChannelTitle string `json:"channelTitle"`
				ChannelID    string `json:"channelId"`
			} `json:"snippet"`
		} `json:"items"`
	}
	err := a.http.GetJSON(ctx, "https://www.googleapis.com/youtube/v3/search", url.Values{
		"key": {a.apiKey}, "part": {"snippet"}, "q": {req.Query}, "type": {"video"}, "maxResults": {strconv.Itoa(maxRes)}, "order": {"relevance"},
	}, nil, &payload)
	if err != nil {
		if a.fallback != nil {
			return a.fallback.Search(ctx, req)
		}
		return nil, err
	}
	out := make([]domain.SearchResult, 0, len(payload.Items))
	for _, it := range payload.Items {
		if it.ID.VideoID == "" {
			continue
		}
		out = append(out, domain.SearchResult{
			ID: uuid.NewString(), SourceID: "youtube", AdapterID: "youtube_data_api", Channel: domain.ChannelAPI,
			ResultType: "video", Title: it.Snippet.Title, URL: "https://www.youtube.com/watch?v=" + it.ID.VideoID,
			Snippet: strPtr(it.Snippet.Description), PublishedAt: parseISODate(it.Snippet.PublishedAt),
			RetrievedAt: nowUTC(), Authors: []string{it.Snippet.ChannelTitle},
			ExternalIdentifiers: map[string]string{"youtube_video_id": it.ID.VideoID},
			RawPayload:          map[string]any{"channel_id": it.Snippet.ChannelID},
		})
	}
	return out, nil
}
