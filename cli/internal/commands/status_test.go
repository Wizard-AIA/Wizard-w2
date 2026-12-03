package commands

import (
	"bytes"
	"os"
	"strings"
	"testing"

	"wizard/internal/exitcode"
)

func TestResolveStatusBackendURLPrecedence(t *testing.T) {
	const local = "http://127.0.0.1:8123"
	tests := []struct {
		name     string
		explicit string
		flagSet  bool
		env      string
		local    string
		want     string
	}{
		{name: "explicit flag wins", explicit: "https://flag.example", flagSet: true, env: "https://env.example", local: local, want: "https://flag.example"},
		{name: "environment wins over local", env: " https://env.example ", local: local, want: "https://env.example"},
		{name: "local default", local: local, want: local},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := resolveStatusBackendURL(tt.explicit, tt.flagSet, tt.env, tt.local); got != tt.want {
				t.Fatalf("resolveStatusBackendURL() = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestStatusWithoutCheckoutIgnoresDotEnvInWorkingDirectory(t *testing.T) {
	dir := t.TempDir()
	t.Chdir(dir)
	if err := os.WriteFile(".env", []byte("API_PROVIDER=someone-elses\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	var out, errBuf bytes.Buffer
	env := &Env{Out: &out, Err: &errBuf, ConfigDir: dir, RunDir: dir, LogsDir: dir}

	if code := RunStatus(env, []string{"--url", "http://127.0.0.1:1"}); code != exitcode.OK {
		t.Fatalf("status exit = %d: %s", code, errBuf.String())
	}
	if strings.Contains(out.String(), "someone-elses") || strings.Contains(out.String(), "API_PROVIDER:") {
		t.Fatalf("status read a .env that is not Wizard's:\n%s", out.String())
	}
}

func TestStatusUsesWizardAPIURLEnvironment(t *testing.T) {
	const remote = "file:///unsupported"
	t.Setenv("WIZARD_API_URL", remote)
	var out, errBuf bytes.Buffer
	env := &Env{Out: &out, Err: &errBuf, ConfigDir: t.TempDir(), RunDir: t.TempDir(), LogsDir: t.TempDir()}

	if code := RunStatus(env, nil); code != exitcode.OK {
		t.Fatalf("status exit = %d: %s", code, errBuf.String())
	}
	if !strings.Contains(out.String(), "backend at "+remote+":") {
		t.Fatalf("status did not use WIZARD_API_URL:\n%s", out.String())
	}
}
