// Package commands implements each `wizard` subcommand. Every command
// receives an *Env so paths are resolved once, the same way regardless of
// which subcommand is running.
package commands

import (
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"

	"wizard/internal/appdir"
	"wizard/internal/installkind"
	"wizard/internal/repo"
)

// Env is the resolved set of paths and output streams every command works
// against.
type Env struct {
	RepoRoot    string
	BackendDir  string
	FrontendDir string
	In          io.Reader

	ConfigDir string
	RunDir    string
	LogsDir   string
	VenvDir   string

	Out io.Writer
	Err io.Writer
}

// NewEnv resolves the checkout root (walking up from the working directory,
// see internal/repo) and the platform config directory (see
// internal/appdir), creating the config subdirectories commands need.
func NewEnv() (*Env, error) {
	root, err := repo.Root()
	if err != nil {
		return nil, err
	}

	runDir, err := appdir.RunDir()
	if err != nil {
		return nil, fmt.Errorf("resolving the Wizard config directory: %w", err)
	}
	logsDir, err := appdir.LogsDir()
	if err != nil {
		return nil, fmt.Errorf("resolving the Wizard config directory: %w", err)
	}
	venvDir, err := appdir.VenvDir()
	if err != nil {
		return nil, fmt.Errorf("resolving the Wizard config directory: %w", err)
	}
	configDir, err := appdir.ConfigDir()
	if err != nil {
		return nil, fmt.Errorf("resolving the Wizard config directory: %w", err)
	}

	return &Env{
		RepoRoot:    root,
		BackendDir:  repo.BackendDir(root),
		FrontendDir: repo.FrontendDir(root),
		In:          os.Stdin,
		ConfigDir:   configDir,
		RunDir:      runDir,
		LogsDir:     logsDir,
		VenvDir:     venvDir,
		Out:         os.Stdout,
		Err:         os.Stderr,
	}, nil
}

// adoptInstall points e at the package the running binary belongs to when an
// official layout (installer, Homebrew, Scoop) owns it. repo.Root follows the
// working directory, which is right for `init` and `start` (run them inside the
// checkout you mean), but update and uninstall manage the installation, so they
// must act on it even when the shell happens to be inside some other checkout.
func (e *Env) adoptInstall(info installkind.Info) {
	switch info.Kind {
	case installkind.Direct, installkind.Homebrew, installkind.Scoop:
		if info.Root != "" {
			e.RepoRoot = info.Root
			e.BackendDir = repo.BackendDir(info.Root)
			e.FrontendDir = repo.FrontendDir(info.Root)
		}
	}
}

func (e *Env) DaemonPIDPath() string         { return filepath.Join(e.RunDir, "daemon.pid") }
func (e *Env) BackendPIDPath() string        { return filepath.Join(e.RunDir, "backend.pid") }
func (e *Env) FrontendPIDPath() string       { return filepath.Join(e.RunDir, "frontend.pid") }
func (e *Env) StopSentinelPath() string      { return filepath.Join(e.RunDir, "stop-requested") }
func (e *Env) CrashedMarkerPath() string     { return filepath.Join(e.RunDir, "crashed") }
func (e *Env) DaemonLogPath() string         { return filepath.Join(e.LogsDir, "daemon.log") }
func (e *Env) BackendLogPath() string        { return filepath.Join(e.LogsDir, "backend.log") }
func (e *Env) FrontendLogPath() string       { return filepath.Join(e.LogsDir, "frontend.log") }
func (e *Env) BackendEnvExamplePath() string { return filepath.Join(e.BackendDir, ".env.example") }
func (e *Env) BackendEnvPath() string        { return filepath.Join(e.BackendDir, ".env") }

// VenvPython and VenvUvicorn are executables inside the wizard-managed venv
// -- Scripts\ with a .exe suffix on Windows, bin/ everywhere else, which is
// the one thing about a Python venv layout that is genuinely
// platform-specific. There is no VenvPip: `uv venv` does not seed a pip
// binary into the environment, and installs go through `uv pip install
// --python <VenvPython>` instead (see deps.go).
func (e *Env) VenvPython() string  { return venvExe(e.VenvDir, "python") }
func (e *Env) VenvUvicorn() string { return venvExe(e.VenvDir, "uvicorn") }

// RuntimePython is the interpreter for commands that only run backend code
// (`mcp`, `skills`): WIZARD_PYTHON, else the managed venv, else a checkout's
// own .venv. `init`, `update` and `start` use VenvPython alone, so nothing is
// ever installed into an environment Wizard did not create.
func (e *Env) RuntimePython() (string, bool) {
	var candidates []string
	if configured := strings.TrimSpace(os.Getenv("WIZARD_PYTHON")); configured != "" {
		if resolved, err := exec.LookPath(configured); err == nil {
			return resolved, true
		}
		return configured, false
	}
	candidates = append(candidates, e.VenvPython())
	if e.RepoRoot != "" {
		candidates = append(candidates, venvExe(filepath.Join(e.RepoRoot, ".venv"), "python"))
	}
	for _, candidate := range candidates {
		if _, err := os.Stat(candidate); err == nil {
			return candidate, true
		}
	}
	return e.VenvPython(), false
}

func venvExe(venvDir, name string) string {
	if runtime.GOOS == "windows" {
		return filepath.Join(venvDir, "Scripts", name+".exe")
	}
	return filepath.Join(venvDir, "bin", name)
}

func (e *Env) VenvExists() bool {
	_, err := os.Stat(e.VenvPython())
	return err == nil
}
