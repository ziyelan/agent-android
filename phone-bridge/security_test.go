package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestDispatchAllowlist(t *testing.T) {
	// Allowed subcommand
	out, stderr, rc := executeCommand([]string{"version"}, "")
	if rc != 0 || stderr != "" || !strings.Contains(out, `"ok": true`) {
		t.Fatalf("expected version to succeed, got rc=%d out=%q err=%q", rc, out, stderr)
	}

	// Prefix compatibility
	out, stderr, rc = executeCommand([]string{"phone-remote", "version"}, "")
	if rc != 0 || stderr != "" || !strings.Contains(out, `"ok": true`) {
		t.Fatalf("expected prefixed version to succeed, got rc=%d out=%q err=%q", rc, out, stderr)
	}

	// Disallowed shell commands must be rejected with exit code 126
	for _, bad := range [][]string{
		{"sh", "-c", "id"},
		{"bash"},
		{"su", "-c", "id"},
		{"rm", "-rf", "/tmp/x"},
		{"curl", "https://example.com"},
	} {
		_, errOut, code := executeCommand(bad, "")
		if code != 126 || !strings.Contains(errOut, "REJECTED") {
			t.Fatalf("expected command %v to be rejected with 126, got code=%d err=%q", bad, code, errOut)
		}
	}
}

func TestRedactArgv(t *testing.T) {
	redacted := redactArgv([]string{"phone-remote", "set-value", "-t", "@e3", "SuperSecret123"})
	joined := strings.Join(redacted, " ")
	if strings.Contains(joined, "SuperSecret123") {
		t.Fatalf("expected secret text to be redacted, got %v", redacted)
	}
	if !strings.Contains(joined, "<redacted:14chars>") || !strings.Contains(joined, "@e3") {
		t.Fatalf("unexpected redacted argv: %v", redacted)
	}

	clip := redactArgv([]string{"clipboard", "set", "token-xyz"})
	if strings.Contains(strings.Join(clip, " "), "token-xyz") {
		t.Fatalf("expected clipboard text to be redacted, got %v", clip)
	}
}

func TestFSReadSensitivePathBlocking(t *testing.T) {
	tmp := t.TempDir()
	okFile := filepath.Join(tmp, "diag.log")
	if err := os.WriteFile(okFile, []byte("hello world"), 0600); err != nil {
		t.Fatal(err)
	}

	// Regular diagnostic file is readable
	res, err := doFSCat(okFile, 0, 1024, false)
	if err != nil {
		t.Fatalf("expected diag.log to be readable, got err: %v", err)
	}
	if res["content"] != "hello world" {
		t.Fatalf("unexpected content: %v", res["content"])
	}

	// Sensitive credential files must be blocked by cat and stat
	for _, name := range []string{"host_ed25519_key", "authorized_keys", "id_ed25519", "id_rsa"} {
		fp := filepath.Join(tmp, name)
		if err := os.WriteFile(fp, []byte("PRIVATE"), 0600); err != nil {
			t.Fatal(err)
		}
		if _, err := doFSCat(fp, 0, 1024, false); err == nil {
			t.Fatalf("expected doFSCat(%s) to be blocked", name)
		}
		if _, err := doFSStat(fp); err == nil {
			t.Fatalf("expected doFSStat(%s) to be blocked", name)
		}
	}

	// Path traversal to sensitive file must also be blocked
	sub := filepath.Join(tmp, "sub")
	if err := os.MkdirAll(sub, 0700); err != nil {
		t.Fatal(err)
	}
	traversal := filepath.Join(sub, "..", "host_ed25519_key")
	if _, err := doFSCat(traversal, 0, 1024, false); err == nil {
		t.Fatalf("expected traversal path %s to be blocked", traversal)
	}

	// doFSFind should omit sensitive files from results
	findRes, err := doFSFind(tmp, "", 3, 100)
	if err != nil {
		t.Fatalf("doFSFind failed: %v", err)
	}
	matches, _ := findRes["matches"].([]string)
	for _, m := range matches {
		base := filepath.Base(m)
		if base == "host_ed25519_key" || base == "authorized_keys" || base == "id_rsa" || base == "id_ed25519" {
			t.Fatalf("expected sensitive file %s to be filtered from find matches", m)
		}
	}
}
