package commands

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"

	"wizard/internal/exitcode"
)

func TestRunExecuteHeadlessAgainstMockAPI(t *testing.T) {
	var sawUploadSession, sawWorkflowSession string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/api/session":
			_ = json.NewEncoder(w).Encode(map[string]any{"session_id": "sess-123"})
		case r.Method == http.MethodPost && r.URL.Path == "/api/datasets":
			sawUploadSession = r.Header.Get("X-Session-Id")
			_ = json.NewEncoder(w).Encode(map[string]any{"status": "loaded"})
		case r.Method == http.MethodPost && r.URL.Path == "/api/workflows":
			if r.Header.Get("X-API-Key") != "secret-key" {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			sawWorkflowSession = r.Header.Get("X-Session-Id")
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "wf-abc", "status": "completed"})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	dataFile := filepath.Join(t.TempDir(), "sales.csv")
	if err := os.WriteFile(dataFile, []byte("a,b\n1,2\n"), 0o644); err != nil {
		t.Fatalf("write temp csv: %v", err)
	}

	var out, errBuf bytes.Buffer
	env := &Env{Out: &out, Err: &errBuf}
	code := RunExecute(env, []string{"--url", srv.URL, "--api-key", "secret-key", "--data", dataFile, "--workflow", "--goal", "Analyze sales", "--json"})
	if code != exitcode.OK {
		t.Fatalf("RunExecute exit = %d, stderr=%s", code, errBuf.String())
	}
	if sawUploadSession != "sess-123" || sawWorkflowSession != "sess-123" {
		t.Fatalf("expected shared session sess-123, upload=%q workflow=%q", sawUploadSession, sawWorkflowSession)
	}
	if !bytes.Contains(out.Bytes(), []byte("wf-abc")) {
		t.Fatalf("expected wf-abc in output, got: %s", out.String())
	}
}

func TestRunExecuteJSONFailsOnFailedStatus(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/api/session":
			_ = json.NewEncoder(w).Encode(map[string]any{"session_id": "sess-999"})
		case r.Method == http.MethodPost && r.URL.Path == "/api/workflows":
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "wf-fail", "status": "failed", "error": "boom"})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	var out, errBuf bytes.Buffer
	env := &Env{Out: &out, Err: &errBuf}
	code := RunExecute(env, []string{"--url", srv.URL, "--workflow", "--goal", "Analyze", "--json"})
	if code != exitcode.Failure {
		t.Fatalf("expected Failure on failed workflow JSON, got %d", code)
	}
	if !bytes.Contains(out.Bytes(), []byte("wf-fail")) {
		t.Fatalf("expected JSON body printed before non-zero exit, got: %s", out.String())
	}
}

func TestRunWorkflowCommands(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/workflows":
			_ = json.NewEncoder(w).Encode(map[string]any{"runs": []any{}})
		case "/api/workflows/wf-1/pause":
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "wf-1", "status": "paused"})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	var out, errBuf bytes.Buffer
	env := &Env{Out: &out, Err: &errBuf}
	if code := RunWorkflow(env, []string{"--url", srv.URL, "list"}); code != exitcode.OK {
		t.Fatalf("workflow list exit = %d, stderr=%s", code, errBuf.String())
	}
	out.Reset()
	if code := RunWorkflow(env, []string{"--url", srv.URL, "--run-id", "wf-1", "pause"}); code != exitcode.OK {
		t.Fatalf("workflow pause exit = %d, stderr=%s", code, errBuf.String())
	}
	if !bytes.Contains(out.Bytes(), []byte("paused")) {
		t.Fatalf("expected paused in output, got: %s", out.String())
	}
}
