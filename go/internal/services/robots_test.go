package services

import "testing"

func TestRobotsPolicy(t *testing.T) {
	for _, tc := range []struct {
		code    int
		path    string
		allowed bool
	}{{403, "/", false}, {404, "/", true}, {200, "/private/file", false}, {200, "/public", true}} {
		err := robotsPolicy(tc.code, "User-agent: *\nDisallow: /private/\n", tc.path)
		if (err == nil) != tc.allowed {
			t.Fatalf("%+v: %v", tc, err)
		}
	}
}
