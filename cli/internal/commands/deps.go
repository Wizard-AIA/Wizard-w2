package commands

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

// backendInstallArgs is the `uv` argument list for the backend's packages. It
// reads nothing from backend/.env: which provider is configured does not change
// what gets installed.
func backendInstallArgs(env *Env, profile, databaseDriver string) []string {
	args := []string{"pip", "install", "--python", env.VenvPython(), "-r", "requirements.txt"}
	if profile == "local" || profile == "full" {
		args = append(args, "-r", "requirements-local.txt")
	}
	if databaseDriver == "postgres" {
		args = append(args, "-r", "requirements-postgres.txt")
	}
	return args
}

// installDependencies runs the same steps `wizard init` and `wizard update`
// both need: a Python venv with the backend's requirements, and a built
// frontend. Shared so update cannot drift from what init actually does.
//
// Provider choice does not change the requirements. The explicit profile
// controls only whether the local analysis toolkit is added; optional drivers
// remain separate so installing a profile never pulls them implicitly.
func installDependencies(env *Env, python ToolCheck) error {
	profile, databaseDriver, recorded := loadInstallChoice(env)
	if !recorded {
		// Installed before profiles existed, which always meant the local
		// toolkit. Updating must keep updating it.
		profile = "full"
	}
	return installDependenciesFor(env, python, profile, databaseDriver)
}

func installChoicePath(env *Env) string { return filepath.Join(env.ConfigDir, "install-profile") }

// loadInstallChoice reads what `wizard init` last installed.
func loadInstallChoice(env *Env) (profile, databaseDriver string, recorded bool) {
	if env.ConfigDir == "" {
		return "", "", false
	}
	raw, err := os.ReadFile(installChoicePath(env))
	if err != nil {
		return "", "", false
	}
	fields := strings.Fields(string(raw))
	if len(fields) == 0 || !validInstallProfile(fields[0]) {
		return "", "", false
	}
	if len(fields) > 1 && fields[1] == "postgres" {
		databaseDriver = fields[1]
	}
	return fields[0], databaseDriver, true
}

func saveInstallChoice(env *Env, profile, databaseDriver string) error {
	if env.ConfigDir == "" {
		return nil
	}
	return os.WriteFile(installChoicePath(env), []byte(strings.TrimSpace(profile+" "+databaseDriver)+"\n"), 0o600)
}

func installDependenciesFor(env *Env, python ToolCheck, profile, databaseDriver string) error {
	if err := ensureVenv(env, python); err != nil {
		return fmt.Errorf("setting up the Python environment: %w", err)
	}

	fmt.Fprintln(env.Out, "\nInstalling backend dependencies (this can take a while the first time)...")
	if err := runStreamed(env, env.RepoRoot, "uv", backendInstallArgs(env, profile, databaseDriver)); err != nil {
		return fmt.Errorf("uv pip install failed: %w", err)
	}

	fmt.Fprintln(env.Out, "\nInstalling frontend dependencies...")
	if err := runStreamed(env, env.FrontendDir, "pnpm", []string{"install", "--frozen-lockfile"}); err != nil {
		return fmt.Errorf("pnpm install failed: %w", err)
	}

	fmt.Fprintln(env.Out, "\nBuilding the frontend (production standalone bundle)...")
	if err := runStreamed(env, env.FrontendDir, "pnpm", []string{"run", "build"}); err != nil {
		return fmt.Errorf("pnpm run build failed: %w", err)
	}
	return nil
}
