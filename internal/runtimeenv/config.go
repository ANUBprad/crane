package runtimeenv

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
)

// ConfigSchemaVersion is the on-disk CRANE configuration version understood by
// this build. Unknown versions are rejected rather than silently downgraded.
const ConfigSchemaVersion = 1

const (
	defaultProvider  = "local"
	defaultOllamaURL = "http://127.0.0.1:11434"
)

// Config contains the non-secret settings CRANE applies to child runtimes.
// Explicit environment variables always take precedence over these values.
type Config struct {
	SchemaVersion int    `json:"schema_version"`
	Provider      string `json:"provider"`
	Model         string `json:"model"`
	OllamaHost    string `json:"ollama_host"`
}

// ConfigInitResult describes what first-run initialization actually did.
type ConfigInitResult struct {
	ConfigPath   string `json:"config_path"`
	TemplatePath string `json:"template_path"`
	Created      bool   `json:"created"`
	Migrated     bool   `json:"migrated"`
	BackupPath   string `json:"backup_path,omitempty"`
	Config       Config `json:"config"`
}

// ConfigPath is the stable per-user configuration file.
func ConfigPath() string {
	return filepath.Join(DataRoot(), "config", "config.json")
}

// ConfigTemplatePath is the non-secret example configuration generated for users.
func ConfigTemplatePath() string {
	return filepath.Join(DataRoot(), "config", "config.template.json")
}

// ConfigBackupPath is the backup written before a schema migration.
func ConfigBackupPath() string {
	return filepath.Join(DataRoot(), "config", "config.json.bak")
}

// InitConfig creates the configuration template and active configuration, or
// safely migrates a legacy unversioned configuration. Existing current-version
// files are never overwritten.
func InitConfig() (ConfigInitResult, error) {
	result := ConfigInitResult{
		ConfigPath:   ConfigPath(),
		TemplatePath: ConfigTemplatePath(),
	}
	if err := EnsureDataDirectories(); err != nil {
		return result, err
	}

	template, err := json.MarshalIndent(defaultConfig(), "", "  ")
	if err != nil {
		return result, err
	}
	template = append(template, '\n')
	if err := writeIfMissing(result.TemplatePath, template, 0o600); err != nil {
		return result, fmt.Errorf("create configuration template: %w", err)
	}

	raw, err := os.ReadFile(result.ConfigPath)
	if errors.Is(err, os.ErrNotExist) {
		if err := atomicWrite(result.ConfigPath, template, 0o600); err != nil {
			return result, fmt.Errorf("create configuration: %w", err)
		}
		result.Created = true
		result.Config = defaultConfig()
		return result, nil
	}
	if err != nil {
		return result, fmt.Errorf("read configuration: %w", err)
	}

	values, err := decodeConfigObject(raw)
	if err != nil {
		return result, err
	}
	version, err := configVersion(values)
	if err != nil {
		return result, err
	}
	switch {
	case version == ConfigSchemaVersion:
		config, err := configFromObject(values)
		if err != nil {
			return result, err
		}
		result.Config = config
		return result, nil
	case version == 0:
		backup, err := backupConfig(result.ConfigPath, raw)
		if err != nil {
			return result, err
		}
		result.BackupPath = backup
		values["schema_version"] = ConfigSchemaVersion
		migrated, err := json.MarshalIndent(values, "", "  ")
		if err != nil {
			return result, err
		}
		migrated = append(migrated, '\n')
		if err := atomicWrite(result.ConfigPath, migrated, 0o600); err != nil {
			return result, fmt.Errorf("write migrated configuration: %w", err)
		}
		config, err := configFromObject(values)
		if err != nil {
			return result, err
		}
		result.Migrated = true
		result.Config = config
		return result, nil
	default:
		return result, fmt.Errorf("unsupported configuration schema version %d; restore %s or upgrade CRANE", version, result.ConfigPath)
	}
}

// LoadConfig reads and validates the active configuration. A missing file
// yields defaults, so the runtime keeps working before `crane init` is run.
func LoadConfig() (Config, error) {
	raw, err := os.ReadFile(ConfigPath())
	if errors.Is(err, os.ErrNotExist) {
		return defaultConfig(), nil
	}
	if err != nil {
		return Config{}, fmt.Errorf("read configuration: %w", err)
	}
	values, err := decodeConfigObject(raw)
	if err != nil {
		return Config{}, err
	}
	version, err := configVersion(values)
	if err != nil {
		return Config{}, err
	}
	if version > ConfigSchemaVersion {
		return Config{}, fmt.Errorf("configuration schema version %d is newer than this build supports", version)
	}
	return configFromObject(values)
}

// ApplyConfig exports non-secret configuration values to child processes.
// Values already present in the environment are never replaced.
func ApplyConfig() error {
	config, err := LoadConfig()
	if err != nil {
		return err
	}
	applyEnvDefault("CRANE_MODEL_PROVIDER", config.Provider)
	if config.Model != "" {
		applyEnvDefault("CRANE_MODEL", config.Model)
	}
	if config.OllamaHost != "" {
		applyEnvDefault("OLLAMA_HOST", config.OllamaHost)
	}
	return nil
}

