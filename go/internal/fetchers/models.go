package fetchers

import "time"

type FetchMode string

const (
	ModeHTTP          FetchMode = "http"
	ModeChromeManaged FetchMode = "chrome_managed"
	ModeChromeCDP     FetchMode = "chrome_cdp"
	ModeEgoBrowser    FetchMode = "ego_browser"
	ModeFirecrawl     FetchMode = "firecrawl"
)

type FetchRequest struct {
	URL                string    `json:"url"`
	Mode               FetchMode `json:"mode"`
	TimeoutMS          int       `json:"timeout_ms"`
	MaxBytes           int       `json:"max_bytes"`
	CSSSelector        string    `json:"css_selector,omitempty"`
	MainContentOnly    bool      `json:"main_content_only"`
	Locale             string    `json:"locale,omitempty"`
	Retries            int       `json:"retries"`
	RetryDelayMS       int       `json:"retry_delay_ms"`
	ChromeUserDataDir  string    `json:"chrome_user_data_dir,omitempty"`
	CDPURL             string    `json:"cdp_url,omitempty"`
	CDPNewContext      bool      `json:"cdp_new_context"`
	EgoTaskSpaceID     *int      `json:"ego_task_space_id,omitempty"`
	EgoTaskName        string    `json:"ego_task_name,omitempty"`
	SolveCloudflare    bool      `json:"solve_cloudflare"`
	BlockAds           bool      `json:"block_ads"`
	DisableResources   bool      `json:"disable_resources"`
	LoadDOM            bool      `json:"load_dom"`
	NetworkIdle        bool      `json:"network_idle"`
	HideCanvas         bool      `json:"hide_canvas"`
	BlockWebRTC        bool      `json:"block_webrtc"`
	AllowWebGL         bool      `json:"allow_webgl"`
	PierceShadow       bool      `json:"pierce_shadow"`
	Headless           bool      `json:"headless"`
	WaitSelector       string    `json:"wait_selector,omitempty"`
	WaitAfterLoadMS    int       `json:"wait_after_load_ms"`
	ProxyURL           string    `json:"proxy_url,omitempty"`
	BypassSystemProxy  bool      `json:"bypass_system_proxy"`
}

type FetchedDocument struct {
	URL         string         `json:"url"`
	FinalURL    string         `json:"final_url"`
	Mode        FetchMode      `json:"mode"`
	StatusCode  int            `json:"status_code"`
	ContentType string         `json:"content_type,omitempty"`
	Markdown    string         `json:"markdown"`
	RawHTML     string         `json:"raw_html,omitempty"`
	RawBytes    []byte         `json:"-"`
	FetchedAt   time.Time      `json:"fetched_at"`
	Metadata    map[string]any `json:"metadata"`
}
