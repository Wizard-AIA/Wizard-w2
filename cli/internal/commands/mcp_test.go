package commands

import (
	"bytes"
	"path/filepath"
	"testing"
)

func TestRunMCPPointsToInitWhenVenvIsMissing(t *testing.T) {
	t.Setenv("WIZARD_PYTHON", "")
	var stderr bytes.Buffer
	env := &Env{VenvDir: filepath.Join(t.TempDir(), "missing"), Err: &stderr}
	code := RunMCP(env, nil)
	if code == 0 {
		t.Fatal("RunMCP unexpectedly succeeded without a Python environment")
	}
	if got, want := stderr.String(), "Wizard Python environment not found. Run `wizard init` first.\n"; got != want {
		t.Fatalf("missing environment hint = %q, want %q", got, want)
	}
}
