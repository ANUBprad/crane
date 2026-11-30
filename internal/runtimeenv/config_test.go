package runtimeenv

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestInitConfigCreatesTemplateAndConfigWithoutSecrets(t *testing.T) {
	root := t.TempDir()
	t.Setenv("LOCALAPPDATA", root)

	result, err := InitConfig()
	if err != nil {
		t.Fatalf("InitConfig() error = %v", err)
	}
	if !result.Created || result.Migrated {
		t.Fatalf("unexpected init result: %+v", result)
	}
	for _, path := range []string{result.ConfigPath, result.TemplatePath} {
		contents, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("read %s: %v", path, err)
		}
		for _, secret := range []string{"token", "secret", "password"} {
			if strings.Contains(strings.ToLower(string(contents)), secret) {
				t.Fatalf("%s exposed %s: %q", path, secret, contents)
			}
		}
	}
	if result.Config.Provider != defaultProvider || result.Config.OllamaHost != defaultOllamaURL {
		t.Fatalf("unexpected defaults: %+v", result.Config)
	}
}

func TestInitConfigMigratesLegacyConfigWithBackup(t *testing.T) {
	root := t.TempDir()
	t.Setenv("LOCALAPPDATA", root)
	if err := EnsureDataDirectories(); err != nil {
		t.Fatal(err)
	}
	legacy := filepath.Join(root, "CRANE", "config", "config.json")
	contents := []byte("{\"provider\":\"ollama\",\"model\":\"llama3.2:3b\",\"ollama_host\":\"http://127.0.0.1:11434\"}\n")
	if err := os.WriteFile(legacy, contents, 0o600); err != nil {
		t.Fatal(err)
	}

	result, err := InitConfig()
	if err != nil {
		t.Fatalf("InitConfig() error = %v", err)
	}
	if !result.Migrated || result.Created || result.BackupPath == "" {
		t.Fatalf("unexpected migration result: %+v", result)
	}
	backup, err := os.ReadFile(result.BackupPath)
	if err != nil {
		t.Fatalf("read backup: %v", err)
	}
	if string(backup) != string(contents) {
		t.Fatalf("backup changed: %q", backup)
	}
	current, err := LoadConfig()
	if err != nil {
		t.Fatalf("LoadConfig() error = %v", err)
	}
	if current.SchemaVersion != ConfigSchemaVersion || current.Provider != "ollama" || current.Model != "llama3.2:3b" {
		t.Fatalf("migrated config = %+v", current)
	}
}

func TestInitConfigPreservesCurrentConfigAndRejectsSecrets(t *testing.T) {
	root := t.TempDir()
	t.Setenv("LOCALAPPDATA", root)
	if _, err := InitConfig(); err != nil {
		t.Fatal(err)
	}
	original, err := os.ReadFile(ConfigPath())
	if err != nil {
		t.Fatal(err)
	}
	result, err := InitConfig()
	if err != nil {
		t.Fatalf("second InitConfig() error = %v", err)
	}
	if result.Created || result.Migrated {
		t.Fatalf("second init changed current config: %+v", result)
	}
	current, err := os.ReadFile(ConfigPath())
	if err != nil {
		t.Fatal(err)
	}
	if string(current) != string(original) {
		t.Fatal("current configuration was rewritten")
	}

	if err := os.WriteFile(ConfigPath(), []byte(`{"schema_version":1,"auth_token":"private"}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadConfig(); err == nil || !strings.Contains(err.Error(), "secret") {
		t.Fatalf("secret-bearing config was accepted: %v", err)
	}
}

func TestApplyConfigDoesNotOverrideEnvironment(t *testing.T) {
	root := t.TempDir()
	t.Setenv("LOCALAPPDATA", root)
	if _, err := InitConfig(); err != nil {
		t.Fatal(err)
	}
	t.Setenv("CRANE_MODEL_PROVIDER", "ollama")
	t.Setenv("CRANE_MODEL", "env-model:latest")
	t.Setenv("OLLAMA_HOST", "http://127.0.0.1:1")
	if err := ApplyConfig(); err != nil {
		t.Fatalf("ApplyConfig() error = %v", err)
	}
	if os.Getenv("CRANE_MODEL_PROVIDER") != "ollama" || os.Getenv("CRANE_MODEL") != "env-model:latest" || os.Getenv("OLLAMA_HOST") != "http://127.0.0.1:1" {
		t.Fatal("configuration overwrote explicit environment values")
	}
}
