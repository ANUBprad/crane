package workspace

import (
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestValidateCanonicalizesDirectory(t *testing.T) {
	root := t.TempDir()
	project := filepath.Join(root, "project")
	if err := os.Mkdir(project, 0o700); err != nil {
		t.Fatal(err)
	}
	got, err := Validate(filepath.Join(project, "..", "project"))
	if err != nil {
		t.Fatalf("Validate() error = %v", err)
	}
	want, err := filepath.EvalSymlinks(project)
	if err != nil {
		t.Fatal(err)
	}
	if !samePath(got, want) {
		t.Fatalf("Validate() = %q, want %q", got, want)
	}
}

func TestValidateRejectsUnsafePaths(t *testing.T) {
	root := t.TempDir()
	file := filepath.Join(root, "file.txt")
	if err := os.WriteFile(file, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	cases := []string{
		"",
		"relative-project",
		filepath.Join(root, "missing"),
		file,
	}
	if runtime.GOOS == "windows" {
		volume := filepath.VolumeName(root)
		if volume != "" {
			cases = append(cases, volume+string(os.PathSeparator))
		}
	}
	for _, input := range cases {
		if _, err := Validate(input); err == nil {
			t.Errorf("Validate(%q) unexpectedly succeeded", input)
		}
	}
}

func TestValidateResolvesDirectorySymlink(t *testing.T) {
	if runtime.GOOS != "windows" {
		t.Skip("Windows junction/symlink behavior is covered on the target platform")
	}
	root := t.TempDir()
	project := filepath.Join(root, "project")
	if err := os.Mkdir(project, 0o700); err != nil {
		t.Fatal(err)
	}
	alias := filepath.Join(root, "alias")
	if err := os.Symlink(project, alias); err != nil {
		t.Skipf("directory symlinks are not available: %v", err)
	}
	got, err := Validate(alias)
	if err != nil {
		t.Fatalf("Validate() error = %v", err)
	}
	want, err := filepath.EvalSymlinks(project)
	if err != nil {
		t.Fatal(err)
	}
	if !samePath(got, want) {
		t.Fatalf("Validate() = %q, want canonical target %q", got, want)
	}
}

func TestResolveEmptyUsesCurrentDirectory(t *testing.T) {
	root := t.TempDir()
	t.Chdir(root)
	got, err := Resolve("")
	if err != nil {
		t.Fatalf("Resolve() error = %v", err)
	}
	want, err := filepath.EvalSymlinks(root)
	if err != nil {
		t.Fatal(err)
	}
	if !samePath(got, want) {
		t.Fatalf("Resolve() = %q, want %q", got, want)
	}
}

func samePath(a, b string) bool {
	if runtime.GOOS == "windows" {
		return strings.EqualFold(a, b)
	}
	return a == b
}
