// Package workspace validates and canonicalizes user-selected project
// directories before they become part of a task's durable security context.
package workspace

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

const maxPathLength = 4096

// Validate checks an absolute directory path and returns its canonical form.
// Symlinks and junctions are resolved so approval scopes and file operations
// cannot be bypassed by spelling the same directory through an alias.
func Validate(raw string) (string, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return "", errors.New("workspace path is empty")
	}
	if len(raw) > maxPathLength {
		return "", errors.New("workspace path is too long")
	}
	if strings.ContainsRune(raw, 0) {
		return "", errors.New("workspace path contains an invalid character")
	}
	if !filepath.IsAbs(raw) {
		return "", fmt.Errorf("workspace path %q must be absolute", raw)
	}
	cleaned := filepath.Clean(raw)
	if isFilesystemRoot(cleaned) {
		return "", fmt.Errorf("workspace path %q must name a project directory, not a filesystem root", raw)
	}
	canonical, err := filepath.EvalSymlinks(cleaned)
	if err != nil {
		return "", fmt.Errorf("workspace path %q is inaccessible: %w", raw, err)
	}
	info, err := os.Stat(canonical)
	if err != nil {
		return "", fmt.Errorf("workspace path %q is inaccessible: %w", raw, err)
	}
	if !info.IsDir() {
		return "", fmt.Errorf("workspace path %q is not a directory", raw)
	}
	canonical = filepath.Clean(canonical)
	if !filepath.IsAbs(canonical) {
		return "", fmt.Errorf("workspace path %q did not resolve to an absolute path", raw)
	}
	return canonical, nil
}

// Resolve turns a CLI-supplied path into an absolute path, then validates it.
// An empty value resolves to the caller's current directory.
func Resolve(raw string) (string, error) {
	if strings.TrimSpace(raw) == "" {
		current, err := os.Getwd()
		if err != nil {
			return "", fmt.Errorf("resolve current directory: %w", err)
		}
		return Validate(current)
	}
	absolute, err := filepath.Abs(strings.TrimSpace(raw))
	if err != nil {
		return "", fmt.Errorf("resolve workspace path %q: %w", raw, err)
	}
	return Validate(absolute)
}

func isFilesystemRoot(path string) bool {
	volume := filepath.VolumeName(path)
	if volume == "" {
		return path == string(os.PathSeparator)
	}
	return path == volume || path == volume+string(os.PathSeparator)
}
