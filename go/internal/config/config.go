package config

import (
	"bufio"
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

type Settings struct {
	Env                          string
	DatabaseURL                  string
	LogLevel                     string
	APIHost                      string
	APIPort                      int
	MCPHost                      string
	MCPPort                      int
	MCPProfile                   string
	ServiceAPIKey                string
	GitHubToken                  string
	BraveSearchAPIKey            string
	OpenAlexAPIKey               string
	PoliteEmail                  string
	SemanticScholarAPIKey        string
	RedditClientID               string
	RedditClientSecret           string
	RedditUserAgent              string
	GitLabToken                  string
	CoreAPIKey                   string
	XBearerToken                 string
	YouTubeAPIKey                string
	RSSHubBaseURL                string
	RSSHubRoutes                 string
	ModelBaseURL                 string
	ModelName                    string
	ModelAPIKey                  string
	OtelExporterOTLPEndpoint     string
	ObjectStoreBackend           string
	ObjectStorePath              string
	S3EndpointURL                string
	S3Bucket                     string
	S3AccessKey                  string
	S3SecretKey                  string
	S3Region                     string
	RuntimeDir                   string
	ChromeUserDataDir            string
	EgoScriptDir                 string
	EgoFallbackEnabled           bool
	BrowserHeadless              bool
	BrowserDisableGPU            bool
	BrowserDisableBgDownloads    bool
	BrowserPoolIdleSeconds       float64
	BrowserPoolMaxSessions       int
	PatchrightChannel            string
	CamoufoxEnabled              bool
	CamoufoxPython               string
	StickyProxyEnabled           bool
	StickyProxyPort              int
	StickyProxyControllerPort    int
	ClashVergeConfigDir          string
	MihomoExecutable             string
	SearchAPITimeoutSeconds      float64
	SearchBrowserTimeoutSeconds  float64
	SearchFastTailSeconds        float64
	BrowserGlobalConcurrency     int
	SearchCacheTTLSeconds        float64
	SearchCacheMaxEntries        int
	ResearchQueryConcurrency     int
	AcquisitionConcurrency       int
	KeenableEnabled              bool
	KeenableAPIKey               string
	KeenableBaseURL              string
	KeenableAppTitle             string
	KeenableFetchEnabled         bool
	KeenableTimeoutSeconds       float64
	RustCoreBinary               string
	SidecarPython                string
	SidecarURL                   string
	SidecarPort                  int
	SidecarToken                 string
	SidecarIdleSeconds           int
	SidecarDisabled              bool
	YtDlpBinary                  string
	AgentReachEnabled            bool
	AgentReachBinary             string
	EgoBrowserBinary             string
	WorkDir                      string
}

func Load(envFile string) Settings {
	fileVals := map[string]string{}
	if envFile == "" {
		envFile = ".env"
	}
	if vals, err := parseDotEnv(envFile); err == nil {
		fileVals = vals
	}
	get := func(key, def string) string {
		if v, ok := os.LookupEnv("OMNISEARCH_" + key); ok {
			return v
		}
		if v, ok := fileVals["OMNISEARCH_"+key]; ok {
			return v
		}
		return def
	}
	getInt := func(key string, def int) int {
		raw := strings.TrimSpace(get(key, ""))
		if raw == "" {
			return def
		}
		if n, err := strconv.Atoi(raw); err == nil {
			return n
		}
		return def
	}
	getFloat := func(key string, def float64) float64 {
		raw := strings.TrimSpace(get(key, ""))
		if raw == "" {
			return def
		}
		if f, err := strconv.ParseFloat(raw, 64); err == nil {
			return f
		}
		return def
	}
	getBool := func(key string, def bool) bool {
		raw := strings.ToLower(strings.TrimSpace(get(key, "")))
		if raw == "" {
			return def
		}
		switch raw {
		case "1", "true", "yes", "on":
			return true
		case "0", "false", "no", "off":
			return false
		}
		return def
	}

	home, _ := os.UserHomeDir()
	wd, _ := os.Getwd()
	runtimeDir := get("RUNTIME_DIR", ".runtime")
	objPath := get("OBJECT_STORE_PATH", ".runtime/objects")
	if objPath == ".runtime/objects" && runtimeDir != ".runtime" {
		objPath = filepath.Join(runtimeDir, "objects")
	}
	profile := strings.ToLower(strings.TrimSpace(get("MCP_PROFILE", "full")))
	if profile != "lite" {
		profile = "full"
	}

	return Settings{
		Env:                         get("ENV", "development"),
		DatabaseURL:                 get("DATABASE_URL", "sqlite:///./omnisearch.db"),
		LogLevel:                    get("LOG_LEVEL", "INFO"),
		APIHost:                     get("API_HOST", "127.0.0.1"),
		APIPort:                     getInt("API_PORT", 8000),
		MCPHost:                     get("MCP_HOST", "127.0.0.1"),
		MCPPort:                     getInt("MCP_PORT", 8010),
		MCPProfile:                  profile,
		ServiceAPIKey:               get("SERVICE_API_KEY", ""),
		GitHubToken:                 get("GITHUB_TOKEN", ""),
		BraveSearchAPIKey:           get("BRAVE_SEARCH_API_KEY", ""),
		OpenAlexAPIKey:              get("OPENALEX_API_KEY", ""),
		PoliteEmail:                 get("POLITE_EMAIL", ""),
		SemanticScholarAPIKey:       get("SEMANTIC_SCHOLAR_API_KEY", ""),
		RedditClientID:              get("REDDIT_CLIENT_ID", ""),
		RedditClientSecret:          get("REDDIT_CLIENT_SECRET", ""),
		RedditUserAgent:             get("REDDIT_USER_AGENT", "OmniSearch/0.1 by qiezixin-peng"),
		GitLabToken:                 get("GITLAB_TOKEN", ""),
		CoreAPIKey:                  get("CORE_API_KEY", ""),
		XBearerToken:                get("X_BEARER_TOKEN", ""),
		YouTubeAPIKey:               get("YOUTUBE_API_KEY", ""),
		RSSHubBaseURL:               get("RSSHUB_BASE_URL", "http://127.0.0.1:1200"),
		RSSHubRoutes:                get("RSSHUB_ROUTES", "/google/news/Top%20stories/hl=en-US&gl=US&ceid=US:en,/reuters/world,/hackernews/index"),
		ModelBaseURL:                get("MODEL_BASE_URL", ""),
		ModelName:                   get("MODEL_NAME", ""),
		ModelAPIKey:                 get("MODEL_API_KEY", ""),
		OtelExporterOTLPEndpoint:    get("OTEL_EXPORTER_OTLP_ENDPOINT", ""),
		ObjectStoreBackend:          get("OBJECT_STORE_BACKEND", "local"),
		ObjectStorePath:             objPath,
		S3EndpointURL:               get("S3_ENDPOINT_URL", ""),
		S3Bucket:                    get("S3_BUCKET", "omnisearch"),
		S3AccessKey:                 get("S3_ACCESS_KEY", ""),
		S3SecretKey:                 get("S3_SECRET_KEY", ""),
		S3Region:                    get("S3_REGION", "us-east-1"),
		RuntimeDir:                  runtimeDir,
		ChromeUserDataDir:           get("CHROME_USER_DATA_DIR", filepath.Join(runtimeDir, "chrome-profile")),
		EgoScriptDir:                get("EGO_SCRIPT_DIR", filepath.Join(runtimeDir, "ego-scripts")),
		EgoFallbackEnabled:          getBool("EGO_FALLBACK_ENABLED", false),
		BrowserHeadless:             getBool("BROWSER_HEADLESS", true),
		BrowserDisableGPU:           getBool("BROWSER_DISABLE_GPU", true),
		BrowserDisableBgDownloads:   getBool("BROWSER_DISABLE_BACKGROUND_DOWNLOADS", true),
		BrowserPoolIdleSeconds:      getFloat("BROWSER_POOL_IDLE_SECONDS", 300.0),
		BrowserPoolMaxSessions:      getInt("BROWSER_POOL_MAX_SESSIONS", 4),
		PatchrightChannel:           get("PATCHRIGHT_CHANNEL", "chrome"),
		CamoufoxEnabled:             getBool("CAMOUFOX_ENABLED", true),
		CamoufoxPython:              get("CAMOUFOX_PYTHON", ".venv-camoufox312/Scripts/python.exe"),
		StickyProxyEnabled:          getBool("STICKY_PROXY_ENABLED", true),
		StickyProxyPort:             getInt("STICKY_PROXY_PORT", 17897),
		StickyProxyControllerPort:   getInt("STICKY_PROXY_CONTROLLER_PORT", 19097),
		ClashVergeConfigDir:         get("CLASH_VERGE_CONFIG_DIR", filepath.Join(home, "AppData", "Roaming", "io.github.clash-verge-rev.clash-verge-rev")),
		MihomoExecutable:            get("MIHOMO_EXECUTABLE", `C:\Program Files\Clash Verge\verge-mihomo.exe`),
		SearchAPITimeoutSeconds:     getFloat("SEARCH_API_TIMEOUT_SECONDS", 20.0),
		SearchBrowserTimeoutSeconds: getFloat("SEARCH_BROWSER_TIMEOUT_SECONDS", 35.0),
		SearchFastTailSeconds:       getFloat("SEARCH_FAST_TAIL_SECONDS", 4.0),
		BrowserGlobalConcurrency:    getInt("BROWSER_GLOBAL_CONCURRENCY", 2),
		SearchCacheTTLSeconds:       getFloat("SEARCH_CACHE_TTL_SECONDS", 900.0),
		SearchCacheMaxEntries:       getInt("SEARCH_CACHE_MAX_ENTRIES", 2048),
		ResearchQueryConcurrency:    getInt("RESEARCH_QUERY_CONCURRENCY", 8),
		AcquisitionConcurrency:      getInt("ACQUISITION_CONCURRENCY", 6),
		KeenableEnabled:             getBool("KEENABLE_ENABLED", true),
		KeenableAPIKey:              get("KEENABLE_API_KEY", ""),
		KeenableBaseURL:             get("KEENABLE_BASE_URL", "https://api.keenable.ai"),
		KeenableAppTitle:            get("KEENABLE_APP_TITLE", "OmniSearch"),
		KeenableFetchEnabled:        getBool("KEENABLE_FETCH_ENABLED", true),
		KeenableTimeoutSeconds:      getFloat("KEENABLE_TIMEOUT_SECONDS", 15.0),
		RustCoreBinary:              get("RUST_CORE_BINARY", ""),
		SidecarPython:               get("SIDECAR_PYTHON", ""),
		SidecarURL:                  get("SIDECAR_URL", ""),
		SidecarPort:                 getInt("SIDECAR_PORT", 18020),
		SidecarToken:                get("SIDECAR_TOKEN", ""),
		SidecarIdleSeconds:          getInt("SIDECAR_IDLE_SECONDS", 900),
		SidecarDisabled:             getBool("SIDECAR_DISABLED", false),
		YtDlpBinary:                 get("YTDLP_BINARY", ""),
		AgentReachEnabled:           getBool("AGENT_REACH_ENABLED", true),
		AgentReachBinary:            get("AGENT_REACH_BINARY", ""),
		EgoBrowserBinary:            get("EGO_BROWSER_BINARY", ""),
		WorkDir:                     wd,
	}
}

func (s Settings) RSSHubRouteList() []string {
	parts := strings.Split(s.RSSHubRoutes, ",")
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		if trimmed := strings.TrimSpace(p); trimmed != "" {
			out = append(out, trimmed)
		}
	}
	return out
}

func parseDotEnv(path string) (map[string]string, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	out := map[string]string{}
	scanner := bufio.NewScanner(f)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		line = strings.TrimPrefix(line, "export ")
		k, v, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		k = strings.TrimSpace(k)
		v = strings.TrimSpace(v)
		if len(v) >= 2 && ((v[0] == '"' && v[len(v)-1] == '"') || (v[0] == '\'' && v[len(v)-1] == '\'')) {
			v = v[1 : len(v)-1]
		}
		out[k] = v
	}
	return out, scanner.Err()
}
