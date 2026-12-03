package commands

import (
	"bufio"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"

	"wizard/internal/exitcode"
)

// RunFollow attaches to a durable workflow run SSE feed until terminal completion.
func RunFollow(env *Env, args []string) int {
	fs := flag.NewFlagSet("run-follow", flag.ContinueOnError)
	fs.SetOutput(env.Err)
	runID := fs.String("run-id", "", "workflow run id to follow")
	sessionID := fs.String("session", "", "X-Session-Id owning the workflow run")
	afterSeq := fs.Int64("after-seq", 0, "resume stream after this sequence cursor")
	outputFormat := fs.String("output-format", "text", "output format: text, json, or stream-json")
	jsonOut := fs.Bool("json", false, "shorthand for --output-format json")
	baseURL := fs.String("url", defaultBackendURL(), "Wizard backend base URL")
	apiKey := fs.String("api-key", defaultAPIKey(), "optional X-API-Key header")

	fs.Usage = func() {
		fmt.Fprintln(fs.Output(), "Usage: wizard run-follow --run-id <id> --session <sid> [flags]")
		fs.PrintDefaults()
	}

	if code, done := parseFlexibleFlags(env, fs, args); done {
		return code
	}
	if strings.TrimSpace(*runID) == "" && len(fs.Args()) > 0 {
		*runID = strings.TrimSpace(fs.Args()[0])
	}
	if strings.TrimSpace(*runID) == "" {
		fmt.Fprintln(env.Err, "wizard run-follow requires --run-id <id>.")
		return exitcode.Usage
	}

	format, err := normalizeOutputFormat(*outputFormat, *jsonOut)
	if err != nil {
		fmt.Fprintln(env.Err, err.Error())
		return exitcode.Usage
	}

	client := &http.Client{Timeout: 0}
	root := strings.TrimRight(*baseURL, "/")

	var lastEvent map[string]any
	err = streamSSE(
		client,
		http.MethodGet,
		fmt.Sprintf("%s/api/workflows/%s/events?after_seq=%d", root, *runID, *afterSeq),
		*sessionID,
		*apiKey,
		*afterSeq,
		nil,
		func(evt map[string]any) {
			lastEvent = evt
			switch format {
			case "stream-json":
				_ = emitNDJSON(env.Out, evt)
			case "text":
				typ, _ := evt["type"].(string)
				seq, _ := evt["seq"]
				if typ == "workflow_snapshot" {
					if runMap, ok := evt["run"].(map[string]any); ok {
						fmt.Fprintf(env.Out, "[seq=%v] snapshot status=%v\n", seq, runMap["status"])
						return
					}
				}
				fmt.Fprintf(env.Out, "[seq=%v] %s\n", seq, typ)
			}
		},
	)
	if err != nil {
		fmt.Fprintf(env.Err, "Failed to follow workflow %s: %v\n", *runID, err)
		return exitcode.Failure
	}

	terminal := lastEvent
	if runObj, ok := lastEvent["run"].(map[string]any); ok {
		terminal = runObj
	}
	if format == "json" {
		_ = emitPrettyJSON(env.Out, lastEvent)
	}
	if failed, msg := executionFailure(terminal); failed {
		if msg != "" && format == "text" {
			fmt.Fprintf(env.Err, "Workflow failed: %s\n", msg)
		}
		return exitcode.Failure
	}
	return exitcode.OK
}

func emitNDJSON(w io.Writer, value any) error {
	raw, err := json.Marshal(value)
	if err != nil {
		return err
	}
	_, err = fmt.Fprintln(w, string(raw))
	return err
}

func emitPrettyJSON(w io.Writer, value any) error {
	enc := json.NewEncoder(w)
	enc.SetIndent("", "  ")
	return enc.Encode(value)
}

func streamSSE(
	client *http.Client,
	method string,
	url string,
	sessionID string,
	apiKey string,
	afterSeq int64,
	body io.Reader,
	onEvent func(map[string]any),
) error {
	req, err := http.NewRequest(method, url, body)
	if err != nil {
		return err
	}
	req.Header.Set("Accept", "text/event-stream")
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if sessionID != "" {
		req.Header.Set("X-Session-Id", sessionID)
	}
	if apiKey != "" {
		req.Header.Set("X-API-Key", apiKey)
	}
	if afterSeq > 0 {
		req.Header.Set("Last-Event-ID", strconv.FormatInt(afterSeq, 10))
	}
	if client.Timeout == 0 {
		client = &http.Client{Timeout: 10 * time.Minute}
	}
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		raw, _ := io.ReadAll(resp.Body)
		return fmt.Errorf("HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(raw)))
	}

	scanner := bufio.NewScanner(resp.Body)
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	var dataLines []string
	var lastID string

	flush := func() bool {
		if len(dataLines) == 0 {
			return false
		}
		payload := strings.TrimSpace(strings.Join(dataLines, "\n"))
		dataLines = nil
		if payload == "" || payload == "[DONE]" {
			return payload == "[DONE]"
		}
		var evt map[string]any
		if err := json.Unmarshal([]byte(payload), &evt); err != nil {
			evt = map[string]any{"type": "raw", "data": payload}
		}
		if _, exists := evt["seq"]; !exists && lastID != "" {
			if n, err := strconv.ParseInt(lastID, 10, 64); err == nil {
				evt["seq"] = n
			}
		}
		lastID = ""
		onEvent(evt)
		return false
	}

	for scanner.Scan() {
		line := strings.TrimRight(scanner.Text(), "\r")
		if line == "" {
			if done := flush(); done {
				return nil
			}
			continue
		}
		if strings.HasPrefix(line, "id:") {
			lastID = strings.TrimSpace(strings.TrimPrefix(line, "id:"))
			continue
		}
		if strings.HasPrefix(line, "data:") {
			dataLines = append(dataLines, strings.TrimSpace(strings.TrimPrefix(line, "data:")))
		}
	}
	flush()
	return scanner.Err()
}
