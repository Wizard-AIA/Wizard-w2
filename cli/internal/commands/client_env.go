package commands

import (
	"fmt"
	"os"

	"wizard/internal/appdir"
)

// NewClientEnv prepares the per-user paths needed by HTTP-only commands
// without requiring a local Wizard checkout. Daemon and install commands must
// continue to use NewEnv, which also resolves backend/ and frontend/.
func NewClientEnv() (*Env, error) {
	runDir, err := appdir.RunDir()
	if err != nil {
		return nil, fmt.Errorf("resolving the Wizard config directory: %w", err)
	}
	logsDir, err := appdir.LogsDir()
	if err != nil {
		return nil, fmt.Errorf("resolving the Wizard config directory: %w", err)
	}
	configDir, err := appdir.ConfigDir()
	if err != nil {
		return nil, fmt.Errorf("resolving the Wizard config directory: %w", err)
	}
	return &Env{
		In:        os.Stdin,
		ConfigDir: configDir,
		RunDir:    runDir,
		LogsDir:   logsDir,
		Out:       os.Stdout,
		Err:       os.Stderr,
	}, nil
}
