package providers

import "strings"

var SourceAliases = map[string]string{
	"google_browser":     "google",
	"google-browser":     "google",
	"google_chrome":      "google",
	"google_search":      "google",
	"duckduckgo_browser": "duckduckgo",
	"duckduckgo-browser": "duckduckgo",
	"duckduckgo_chrome":  "duckduckgo",
	"ddg":                "duckduckgo",
	"ddgs":               "duckduckgo",
	"brave_browser":      "brave",
	"brave-browser":      "brave",
	"brave_search":       "brave",
	"keenable_api":       "keenable",
	"keenable_search":    "keenable",
	"bili":               "bilibili",
	"b站":                 "bilibili",
	"xhs":                "xiaohongshu",
	"小红书":                "xiaohongshu",
	"雪球":                 "xueqiu",
	"scholar":            "google_scholar",
	"google-scholar":     "google_scholar",
	"patents":            "google_patents",
	"google-patents":     "google_patents",
	"hn":                 "hacker_news",
	"hackernews":         "hacker_news",
	"so":                 "stack_exchange",
	"stackoverflow":      "stack_exchange",
	"stack_overflow":     "stack_exchange",
	"hf":                 "huggingface",
	"hugging_face":       "huggingface",
	"gh":                 "github",
	"gl":                 "gitlab",
	"yt":                 "youtube",
	"wiki":               "wikipedia",
	"twitter":            "x",
	"mdn_docs":           "mdn",
	"mdn-docs":           "mdn",
}

func NormalizeSourceID(sourceID string) string {
	cleaned := strings.TrimSpace(sourceID)
	if cleaned == "" {
		return cleaned
	}
	if canonical, ok := SourceAliases[strings.ToLower(cleaned)]; ok {
		return canonical
	}
	return cleaned
}

func NormalizeSourceIDs(sources []string) []string {
	out := make([]string, 0, len(sources))
	seen := map[string]bool{}
	for _, raw := range sources {
		c := NormalizeSourceID(raw)
		if c != "" && !seen[c] {
			seen[c] = true
			out = append(out, c)
		}
	}
	return out
}

var NativeSourceHosts = map[string][]string{
	"github":         {"github.com"},
	"gitlab":         {"gitlab.com"},
	"arxiv":          {"arxiv.org"},
	"wikipedia":      {"wikipedia.org"},
	"mdn":            {"developer.mozilla.org"},
	"huggingface":    {"huggingface.co"},
	"hacker_news":    {"news.ycombinator.com"},
	"stack_exchange": {"stackoverflow.com", "stackexchange.com"},
	"reddit":         {"reddit.com"},
	"youtube":        {"youtube.com", "youtu.be"},
	"x":              {"x.com", "twitter.com"},
	"bluesky":        {"bsky.app"},
	"bilibili":       {"bilibili.com", "b23.tv"},
	"v2ex":           {"v2ex.com"},
	"xiaohongshu":    {"xiaohongshu.com", "xhslink.com"},
	"xueqiu":         {"xueqiu.com"},
}
