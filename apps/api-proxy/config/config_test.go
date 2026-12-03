package config

import "testing"

func TestNormaliseBaseURL(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want string
	}{
		{"bare host", "https://api.deepseek.com", "https://api.deepseek.com/v1"},
		{"trailing slash", "https://api.deepseek.com/", "https://api.deepseek.com/v1"},
		{"already /v1", "https://api.deepseek.com/v1", "https://api.deepseek.com/v1"},
		{"already /v1 with trailing slash", "https://api.deepseek.com/v1/", "https://api.deepseek.com/v1"},
		{"gateway base path, no /v1", "https://e.cnpc.com.cn/klzm-ai-proxy", "https://e.cnpc.com.cn/klzm-ai-proxy/v1"},
		{"gateway base path, trailing slash", "https://e.cnpc.com.cn/klzm-ai-proxy/", "https://e.cnpc.com.cn/klzm-ai-proxy/v1"},
		{"gateway base path, already /v1", "https://e.cnpc.com.cn/klzm-ai-proxy/v1", "https://e.cnpc.com.cn/klzm-ai-proxy/v1"},
		{"gateway base path, /v1 trailing slash", "https://e.cnpc.com.cn/klzm-ai-proxy/v1/", "https://e.cnpc.com.cn/klzm-ai-proxy/v1"},
		{"host with port", "http://127.0.0.1:8080", "http://127.0.0.1:8080/v1"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := normaliseBaseURL(tc.in)
			if got != tc.want {
				t.Fatalf("normaliseBaseURL(%q) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}
}
