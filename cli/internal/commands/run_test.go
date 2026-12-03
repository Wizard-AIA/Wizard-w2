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

func TestRunStreamJSONAndOutputSchema(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/api/session":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"session_id": "sess-stream"})
		case r.Method == http.MethodPost && r.URL.Path == "/api/chat/stream":
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"type\":\"status\",\"content\":\"Thinking\"}\n\n"))
			_, _ = w.Write([]byte("data: {\"type\":\"final\",\"status\":\"completed\",\"response\":\"Total is 42\"}\n\n"))
			_, _ = w.Write([]byte("data: [DONE]\n\n"))
		case r.Method == http.MethodPost && r.URL.Path == "/api/chat":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"status": "completed", "iterations": 1, "response": "42"})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	var out, errBuf bytes.Buffer
	env := &Env{Out: &out, Err: &errBuf}
	schema := `{"type":"object","required":["response","status"],"properties":{"status":{"enum":["completed"]}}}`
	code := RunExecute(env, []string{
		"--url", srv.URL,
		"--goal", "Compute total",
		"--output-format", "stream-json",
		"--output-schema", schema,
	})
	if code != exitcode.OK {
		t.Fatalf("stream-json exit = %d, stderr=%s", code, errBuf.String())
	}
	if !bytes.Contains(out.Bytes(), []byte(`"type":"final"`)) || !bytes.Contains(out.Bytes(), []byte(`"type":"session"`)) {
		t.Fatalf("expected NDJSON events, got: %s", out.String())
	}

	out.Reset()
	errBuf.Reset()
	badSchema := `{"type":"object","required":["missing_required_key"]}`
	code = RunExecute(env, []string{
		"--url", srv.URL,
		"--goal", "Compute total",
		"--json",
		"--output-schema", badSchema,
	})
	if code != exitcode.Failure {
		t.Fatalf("expected Failure on schema mismatch, got %d", code)
	}
}

func TestRunFollowAndWorkflowGate(t *testing.T) {
	var seenLastEventID string
	var gateBody map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/api/workflows/wf-follow/events":
			seenLastEventID = r.Header.Get("Last-Event-ID")
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("id: 4\ndata: {\"type\":\"workflow_snapshot\",\"seq\":4,\"run\":{\"id\":\"wf-follow\",\"status\":\"running\"}}\n\n"))
			_, _ = w.Write([]byte("id: 5\ndata: {\"type\":\"workflow_completed\",\"seq\":5,\"run_id\":\"wf-follow\",\"status\":\"completed\"}\n\n"))
		case r.Method == http.MethodPost && r.URL.Path == "/api/workflows/wf-follow/nodes/approve_1/decide":
			_ = json.NewDecoder(r.Body).Decode(&gateBody)
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "wf-follow", "status": "running"})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	var out, errBuf bytes.Buffer
	env := &Env{Out: &out, Err: &errBuf}
	code := RunFollow(env, []string{
		"--url", srv.URL,
		"--session", "sess-1",
		"--run-id", "wf-follow",
		"--after-seq", "3",
		"--output-format", "stream-json",
	})
	if code != exitcode.OK {
		t.Fatalf("run-follow exit = %d, stderr=%s", code, errBuf.String())
	}
	if seenLastEventID != "3" {
		t.Fatalf("expected Last-Event-ID=3, got %q", seenLastEventID)
	}
	if !bytes.Contains(out.Bytes(), []byte(`"workflow_completed"`)) {
		t.Fatalf("expected completed NDJSON line, got %s", out.String())
	}

	out.Reset()
	errBuf.Reset()
	code = RunWorkflow(env, []string{
		"--url", srv.URL,
		"--session", "sess-1",
		"--run-id", "wf-follow",
		"--node-id", "approve_1",
		"--approve",
		"gate",
	})
	if code != exitcode.OK {
		t.Fatalf("workflow gate exit = %d, stderr=%s", code, errBuf.String())
	}
	if gateBody["approved"] != true || gateBody["resume"] != true {
		t.Fatalf("unexpected gate decision payload: %+v", gateBody)
	}
}

