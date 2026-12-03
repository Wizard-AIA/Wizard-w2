package commands

import (
	"bytes"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"

	"wizard/internal/exitcode"
)

// RunExecute runs a headless autonomous analysis turn or workflow against the Wizard API.
func RunExecute(env *Env, args []string) int {
	fs := flag.NewFlagSet("run", flag.ContinueOnError)
	fs.SetOutput(env.Err)
	goal := fs.String("goal", "", "analytical question or goal to execute")
	dataPath := fs.String("data", "", "optional path to dataset file to upload before running")
	mode := fs.String("mode", "auto", "analysis mode: auto, fast, deep, planning")
	useWorkflow := fs.Bool("workflow", false, "run as a durable multi-stage DAG workflow")
	baseURL := fs.String("url", defaultBackendURL(), "Wizard backend base URL")
	apiKey := fs.String("api-key", os.Getenv("WIZARD_API_KEY"), "optional X-API-Key header")
	sessionID := fs.String("session", "", "optional existing X-Session-Id to reuse")
	jsonOut := fs.Bool("json", false, "emit machine-readable JSON output")

	fs.Usage = func() {
		fmt.Fprintln(fs.Output(), "Usage: wizard run --goal \"...\" [flags]")
		fs.PrintDefaults()
	}

	if code, done := parseFlags(env, fs, args); done {
		return code
	}
	if strings.TrimSpace(*goal) == "" {
		if len(fs.Args()) > 0 {
			*goal = strings.Join(fs.Args(), " ")
		} else {
			fmt.Fprintln(env.Err, "wizard run requires --goal \"...\" (see `wizard run --help`).")
			return exitcode.Usage
		}
	}

	client := &http.Client{Timeout: 300 * time.Second}
	root := strings.TrimRight(*baseURL, "/")

	sid := strings.TrimSpace(*sessionID)
	if sid == "" {
		created, err := apiJSON(client, http.MethodPost, root+"/api/session", "", *apiKey, nil)
		if err != nil {
			fmt.Fprintf(env.Err, "Could not create session: %v\n", err)
			return exitcode.Network
		}
		if id, ok := created["session_id"].(string); ok && id != "" {
			sid = id
		} else if id, ok := created["id"].(string); ok && id != "" {
			sid = id
		}
		if sid == "" {
			fmt.Fprintln(env.Err, "Could not create session: server omitted session_id.")
			return exitcode.Failure
		}
	}

	if strings.TrimSpace(*dataPath) != "" {
		if err := uploadDataset(client, root, sid, *apiKey, *dataPath); err != nil {
			fmt.Fprintf(env.Err, "Could not upload dataset %q: %v\n", *dataPath, err)
			return exitcode.Failure
		}
	}

	var result map[string]any
	var err error
	if *useWorkflow {
		result, err = apiJSON(client, http.MethodPost, root+"/api/workflows", sid, *apiKey, map[string]any{
			"name":       "CLI Autonomous Workflow",
			"goal":       *goal,
			"background": false,
		})
	} else {
		result, err = apiJSON(client, http.MethodPost, root+"/api/chat", sid, *apiKey, map[string]any{
			"message": *goal,
			"mode":    *mode,
		})
	}
	if err != nil {
		fmt.Fprintf(env.Err, "Execution failed: %v\n", err)
		return exitcode.Failure
	}

	failed, errMsg := executionFailure(result)
	if *jsonOut {
		enc := json.NewEncoder(env.Out)
		enc.SetIndent("", "  ")
		_ = enc.Encode(result)
		if failed {
			return exitcode.Failure
		}
		return exitcode.OK
	}

	fmt.Fprintf(env.Out, "Session: %s\n", sid)
	if *useWorkflow {
		fmt.Fprintf(env.Out, "Workflow: %v (status=%v)\n", result["id"], result["status"])
		if failed {
			if errMsg != "" {
				fmt.Fprintf(env.Err, "Workflow error: %s\n", errMsg)
			}
			return exitcode.Failure
		}
		return exitcode.OK
	}

	fmt.Fprintf(env.Out, "Status: %v (iterations=%v)\n\n%v\n", result["status"], result["iterations"], result["response"])
	if failed {
		if errMsg != "" {
			fmt.Fprintf(env.Err, "Execution error: %s\n", errMsg)
		}
		return exitcode.Failure
	}
	return exitcode.OK
}

func executionFailure(result map[string]any) (bool, string) {
	status, _ := result["status"].(string)
	errVal, _ := result["error"].(string)
	if errVal != "" {
		return true, errVal
	}
	switch strings.ToLower(strings.TrimSpace(status)) {
	case "error", "failed", "cancelled":
		return true, fmt.Sprintf("status=%s", status)
	default:
		return false, ""
	}
}

func defaultBackendURL() string {
	if v := strings.TrimSpace(os.Getenv("WIZARD_API_URL")); v != "" {
		return v
	}
	return "http://127.0.0.1:8000"
}

func apiJSON(client *http.Client, method, url, sessionID, apiKey string, body any) (map[string]any, error) {
	var reader io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		reader = bytes.NewReader(raw)
	}
	req, err := http.NewRequest(method, url, reader)
	if err != nil {
		return nil, err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if sessionID != "" {
		req.Header.Set("X-Session-Id", sessionID)
	}
	if apiKey != "" {
		req.Header.Set("X-API-Key", apiKey)
	}

	resp, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	rawResp, _ := io.ReadAll(resp.Body)
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, fmt.Errorf("HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(rawResp)))
	}
	var out map[string]any
	if len(rawResp) > 0 {
		if err := json.Unmarshal(rawResp, &out); err != nil {
			return nil, err
		}
	}
	return out, nil
}

func uploadDataset(client *http.Client, root, sessionID, apiKey, filePath string) error {
	f, err := os.Open(filePath)
	if err != nil {
		return err
	}
	defer f.Close()

	var buf bytes.Buffer
	writer := multipart.NewWriter(&buf)
	part, err := writer.CreateFormFile("file", filepath.Base(filePath))
	if err != nil {
		return err
	}
	if _, err := io.Copy(part, f); err != nil {
		return err
	}
	if err := writer.Close(); err != nil {
		return err
	}

	req, err := http.NewRequest(http.MethodPost, root+"/api/datasets", &buf)
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", writer.FormDataContentType())
	req.Header.Set("X-Session-Id", sessionID)
	if apiKey != "" {
		req.Header.Set("X-API-Key", apiKey)
	}
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		rawResp, _ := io.ReadAll(resp.Body)
		return fmt.Errorf("HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(rawResp)))
	}
	return nil
}
