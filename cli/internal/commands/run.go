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
	apiKey := fs.String("api-key", defaultAPIKey(), "optional X-API-Key header")
	sessionID := fs.String("session", "", "optional existing X-Session-Id to reuse")
	outputFormat := fs.String("output-format", "text", "output format: text, json, or stream-json")
	outputSchema := fs.String("output-schema", "", "optional path or inline JSON schema to validate JSON output")
	jsonOut := fs.Bool("json", false, "emit machine-readable JSON output")

	fs.Usage = func() {
		fmt.Fprintln(fs.Output(), "Usage: wizard run --goal \"...\" [flags]")
		fs.PrintDefaults()
	}

	if code, done := parseFlexibleFlags(env, fs, args); done {
		return code
	}
	format, err := normalizeOutputFormat(*outputFormat, *jsonOut)
	if err != nil {
		fmt.Fprintln(env.Err, err.Error())
		return exitcode.Usage
	}
	var loadedSchema map[string]any
	if strings.TrimSpace(*outputSchema) != "" {
		loadedSchema, err = loadJSONSchema(*outputSchema)
		if err != nil {
			fmt.Fprintf(env.Err, "Invalid --output-schema: %v\n", err)
			return exitcode.Usage
		}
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
		if format == "stream-json" {
			_ = emitNDJSON(env.Out, map[string]any{"type": "session", "session_id": sid})
		}
	}

	if strings.TrimSpace(*dataPath) != "" {
		if err := uploadDataset(client, root, sid, *apiKey, *dataPath); err != nil {
			fmt.Fprintf(env.Err, "Could not upload dataset %q: %v\n", *dataPath, err)
			return exitcode.Failure
		}
		if format == "stream-json" {
			_ = emitNDJSON(env.Out, map[string]any{"type": "dataset_uploaded", "session_id": sid, "path": *dataPath})
		}
	}

	var result map[string]any
	if format == "stream-json" {
		if *useWorkflow {
			createdWF, err := apiJSON(client, http.MethodPost, root+"/api/workflows", sid, *apiKey, map[string]any{
				"name":       "CLI Autonomous Workflow",
				"goal":       *goal,
				"background": true,
			})
			if err != nil {
				fmt.Fprintf(env.Err, "Workflow creation failed: %v\n", err)
				return exitcode.Failure
			}
			_ = emitNDJSON(env.Out, map[string]any{"type": "workflow_created", "run": createdWF})
			wfID, _ := createdWF["id"].(string)
			result = createdWF
			if wfID != "" {
				streamClient := &http.Client{Timeout: 0}
				err = streamSSE(
					streamClient,
					http.MethodGet,
					fmt.Sprintf("%s/api/workflows/%s/events", root, wfID),
					sid,
					*apiKey,
					0,
					nil,
					func(evt map[string]any) {
						_ = emitNDJSON(env.Out, evt)
						if runObj, ok := evt["run"].(map[string]any); ok {
							result = runObj
						} else if st, ok := evt["status"].(string); ok {
							result["status"] = st
							if errStr, ok := evt["error"].(string); ok && errStr != "" {
								result["error"] = errStr
							}
						}
					},
				)
				if err != nil {
					fmt.Fprintf(env.Err, "Workflow stream failed: %v\n", err)
					return exitcode.Failure
				}
			}
		} else {
			payload, err := json.Marshal(map[string]any{
				"message": *goal,
				"mode":    *mode,
			})
			if err != nil {
				fmt.Fprintf(env.Err, "Could not encode request: %v\n", err)
				return exitcode.Failure
			}
			streamClient := &http.Client{Timeout: 0}
			var streamErrEvt map[string]any
			err = streamSSE(
				streamClient,
				http.MethodPost,
				root+"/api/chat/stream",
				sid,
				*apiKey,
				0,
				bytes.NewReader(payload),
				func(evt map[string]any) {
					_ = emitNDJSON(env.Out, evt)
					typ, _ := evt["type"].(string)
					if typ == "error" {
						streamErrEvt = evt
						result = evt
					} else if typ == "final" || typ == "result" || result == nil {
						if streamErrEvt == nil {
							result = evt
						} else if st, _ := evt["status"].(string); strings.EqualFold(st, "failed") || strings.EqualFold(st, "error") {
							result = evt
						}
					}
				},
			)
			if err != nil {
				fmt.Fprintf(env.Err, "Streaming execution failed: %v\n", err)
				return exitcode.Failure
			}
			if streamErrEvt != nil {
				if failed, _ := executionFailure(result); !failed {
					result = streamErrEvt
				}
			}
		}
		if loadedSchema != nil {
			if err := validateValueAgainstSchema(result, loadedSchema, "$"); err != nil {
				fmt.Fprintf(env.Err, "Output schema validation failed: %v\n", err)
				return exitcode.Failure
			}
		}
		if failed, _ := executionFailure(result); failed {
			return exitcode.Failure
		}
		return exitcode.OK
	}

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
	if loadedSchema != nil {
		if err := validateValueAgainstSchema(result, loadedSchema, "$"); err != nil {
			fmt.Fprintf(env.Err, "Output schema validation failed: %v\n", err)
			return exitcode.Failure
		}
	}

	failed, errMsg := executionFailure(result)
	if format == "json" {
		_ = emitPrettyJSON(env.Out, result)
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

func defaultAPIKey() string {
	return os.Getenv("WIZARD_API_KEY")
}

func normalizeOutputFormat(raw string, jsonFlag bool) (string, error) {
	if jsonFlag && strings.EqualFold(strings.TrimSpace(raw), "text") {
		return "json", nil
	}
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "", "text":
		return "text", nil
	case "json":
		return "json", nil
	case "stream-json":
		return "stream-json", nil
	default:
		return "", fmt.Errorf("invalid --output-format %q (expected text, json, or stream-json)", raw)
	}
}