func TestSessionsCommands(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/api/sessions":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"sessions": []map[string]any{
					{"session_id": "s-1", "created_at": 1.0, "last_seen": 2.0, "data_mode": "hybrid", "status": "active", "dataset_count": 1, "message_count": 4},
				},
			})
		case r.Method == http.MethodPost && r.URL.Path == "/api/sessions/s-1/resume":
			_ = json.NewEncoder(w).Encode(map[string]any{"session_id": "s-1", "created_at": 1.0, "last_seen": 3.0, "has_data": true, "data_mode": "hybrid"})
		case r.Method == http.MethodGet && r.URL.Path == "/api/sessions/s-1/export":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"session":   map[string]any{"session_id": "s-1", "created_at": 1.0, "last_seen": 3.0, "has_data": true},
				"messages":  []any{},
				"workflows": []any{},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	var out, errBuf bytes.Buffer
	env := &Env{Out: &out, Err: &errBuf}
	if code := RunSessions(env, []string{"list", "--json", "--url", srv.URL}); code != exitcode.OK || !bytes.Contains(out.Bytes(), []byte("s-1")) {
		t.Fatalf("sessions list failed: code=%d out=%s err=%s", code, out.String(), errBuf.String())
	}
	if !bytes.Contains(out.Bytes(), []byte(`"sessions"`)) {
		t.Fatalf("sessions list --json did not emit JSON: %s", out.String())
	}
	out.Reset()
	if code := RunSessions(env, []string{"--url", srv.URL, "--session", "s-1", "resume"}); code != exitcode.OK || !bytes.Contains(out.Bytes(), []byte("Resumed session s-1")) {
		t.Fatalf("sessions resume failed: code=%d out=%s err=%s", code, out.String(), errBuf.String())
	}
	out.Reset()
	if code := RunSessions(env, []string{"export", "s-1", "--url", srv.URL}); code != exitcode.OK || !bytes.Contains(out.Bytes(), []byte(`"session_id": "s-1"`)) {
		t.Fatalf("sessions export failed: code=%d out=%s err=%s", code, out.String(), errBuf.String())
	}
}

func TestRunExecuteStreamJSONErrorExitsNonZero(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/api/session":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"session_id": "sess-stream-err"})
		case r.Method == http.MethodPost && r.URL.Path == "/api/chat/stream":
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"type\":\"error\",\"content\":\"No dataset is loaded for this session.\",\"code\":\"no_dataset\"}\n\n"))
			_, _ = w.Write([]byte("data: {\"type\":\"result\",\"status\":\"failed\"}\n\n"))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	var out, errBuf bytes.Buffer
	env := &Env{Out: &out, Err: &errBuf}
	code := RunExecute(env, []string{"--url", srv.URL, "--goal", "Analyze", "--output-format", "stream-json"})
	if code != exitcode.Failure {
		t.Fatalf("expected exitcode.Failure on stream error frame, got %d (out=%s err=%s)", code, out.String(), errBuf.String())
	}
}

func TestWorkflowGateNoResumePreservesFalse(t *testing.T) {
	var rawBody []byte
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost && r.URL.Path == "/api/workflows/wf-1/nodes/gate_1/decide" {
			var decoded map[string]any
			_ = json.NewDecoder(r.Body).Decode(&decoded)
			rawBody, _ = json.Marshal(decoded)
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "wf-1", "status": "paused"})
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	defer srv.Close()

	var out, errBuf bytes.Buffer
	env := &Env{Out: &out, Err: &errBuf}
	code := RunWorkflow(env, []string{"--url", srv.URL, "--session", "s-1", "--run-id", "wf-1", "--node-id", "gate_1", "--approve", "--no-resume", "gate"})
	if code != exitcode.OK {
		t.Fatalf("workflow gate --no-resume failed: code=%d err=%s", code, errBuf.String())
	}
	var sent map[string]any
	if err := json.Unmarshal(rawBody, &sent); err != nil {
		t.Fatalf("decode captured payload: %v", err)
	}
	resumeVal, hasResume := sent["resume"]
	if !hasResume || resumeVal != false {
		t.Fatalf("expected explicit resume=false in JSON payload, got %s", string(rawBody))
	}
}

func TestMCPCommandHelpAndValidation(t *testing.T) {
	var out, errBuf bytes.Buffer
	env := &Env{Out: &out, Err: &errBuf}

	if code := RunMCP(env, []string{"--help"}); code != exitcode.OK || !bytes.Contains(out.Bytes(), []byte("wizard mcp [flags]")) {
		t.Fatalf("mcp --help failed: code=%d out=%s err=%s", code, out.String(), errBuf.String())
	}

	out.Reset()
	errBuf.Reset()
	if code := RunMCP(env, []string{"--disclosure", "unsafe"}); code != exitcode.Usage {
		t.Fatalf("expected exitcode.Usage on invalid disclosure, got %d (stderr=%s)", code, errBuf.String())
	}

	errBuf.Reset()
	if code := RunMCP(env, []string{"--session", "s-1", "unexpected-arg"}); code != exitcode.Usage {
		t.Fatalf("expected exitcode.Usage on unexpected positional arg, got %d", code)
	}

	// Valid flags without a configured Python venv must fail with exitcode.Environment.
	errBuf.Reset()
	if code := RunMCP(env, []string{"--session", "s-1", "--disclosure", "schema_only"}); code != exitcode.Environment {
		t.Fatalf("expected exitcode.Environment when venv is absent, got %d (stderr=%s)", code, errBuf.String())
	}
}
