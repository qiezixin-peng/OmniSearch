package providers

import (
	"net/url"
	"strings"

	"omnisearch/internal/fetchers"
)

// Access gates are terminal documents too. Waiting for a result heading on
// those pages would consume the entire navigation budget and mask the cause.
const googleReadySelector = `a h3, #search, #rso, #captcha-form, #recaptcha, form[action*="/sorry/"], form[action*="consent.google."]`

func googleAccessFailure(doc fetchers.FetchedDocument) *ProviderError {
	if doc.StatusCode == 429 {
		return NewProviderError("RATE_LIMITED", "Google returned HTTP 429", true)
	}
	if doc.StatusCode == 403 {
		return NewProviderError("ACCESS_DENIED", "Google returned HTTP 403", false)
	}
	if u, err := url.Parse(doc.FinalURL); err == nil {
		host := strings.ToLower(u.Hostname())
		if (googleHost(host) && strings.HasPrefix(u.Path, "/sorry/")) || host == "sorry.google.com" {
			return NewProviderError("VERIFICATION_REQUIRED", "Google requested traffic verification", false)
		}
		if host == "consent.google.com" || host == "consent.google.co.jp" {
			return NewProviderError("CONSENT_REQUIRED", "Google requires consent", false)
		}
	}
	return nil
}
