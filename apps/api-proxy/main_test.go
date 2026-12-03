package main

import "testing"

func TestRewritePathWithNormalisedBase(t *testing.T) {
	// base is whatever normaliseBaseURL produced (always ends in /v1 here).
	cases := []struct {
		name     string
		base     string
		incoming string
		want     string
	}{
		{"gateway /v1, client /v1", "/klzm-ai-proxy/v1", "/v1/chat/completions", "/klzm-ai-proxy/v1/chat/completions"},
		{"gateway /v1, client no /v1", "/klzm-ai-proxy/v1", "/chat/completions", "/klzm-ai-proxy/v1/chat/completions"},
		{"plain /v1, client /v1", "/v1", "/v1/chat/completions", "/v1/chat/completions"},
		{"plain /v1, client no /v1", "/v1", "/chat/completions", "/v1/chat/completions"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := rewritePath(tc.base, tc.incoming)
			if got != tc.want {
				t.Fatalf("rewritePath(%q, %q) = %q, want %q", tc.base, tc.incoming, got, tc.want)
			}
		})
	}
}
