package commands

import (
	"bytes"
	"flag"
	"testing"
)

func TestFlexibleFlagsAfterPositionals(t *testing.T) {
	var out, errBuf bytes.Buffer
	env := &Env{Out: &out, Err: &errBuf}
	fs := flag.NewFlagSet("sessions", flag.ContinueOnError)
	jsonOut := fs.Bool("json", false, "json output")
	url := fs.String("url", "", "server")
	code, done := parseFlexibleFlags(env, fs, []string{"export", "s-1", "--json", "--url", "http://example.test"})
	if done || code != 0 {
		t.Fatalf("parse result = (%d, %v), stderr=%q", code, done, errBuf.String())
	}
	if !*jsonOut || *url != "http://example.test" {
		t.Fatalf("flags after positionals ignored: json=%v url=%q", *jsonOut, *url)
	}
	if got := fs.Args(); len(got) != 2 || got[0] != "export" || got[1] != "s-1" {
		t.Fatalf("positionals = %v, want [export s-1]", got)
	}
}
