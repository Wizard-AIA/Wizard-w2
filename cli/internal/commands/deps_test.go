package commands

import (
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func TestCloudRequirementsStayLeanAndIncludeDatabasePrimitives(t *testing.T) {
	readRequirements := func(name string) string {
		t.Helper()
		content, err := os.ReadFile(filepath.Join("..", "..", "..", name))
		if err != nil {
			t.Fatal(err)
		}
		return string(content)
	}
	cloud := readRequirements("requirements.txt")
	for _, required := range []string{"duckdb==", "sqlite-vec"} {
		if !strings.Contains(cloud, required) {
			t.Errorf("cloud requirements are missing %q", required)
		}
	}
	for _, forbidden := range []string{"torch", "sentence-transformers", "nvidia-cuda", "scikit-learn", "statsmodels"} {
		for _, line := range strings.Split(cloud, "\n") {
			trimmed := strings.TrimSpace(line)
			if trimmed != "" && !strings.HasPrefix(trimmed, "#") && strings.Contains(strings.ToLower(trimmed), forbidden) {
				t.Errorf("cloud requirements include forbidden heavy dependency %q in %q", forbidden, trimmed)
			}
		}
	}
	local := readRequirements("requirements-local.txt")
	if !strings.Contains(local, "scikit-learn") {
		t.Error("local/full requirements should include the analysis toolkit")
	}
}

// Every provider's client is in requirements.txt, so the lean cloud install
// must not vary with provider or data mode. Local tooling and database drivers
// are opt-in profile additions.
func TestBackendInstallIsTheSameForEveryProvider(t *testing.T) {
	configs := map[string]string{
		"nothing configured": "",
		"ollama":             "API_PROVIDER=ollama\n",
		"anthropic":          "API_PROVIDER=anthropic\n",
		"openai":             "API_PROVIDER=openai\n",
		"gemini":             "API_PROVIDER=gemini\n",
		"custom gateway":     "API_PROVIDER=custom_gateway\n",
		"lmstudio":           "API_PROVIDER=lmstudio\n",
		"hybrid":             "DATA_MODE=hybrid\n",
		"cloud-only":         "DATA_MODE=cloud-only\n",
	}

	var baseline []string
	for name, content := range configs {
		t.Run(name, func(t *testing.T) {
			backendDir := filepath.Join(t.TempDir(), "backend")
			env := newTestEnv(t, backendDir)
			if content != "" {
				writeBackendEnv(t, backendDir, content)
			}

			// The files it installs; the venv's Python path is per-environment, not the point.
			var files []string
			args := backendInstallArgs(env, "cloud", "")
			for i, arg := range args {
				if arg == "-r" && i+1 < len(args) {
					files = append(files, args[i+1])
				}
			}
			if !reflect.DeepEqual(files, []string{"requirements.txt"}) {
				t.Fatalf("%s: installs %v, want requirements.txt only for cloud", name, files)
			}
			if baseline == nil {
				baseline = files
			} else if !reflect.DeepEqual(files, baseline) {
				t.Fatalf("%s: install differs from the other configurations\n got %v\nwant %v", name, files, baseline)
			}
		})
	}
}

func TestBackendInstallProfilesAndOptionalPostgres(t *testing.T) {
	env := &Env{VenvDir: filepath.Join(t.TempDir(), "venv")}
	tests := []struct {
		name           string
		profile        string
		databaseDriver string
		want           []string
	}{
		{"cloud lean", "cloud", "", []string{"requirements.txt"}},
		{"local toolkit", "local", "", []string{"requirements.txt", "requirements-local.txt"}},
		{"full alias", "full", "", []string{"requirements.txt", "requirements-local.txt"}},
		{"postgres extra", "cloud", "postgres", []string{"requirements.txt", "requirements-postgres.txt"}},
		{"local plus postgres", "local", "postgres", []string{"requirements.txt", "requirements-local.txt", "requirements-postgres.txt"}},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			args := backendInstallArgs(env, tt.profile, tt.databaseDriver)
			var files []string
			for i, arg := range args {
				if arg == "-r" && i+1 < len(args) {
					files = append(files, args[i+1])
				}
			}
			if !reflect.DeepEqual(files, tt.want) {
				t.Fatalf("install files = %v, want %v", files, tt.want)
			}
		})
	}
}

func TestUpdateKeepsTheRecordedInstallProfile(t *testing.T) {
	env := &Env{ConfigDir: t.TempDir()}
	if _, _, recorded := loadInstallChoice(env); recorded {
		t.Fatal("nothing has been recorded yet")
	}
	if err := saveInstallChoice(env, "cloud", "postgres"); err != nil {
		t.Fatal(err)
	}
	profile, driver, recorded := loadInstallChoice(env)
	if !recorded || profile != "cloud" || driver != "postgres" {
		t.Fatalf("loadInstallChoice() = %q, %q, %v", profile, driver, recorded)
	}
}