func defaultConfig() Config {
	return Config{
		SchemaVersion: ConfigSchemaVersion,
		Provider:      defaultProvider,
		Model:         "",
		OllamaHost:    defaultOllamaURL,
	}
}

func decodeConfigObject(raw []byte) (map[string]any, error) {
	values := map[string]any{}
	decoder := json.NewDecoder(strings.NewReader(string(raw)))
	if err := decoder.Decode(&values); err != nil {
		return nil, fmt.Errorf("configuration is not a JSON object: %w", err)
	}
	if err := rejectSecretKeys(values); err != nil {
		return nil, err
	}
	return values, nil
}

func rejectSecretKeys(value any) error {
	switch typed := value.(type) {
	case map[string]any:
		keys := make([]string, 0, len(typed))
		for key := range typed {
			keys = append(keys, key)
		}
		sort.Strings(keys)
		for _, key := range keys {
			lower := strings.ToLower(key)
			for _, forbidden := range []string{"token", "secret", "password", "credential", "api_key", "apikey"} {
				if strings.Contains(lower, forbidden) {
					return fmt.Errorf("configuration key %q may contain a secret and is not allowed", key)
				}
			}
			if err := rejectSecretKeys(typed[key]); err != nil {
				return err
			}
		}
	case []any:
		for _, item := range typed {
			if err := rejectSecretKeys(item); err != nil {
				return err
			}
		}
	}
	return nil
}

func configVersion(values map[string]any) (int, error) {
	raw, present := values["schema_version"]
	if !present {
		return 0, nil
	}
	number, ok := raw.(float64)
	if !ok || number != float64(int(number)) {
		return 0, errors.New("configuration schema_version must be an integer")
	}
	return int(number), nil
}

func configFromObject(values map[string]any) (Config, error) {
	config := defaultConfig()
	if value, ok := values["provider"]; ok {
		text, ok := value.(string)
		if !ok {
			return Config{}, errors.New("configuration provider must be a string")
		}
		config.Provider = strings.ToLower(strings.TrimSpace(text))
	}
	if config.Provider == "" {
		config.Provider = defaultProvider
	}
	if config.Provider != "local" && config.Provider != "ollama" {
		return Config{}, fmt.Errorf("configuration provider %q is not supported", config.Provider)
	}
	if value, ok := values["model"]; ok {
		text, ok := value.(string)
		if !ok {
			return Config{}, errors.New("configuration model must be a string")
		}
		config.Model = strings.TrimSpace(text)
	}
	if value, ok := values["ollama_host"]; ok {
		text, ok := value.(string)
		if !ok {
			return Config{}, errors.New("configuration ollama_host must be a string")
		}
		host := strings.TrimSpace(text)
		if host == "" {
			host = defaultOllamaURL
		}
		parsed, err := url.Parse(host)
		if err != nil || (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Host == "" ||
			parsed.User != nil || parsed.RawQuery != "" || parsed.Fragment != "" ||
			(parsed.Path != "" && parsed.Path != "/") {
			return Config{}, errors.New("configuration ollama_host must be an http(s) origin without credentials, path, query or fragment")
		}
		config.OllamaHost = host
	}
	if version, err := configVersion(values); err == nil {
		config.SchemaVersion = version
	}
	return config, nil
}

func applyEnvDefault(key, value string) {
	if trimmed := strings.TrimSpace(value); trimmed != "" && strings.TrimSpace(os.Getenv(key)) == "" {
		_ = os.Setenv(key, trimmed)
	}
}

func writeIfMissing(path string, contents []byte, mode os.FileMode) error {
	if _, err := os.Stat(path); err == nil {
		return nil
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return atomicWrite(path, contents, mode)
}

func backupConfig(path string, raw []byte) (string, error) {
	backup := ConfigBackupPath()
	for attempt := 1; ; attempt++ {
		if _, err := os.Stat(backup); errors.Is(err, os.ErrNotExist) {
			break
		} else if err != nil {
			return "", err
		}
		backup = ConfigBackupPath() + "." + strconv.Itoa(attempt)
	}
	if err := os.WriteFile(backup, raw, 0o600); err != nil {
		return "", fmt.Errorf("back up configuration: %w", err)
	}
	return backup, nil
}

func atomicWrite(path string, contents []byte, mode os.FileMode) error {
	directory := filepath.Dir(path)
	temporary, err := os.CreateTemp(directory, ".config-*.tmp")
	if err != nil {
		return err
	}
	temporaryName := temporary.Name()
	defer os.Remove(temporaryName)
	if err := temporary.Chmod(mode); err != nil {
		_ = temporary.Close()
		return err
	}
	if _, err := temporary.Write(contents); err != nil {
		_ = temporary.Close()
		return err
	}
	if err := temporary.Close(); err != nil {
		return err
	}
	if _, err := os.Stat(path); err == nil {
		if err := os.Remove(path); err != nil {
			return err
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return os.Rename(temporaryName, path)
}
