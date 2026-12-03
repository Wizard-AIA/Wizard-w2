package commands

import (
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

func TestStopVerifiedPIDsKillsOnlyLiveRecordedWizardProcesses(t *testing.T) {
	backend := filepath.Join(t.TempDir(), "backend.pid")
	frontend := filepath.Join(t.TempDir(), "frontend.pid")
	for _, path := range []string{backend, frontend} {
		if err := os.WriteFile(path, []byte("123\nidentity"), 0o600); err != nil {
			t.Fatal(err)
		}
	}

	var checked, killed []int
	paths := map[string]int{backend: 123, frontend: 456}
	stopped, err := stopVerifiedPIDs(
		[]string{backend, frontend},
		func(path string) (int, bool) {
			checked = append(checked, paths[path])
			return paths[path], path == backend
		},
		func(pid int) error {
			killed = append(killed, pid)
			return nil
		},
	)
	if err != nil || stopped != 1 {
		t.Fatalf("stopVerifiedPIDs() = (%d, %v), want (1, nil)", stopped, err)
	}
	if !reflect.DeepEqual(checked, []int{123, 456}) || !reflect.DeepEqual(killed, []int{123}) {
		t.Fatalf("checked=%v killed=%v, want both checked and only verified PID killed", checked, killed)
	}
	for _, path := range []string{backend, frontend} {
		if _, err := os.Stat(path); !os.IsNotExist(err) {
			t.Errorf("stale PID record %s remains: %v", path, err)
		}
	}
}

func TestStopVerifiedPIDsKeepsRecordWhenKillFails(t *testing.T) {
	path := filepath.Join(t.TempDir(), "backend.pid")
	if err := os.WriteFile(path, []byte("123\nidentity"), 0o600); err != nil {
		t.Fatal(err)
	}
	wantErr := errors.New("permission denied")
	stopped, err := stopVerifiedPIDs(
		[]string{path},
		func(string) (int, bool) { return 123, true },
		func(int) error { return wantErr },
	)
	if stopped != 0 || !errors.Is(err, wantErr) {
		t.Fatalf("stopVerifiedPIDs() = (%d, %v), want (0, permission denied)", stopped, err)
	}
	if _, statErr := os.Stat(path); statErr != nil {
		t.Fatalf("PID record removed after failed kill: %v", statErr)
	}
}
