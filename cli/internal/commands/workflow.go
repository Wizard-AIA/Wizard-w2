package commands

import (
	"flag"
	"fmt"
	"net/http"
	"strings"
	"time"

	"wizard/internal/dto"
	"wizard/internal/exitcode"
)

// RunWorkflow inspects and controls autonomous DAG workflows and sub-agent swarms.
func RunWorkflow(env *Env, args []string) int {
	fs := flag.NewFlagSet("workflow", flag.ContinueOnError)
	fs.SetOutput(env.Err)
	baseURL := fs.String("url", defaultBackendURL(), "Wizard backend base URL")
	apiKey := fs.String("api-key", defaultAPIKey(), "optional X-API-Key header")
	sessionID := fs.String("session", "", "X-Session-Id for the target session")
	runID := fs.String("run-id", "", "workflow run id (for status, pause, resume, cancel, gate)")
	nodeID := fs.String("node-id", "", "paused workflow node id (for gate, approve, deny)")
	approveFlag := fs.Bool("approve", false, "approve a paused gate node")
	denyFlag := fs.Bool("deny", false, "deny a paused gate node")
	noResume := fs.Bool("no-resume", false, "record gate decision without resuming immediately")
	jsonOut := fs.Bool("json", false, "emit machine-readable JSON output")

	fs.Usage = func() {
		fmt.Fprintln(fs.Output(), "Usage: wizard workflow <list|status|pause|resume|cancel|swarm|gate|approve|deny> [flags]")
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
	action := strings.ToLower(rest[0])
	if *runID == "" && len(rest) > 1 {
		*runID = rest[1]
	}
	if *nodeID == "" && len(rest) > 2 {
		*nodeID = rest[2]
	}

	client := &http.Client{Timeout: 30 * time.Second}
	root := strings.TrimRight(*baseURL, "/")

	var (
		method string
		path   string
		reqObj any
	)
	switch action {
	case "list":
		method, path = http.MethodGet, "/api/workflows"
	case "swarm":
		method, path = http.MethodGet, "/api/workflows/swarm/tree"
	case "status":
		if *runID == "" {
			fmt.Fprintln(env.Err, "wizard workflow status requires --run-id <id>.")
			return exitcode.Usage
		}
		method, path = http.MethodGet, "/api/workflows/"+*runID
	case "pause", "resume", "cancel":
		if *runID == "" {
			fmt.Fprintf(env.Err, "wizard workflow %s requires --run-id <id>.\n", action)
			return exitcode.Usage
		}
		method, path = http.MethodPost, fmt.Sprintf("/api/workflows/%s/%s", *runID, action)
	case "gate", "approve", "deny":
		if *runID == "" || *nodeID == "" {
			fmt.Fprintf(env.Err, "wizard workflow %s requires --run-id <id> and --node-id <node>.\n", action)
			return exitcode.Usage
		}
		if action == "gate" && *approveFlag == *denyFlag {
			fmt.Fprintln(env.Err, "wizard workflow gate requires either --approve or --deny.")
			return exitcode.Usage
		}
		approved := action == "approve" || *approveFlag
		resume := !*noResume
		background := true
		method = http.MethodPost
		path = fmt.Sprintf("/api/workflows/%s/nodes/%s/decide", *runID, *nodeID)
		reqObj = dto.WorkflowGateDecisionRequest{
			Approved:   approved,
			Resume:     &resume,
			Background: &background,
		}
	default:
		fmt.Fprintf(env.Err, "unknown workflow subcommand %q\n", action)
		return exitcode.Usage
	}

	res, err := apiJSON(client, method, root+path, *sessionID, *apiKey, reqObj)
	if err != nil {
		fmt.Fprintf(env.Err, "Workflow request failed: %v\n", err)
		return exitcode.Failure
	}
	if *jsonOut {
		_ = emitPrettyJSON(env.Out, res)
		return exitcode.OK
	}
	_ = emitPrettyJSON(env.Out, res)
	return exitcode.OK
}
