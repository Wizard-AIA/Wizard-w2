package commands

import (
	"os"
	"path/filepath"
	"testing"
)

func writeInterpreter(t *testing.T, venvDir string) string {
	t.Helper()
	python := venvExe(venvDir, "python")
	if err := os.MkdirAll(filepath.Dir(python), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(python, []byte("python"), 0o755); err != nil {
		t.Fatal(err)
	}
	return python
}

func TestRuntimePythonOrderAndInstallTarget(t *testing.T) {
	root := t.TempDir()
	env := &Env{RepoRoot: filepath.Join(root, "repo"), VenvDir: filepath.Join(root, "config", "venv")}
	t.Setenv("WIZARD_PYTHON", "")

	if _, ok := env.RuntimePython(); ok {
		t.Fatal("no interpreter exists yet")
	}
	checkout := writeInterpreter(t, filepath.Join(env.RepoRoot, ".venv"))
	if got, ok := env.RuntimePython(); !ok || got != checkout {
		t.Fatalf("RuntimePython() = %q, %v; want the checkout venv", got, ok)
	}
	// A developer's .venv must never become the place `init` installs into.
	if env.VenvExists() || env.VenvPython() == checkout {
		t.Fatalf("install target leaked to the checkout venv: %q", env.VenvPython())
	}
	managed := writeInterpreter(t, env.VenvDir)
	if got, _ := env.RuntimePython(); got != managed {
		t.Fatalf("RuntimePython() = %q; want the managed venv", got)
	}
	explicit := writeInterpreter(t, filepath.Join(root, "explicit"))
	t.Setenv("WIZARD_PYTHON", explicit)
	if got, ok := env.RuntimePython(); !ok || got != explicit {
		t.Fatalf("RuntimePython() = %q, %v; want WIZARD_PYTHON", got, ok)
	}
}
