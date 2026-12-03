package commands

import (
	"encoding/json"
	"flag"
	"fmt"
	"net/http"
	"os"
	"strings"
	"time"

	"wizard/internal/dto"
	"wizard/internal/exitcode"
)

// RunSessions lists, resumes, and exports durable Wizard sessions.
func RunSessions(env *Env, args []string) int {
	fs := flag.NewFlagSet("sessions", flag.ContinueOnError)
	fs.SetOutput(env.Err)
	baseURL := fs.String("url", defaultBackendURL(), "Wizard backend base URL")
	apiKey := fs.String("api-key", defaultAPIKey(), "optional X-API-Key header")
	sessionID := fs.String("session", "", "target session id (for resume and export)")
	limit := fs.Int("limit", 50, "maximum durable sessions to list")
	outPath := fs.String("out", "", "optional output file path for export")
	jsonOut := fs.Bool("json", false, "emit machine-readable JSON output")

	fs.Usage = func() {
		fmt.Fprintln(fs.Output(), "Usage: wizard sessions <list|resume|export> [flags]")
		fs.PrintDefaults()
	}

	if code, done := parseFlexibleFlags(env, fs, args); done {
		return code
	}

	rest := fs.Args()
	if len(rest) == 0 {
		fs.Usage()
		return exitcode.Usage
	}
	action := strings.ToLower(strings.TrimSpace(rest[0]))
	if *sessionID == "" && len(rest) > 1 {
		*sessionID = strings.TrimSpace(rest[1])
	}

	client := &http.Client{Timeout: 30 * time.Second}
	root := strings.TrimRight(*baseURL, "/")

	switch action {
	case "list":
		raw, err := apiRaw(client, http.MethodGet, fmt.Sprintf("%s/api/sessions?limit=%d", root, *limit), "", *apiKey, nil)
		if err != nil {
			fmt.Fprintf(env.Err, "Could not list sessions: %v\n", err)
			return exitcode.Failure
		}
		var resp dto.SessionListResponse
		if err := json.Unmarshal(raw, &resp); err != nil {
			fmt.Fprintf(env.Err, "Could not decode sessions response: %v\n", err)
			return exitcode.Failure
		}
		if *jsonOut {
			_ = emitPrettyJSON(env.Out, resp)
			return exitcode.OK
		}
		if len(resp.Sessions) == 0 {
			fmt.Fprintln(env.Out, "No durable sessions found.")
			return exitcode.OK
		}
		for _, item := range resp.Sessions {
			fmt.Fprintf(
				env.Out,
				"%s  status=%s  mode=%s  datasets=%d  messages=%d\n",
				item.SessionID,
				item.Status,
				item.DataMode,
				item.DatasetCount,
				item.MessageCount,
			)
		}
		return exitcode.OK

	case "resume":
		if strings.TrimSpace(*sessionID) == "" {
			fmt.Fprintln(env.Err, "wizard sessions resume requires --session <id>.")
			return exitcode.Usage
		}
		raw, err := apiRaw(client, http.MethodPost, fmt.Sprintf("%s/api/sessions/%s/resume", root, *sessionID), "", *apiKey, nil)
		if err != nil {
			fmt.Fprintf(env.Err, "Could not resume session %s: %v\n", *sessionID, err)
			return exitcode.Failure
		}
		var resp dto.SessionResponse
		if err := json.Unmarshal(raw, &resp); err != nil {
			fmt.Fprintf(env.Err, "Could not decode session response: %v\n", err)
			return exitcode.Failure
		}
		if *jsonOut {
			_ = emitPrettyJSON(env.Out, resp)
			return exitcode.OK
		}
		fmt.Fprintf(env.Out, "Resumed session %s (data_mode=%s, datasets=%d)\n", resp.SessionID, resp.DataMode, len(resp.Datasets))
		return exitcode.OK

	case "export":
		if strings.TrimSpace(*sessionID) == "" {
			fmt.Fprintln(env.Err, "wizard sessions export requires --session <id>.")
			return exitcode.Usage
		}
		raw, err := apiRaw(client, http.MethodGet, fmt.Sprintf("%s/api/sessions/%s/export", root, *sessionID), "", *apiKey, nil)
		if err != nil {
			fmt.Fprintf(env.Err, "Could not export session %s: %v\n", *sessionID, err)
			return exitcode.Failure
		}
		var bundle dto.SessionExportResponse
		if err := json.Unmarshal(raw, &bundle); err != nil {
			fmt.Fprintf(env.Err, "Could not decode session export response: %v\n", err)
			return exitcode.Failure
		}
		pretty, err := json.MarshalIndent(bundle, "", "  ")
		if err != nil {
			fmt.Fprintf(env.Err, "Could not serialize session export: %v\n", err)
			return exitcode.Failure
		}
		if strings.TrimSpace(*outPath) != "" {
			if err := os.WriteFile(*outPath, append(pretty, '\n'), 0o600); err != nil {
				fmt.Fprintf(env.Err, "Could not write %s: %v\n", *outPath, err)
				return exitcode.Failure
			}
			fmt.Fprintf(env.Out, "Exported session %s to %s\n", *sessionID, *outPath)
			return exitcode.OK
		}
		fmt.Fprintln(env.Out, string(pretty))
		return exitcode.OK

	default:
		fmt.Fprintf(env.Err, "unknown sessions subcommand %q\n", action)
		return exitcode.Usage
	}
}

// parseFlexibleFlags allows declared options before or after positional
// subcommands and IDs. Go's flag parser stops at the first positional token.
func parseFlexibleFlags(env *Env, fs *flag.FlagSet, args []string) (int, bool) {
	var flags, positionals []string
	for i := 0; i < len(args); i++ {
		arg := args[i]
		if arg == "--" {
			positionals = append(positionals, args[i:]...)
			break
		}
		if len(arg) < 2 || arg[0] != '-' {
			positionals = append(positionals, arg)
			continue
		}
		name := strings.TrimLeft(arg, "-")
		if before, _, ok := strings.Cut(name, "="); ok {
			name = before
		}
		flags = append(flags, arg)
		f := fs.Lookup(name)
		if f == nil || strings.Contains(arg, "=") {
			continue
		}
		if boolFlag, ok := f.Value.(interface{ IsBoolFlag() bool }); ok && boolFlag.IsBoolFlag() {
			continue
		}
		if i+1 < len(args) {
			i++
			flags = append(flags, args[i])
		}
	}
	return parseFlags(env, fs, append(flags, positionals...))
}
