package commands

import (
	"errors"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"strings"

	"wizard/internal/exitcode"
)

type stringListFlag []string

func (s *stringListFlag) String() string {
	return strings.Join(*s, ",")
}

func (s *stringListFlag) Set(val string) error {
	for _, part := range strings.Split(val, ",") {
		trimmed := strings.TrimSpace(part)
		if trimmed != "" {
			*s = append(*s, trimmed)
		}
	}
	return nil
}

// RunMCP launches the bounded local stdio MCP server (`src.core.mcp.stdio_server`)
// restricted to explicitly pre-authorized session, dataset, and run IDs.
func RunMCP(env *Env, args []string) int {
	fs := flag.NewFlagSet("mcp", flag.ContinueOnError)
	var sessions stringListFlag
	var allowDatasets stringListFlag
	var allowRuns stringListFlag
	var allowAnalyze bool
	var disclosure string

	fs.Var(&sessions, "session", "Pre-authorized session ID (repeatable or comma-separated)")
	fs.Var(&allowDatasets, "allow-dataset", "Pre-authorized dataset name or generation_id (repeatable or comma-separated)")
	fs.Var(&allowRuns, "allow-run", "Pre-authorized run or message ID (repeatable or comma-separated)")
	fs.BoolVar(&allowAnalyze, "allow-analyze", false, "Allow external MCP client to submit durable workflows")
	fs.StringVar(&disclosure, "disclosure", "schema_only", "External disclosure trust level: schema_only or full")

	fs.Usage = func() {
		fmt.Fprintln(fs.Output(), "Usage: wizard mcp [flags]")
		fmt.Fprintln(fs.Output(), "\nRun the bounded local stdio MCP server (JSON-RPC 2.0 over stdin/stdout).")
		fmt.Fprintln(fs.Output(), "All session, dataset, and run IDs are denied by default unless pre-authorized.")
		fmt.Fprintln(fs.Output(), "\nFlags:")
		fs.PrintDefaults()
	}

	if code, done := parseFlags(env, fs, args); done {
		return code
	}
	if code, done := rejectArgs(env, "mcp", fs.Args()); done {
		return code
	}

	if disclosure != "schema_only" && disclosure != "full" {
		fmt.Fprintf(env.Err, "wizard mcp: invalid --disclosure %q (must be 'schema_only' or 'full')\n", disclosure)
		return exitcode.Usage
	}

	python, found := env.RuntimePython()
	if !found {
		fmt.Fprintln(env.Err, "Wizard Python environment not found. Run `wizard init` first.")
		return exitcode.Environment
	}

	pyArgs := []string{"-m", "src.core.mcp.stdio_server", "--disclosure", disclosure}
	for _, s := range sessions {
		pyArgs = append(pyArgs, "--session", s)
	}
	for _, d := range allowDatasets {
		pyArgs = append(pyArgs, "--allow-dataset", d)
	}
	for _, r := range allowRuns {
		pyArgs = append(pyArgs, "--allow-run", r)
	}
	if allowAnalyze {
		pyArgs = append(pyArgs, "--allow-analyze")
	}

	cmd := exec.Command(python, pyArgs...)
	cmd.Dir = env.BackendDir
	cmd.Stdin = os.Stdin
	cmd.Stdout = env.Out
	cmd.Stderr = env.Err
	if err := cmd.Run(); err != nil {
		var exitErr *exec.ExitError
		if errors.As(err, &exitErr) {
			return exitErr.ExitCode()
		}
		fmt.Fprintf(env.Err, "wizard mcp failed: %v\n", err)
		return exitcode.Failure
	}
	return exitcode.OK
}