func loadJSONSchema(spec string) (map[string]any, error) {
	trimmed := strings.TrimSpace(spec)
	var rawBytes []byte
	if strings.HasPrefix(trimmed, "{") {
		rawBytes = []byte(trimmed)
	} else {
		data, err := os.ReadFile(trimmed)
		if err != nil {
			return nil, err
		}
		rawBytes = data
	}
	var parsed map[string]any
	if err := json.Unmarshal(rawBytes, &parsed); err != nil {
		return nil, err
	}
	return parsed, nil
}

func validateValueAgainstSchema(val any, schema map[string]any, path string) error {
	if expectedType, ok := schema["type"].(string); ok && expectedType != "" {
		if !matchesJSONType(val, expectedType) {
			return fmt.Errorf("%s: expected type %s", path, expectedType)
		}
	}
	if enumVals, ok := schema["enum"].([]any); ok && len(enumVals) > 0 {
		matched := false
		for _, item := range enumVals {
			if fmt.Sprintf("%v", item) == fmt.Sprintf("%v", val) {
				matched = true
				break
			}
		}
		if !matched {
			return fmt.Errorf("%s: value %v not in enum %v", path, val, enumVals)
		}
	}
	obj, isObj := val.(map[string]any)
	if isObj {
		if reqRaw, ok := schema["required"].([]any); ok {
			for _, field := range reqRaw {
				name, _ := field.(string)
				if name == "" {
					continue
				}
				if _, exists := obj[name]; !exists {
					return fmt.Errorf("%s.%s: missing required field", path, name)
				}
			}
		}
		if props, ok := schema["properties"].(map[string]any); ok {
			for key, subRaw := range props {
				subSchema, ok := subRaw.(map[string]any)
				if !ok {
					continue
				}
				if child, exists := obj[key]; exists {
					if err := validateValueAgainstSchema(child, subSchema, path+"."+key); err != nil {
						return err
					}
				}
			}
		}
	}
	return nil
}

func matchesJSONType(val any, expected string) bool {
	switch expected {
	case "object":
		_, ok := val.(map[string]any)
		return ok
	case "array":
		_, ok := val.([]any)
		return ok
	case "string":
		_, ok := val.(string)
		return ok
	case "boolean":
		_, ok := val.(bool)
		return ok
	case "number":
		_, ok := val.(float64)
		return ok
	case "integer":
		num, ok := val.(float64)
		return ok && num == float64(int64(num))
	default:
		return true
	}
}

func executionFailure(result map[string]any) (bool, string) {
	if result == nil {
		return false, ""
	}
	errVal, _ := result["error"].(string)
	if errVal != "" {
		return true, errVal
	}
	status, _ := result["status"].(string)
	switch strings.ToLower(strings.TrimSpace(status)) {
	case "error", "failed", "cancelled":
		return true, fmt.Sprintf("status=%s", status)
	}
	typ, _ := result["type"].(string)
	switch strings.ToLower(strings.TrimSpace(typ)) {
	case "error", "workflow_failed", "workflow_cancelled":
		for _, key := range []string{"content", "message", "code"} {
			if msg, _ := result[key].(string); strings.TrimSpace(msg) != "" {
				return true, msg
			}
		}
		return true, fmt.Sprintf("type=%s", typ)
	}
	return false, ""
}

func defaultBackendURL() string {
	if v := strings.TrimSpace(os.Getenv("WIZARD_API_URL")); v != "" {
		return v
	}
	return "http://127.0.0.1:8000"
}

func apiRaw(client *http.Client, method, url, sessionID, apiKey string, body any) ([]byte, error) {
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
	return rawResp, nil
}

func apiJSON(client *http.Client, method, url, sessionID, apiKey string, body any) (map[string]any, error) {
	rawResp, err := apiRaw(client, method, url, sessionID, apiKey, body)
	if err != nil {
		return nil, err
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
