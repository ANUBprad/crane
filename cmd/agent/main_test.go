package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"crane/internal/localclient"
	"crane/persistence"
)

func findRealPython(t *testing.T) string {
	t.Helper()
	candidates := [][]string{
		{"py", "-3.12", "-c", "import sys; print(sys.executable)"},
		{"python", "-c", "import sys; print(sys.executable)"},
	}
	for _, candidate := range candidates {
		if _, err := exec.LookPath(candidate[0]); err != nil {
			continue
		}
		output, err := exec.Command(candidate[0], candidate[1:]...).Output()
		if err != nil {
			continue
		}
		path := strings.TrimSpace(string(output))
		if path != "" {
			return path
		}
	}
	return ""
}

func TestRunAPITokenLifecycleAndTaskCreate(t *testing.T) {
	if runtime.GOOS != "windows" {
		t.Skip("protected installation tokens are validated on Windows")
	}
	root := t.TempDir()
	t.Setenv("LOCALAPPDATA", root)

	var versionOut bytes.Buffer
	if err := run([]string{"--version"}, &versionOut, &bytes.Buffer{}); err != nil {
		t.Fatalf("--version error = %v", err)
	}
	if !strings.Contains(versionOut.String(), "CRANE version:") {
		t.Fatalf("unexpected version output: %q", versionOut.String())
	}

	var out, errOut bytes.Buffer
	if err := run([]string{"api-token"}, &out, &errOut); err != nil {
		t.Fatalf("api-token error = %v", err)
	}
	original := strings.TrimSpace(out.String())
	decoded, err := base64.RawURLEncoding.DecodeString(original)
	if err != nil || len(decoded) != 32 {
		t.Fatalf("token = %q, decoded length = %d, error = %v", original, len(decoded), err)
	}

	out.Reset()
	if err := run([]string{"api-token"}, &out, &errOut); err != nil {
		t.Fatalf("second api-token error = %v", err)
	}
	if strings.TrimSpace(out.String()) != original {
		t.Fatal("token changed between retrievals")
	}

	out.Reset()
	if err := run([]string{"api-token", "--rotate"}, &out, &errOut); err != nil {
		t.Fatalf("api-token --rotate error = %v", err)
	}
	rotated := strings.TrimSpace(out.String())
	if rotated == original || rotated == "" {
		t.Fatal("rotation did not produce a new token")
	}

	if err := run([]string{"api-token", "--revoke"}, &out, &errOut); err != nil {
		t.Fatalf("api-token --revoke error = %v", err)
	}
	out.Reset()
	errOut.Reset()
	if err := run([]string{"api-token"}, &out, &errOut); err == nil {
		t.Fatal("token retrieval succeeded after revocation")
	}
	if strings.Contains(errOut.String(), original) || strings.Contains(errOut.String(), rotated) {
		t.Fatal("error output leaked a token")
	}
	if out.Len() != 0 {
		t.Fatalf("token retrieval emitted stdout after revocation: %q", out.String())
	}

	out.Reset()
	if err := run([]string{"task", "create", "--id", "e2e-task", "--input", "private input"}, &out, &errOut); err != nil {
		t.Fatalf("task create error = %v", err)
	}
	if !strings.Contains(out.String(), "created task e2e-task") {
		t.Fatalf("unexpected task output: %q", out.String())
	}
	if strings.Contains(out.String(), "private input") {
		t.Fatal("task output exposed private input")
	}
	if _, err := filepath.Abs(root); err != nil {
		t.Fatal(err)
	}
}

func TestStatusAndResultReadPersistedTaskWithoutSupervisor(t *testing.T) {
	root := t.TempDir()
	t.Setenv("LOCALAPPDATA", root)

	var out, errOut bytes.Buffer
	if err := run([]string{"task", "create", "--id", "status-task", "--input", "private task body"}, &out, &errOut); err != nil {
		t.Fatalf("task create error = %v", err)
	}

	out.Reset()
	if err := run([]string{"status", "status-task"}, &out, &errOut); err != nil {
		t.Fatalf("status error = %v; stderr = %q", err, errOut.String())
	}
	if !strings.Contains(out.String(), "Status: queued") {
		t.Fatalf("unexpected status output: %q", out.String())
	}
	if strings.Contains(out.String(), "private task body") {
		t.Fatal("status output exposed task input")
	}

	out.Reset()
	errOut.Reset()
	if err := run([]string{"result", "status-task"}, &out, &errOut); err == nil {
		t.Fatal("result succeeded for a queued task")
	}
	if strings.Contains(out.String()+errOut.String(), "private task body") {
		t.Fatal("result output exposed task input")
	}
}

func TestStatusRoutesFlagsWithoutTaskIDToSupervisor(t *testing.T) {
	cases := []struct {
		name       string
		args       []string
		supervisor bool
	}{
		{"bare", nil, true},
		{"leading output flag", []string{"--output", "json"}, true},
		{"equals output flag", []string{"--output=json"}, true},
		{"task id", []string{"status-task"}, false},
		{"task id with trailing flag", []string{"status-task", "--output", "json"}, false},
		{"task id with leading flag", []string{"--output", "json", "status-task"}, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := isSupervisorStatusRequest(tc.args); got != tc.supervisor {
				t.Fatalf("isSupervisorStatusRequest(%q) = %v, want %v", tc.args, got, tc.supervisor)
			}
		})
	}
}

func TestStatusOutputFlagWithoutTaskIDProbesSupervisor(t *testing.T) {
	t.Setenv("LOCALAPPDATA", t.TempDir())

	var out, errOut bytes.Buffer
	err := run([]string{"status", "--output", "json"}, &out, &errOut)
	if err == nil {
		t.Fatal("status --output json succeeded without a running supervisor")
	}
	if strings.Contains(err.Error(), "requires exactly one task ID") {
		t.Fatalf("status --output json was routed to task status: %v", err)
	}
	if !strings.Contains(err.Error(), "supervisor is not running") {
		t.Fatalf("unexpected error: %v", err)
	}
}

func TestStatusAndResultJSONAcceptFlagsAroundTaskID(t *testing.T) {
	root := t.TempDir()
	t.Setenv("LOCALAPPDATA", root)

	const privateInput = "private json task body"
	var setupOut, setupErr bytes.Buffer
	if err := run([]string{"task", "create", "--id", "json-task", "--input", privateInput}, &setupOut, &setupErr); err != nil {
		t.Fatalf("task create error = %v; stderr = %q", err, setupErr.String())
	}

	cases := []struct {
		name string
		args []string
	}{
		{"status trailing flag", []string{"status", "json-task", "--output", "json"}},
		{"status leading flag", []string{"status", "--output", "json", "json-task"}},
		{"result trailing flag", []string{"result", "json-task", "--output", "json"}},
		{"result leading flag", []string{"result", "--output", "json", "json-task"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var out, errOut bytes.Buffer
			if err := run(tc.args, &out, &errOut); err != nil {
				t.Fatalf("run(%q) error = %v; stderr = %q", tc.args, err, errOut.String())
			}
			var payload map[string]any
			if err := json.Unmarshal(out.Bytes(), &payload); err != nil {
				t.Fatalf("invalid JSON output %q: %v", out.String(), err)
			}
			if payload["task_id"] != "json-task" {
				t.Fatalf("task_id = %v, want json-task", payload["task_id"])
			}
			if payload["status"] != "queued" {
				t.Fatalf("status = %v, want queued", payload["status"])
			}
			if strings.Contains(out.String()+errOut.String(), privateInput) {
				t.Fatal("JSON output exposed task input")
			}
		})
	}
}

func TestLifecycleCommandsRejectUnsafeDataRemoval(t *testing.T) {
	var out, errOut bytes.Buffer
	if err := run([]string{"uninstall", "--remove-data"}, &out, &errOut); err == nil {
		t.Fatal("uninstall accepted --remove-data without confirmation")
	}
	if err := run([]string{"uninstall", "--remove-data", "--confirm", "wrong"}, &out, &errOut); err == nil {
		t.Fatal("uninstall accepted an invalid confirmation token")
	}
	if err := run([]string{"run"}, &out, &errOut); err == nil {
		t.Fatal("run accepted empty task text")
	}
}

type recordingTaskSubmitter struct {
	workspace string
	input     string
}

func (r *recordingTaskSubmitter) CreateTaskWithContext(_ context.Context, _, input, _ string, _ []localclient.ConversationMessage, workspace string) (persistence.TaskRecord, error) {
	r.input = input
	r.workspace = workspace
	return persistence.TaskRecord{ID: "task-workspace", Status: "queued"}, nil
}

func TestRunSubmitsAuthorizedWorkspaceForActionTasks(t *testing.T) {
	workspace := t.TempDir()
	objective := "Create a Python project with tests and repair any failures"
	parsed, err := parseRunArgs([]string{objective, "--workspace", workspace})
	if err != nil {
		t.Fatalf("parseRunArgs() error = %v", err)
	}
	if parsed.input != objective {
		t.Fatalf("input = %q, want %q", parsed.input, objective)
	}
	if parsed.workspace != workspace {
		t.Fatalf("workspace = %q, want %q", parsed.workspace, workspace)
	}

	submitter := &recordingTaskSubmitter{}
	if _, err := submitTask(context.Background(), submitter, "task-workspace", parsed.input, parsed.workspace); err != nil {
		t.Fatalf("submitTask() error = %v", err)
	}
	if submitter.workspace != workspace {
		t.Fatalf("submitted workspace = %q, want %q", submitter.workspace, workspace)
	}
	if submitter.input != objective {
		t.Fatalf("submitted input = %q, want %q", submitter.input, objective)
	}
}

func TestWorkspaceCommandReportsCanonicalCurrentDirectory(t *testing.T) {
	project := t.TempDir()
	expected, err := filepath.EvalSymlinks(project)
	if err != nil {
		t.Fatal(err)
	}
	previous, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Chdir(project); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chdir(previous) })

	var out, errOut bytes.Buffer
	if err := run([]string{"workspace", "--output", "json"}, &out, &errOut); err != nil {
		t.Fatalf("workspace error = %v; stderr = %q", err, errOut.String())
	}
	var report struct {
		Workspace        string `json:"workspace"`
		Source           string `json:"source"`
		CurrentDirectory string `json:"current_directory"`
	}
	if err := json.Unmarshal(bytes.TrimSpace(out.Bytes()), &report); err != nil {
		t.Fatalf("workspace JSON = %q: %v", out.String(), err)
	}
	if !strings.EqualFold(report.Workspace, expected) {
		t.Fatalf("workspace = %q, want %q", report.Workspace, expected)
	}
	if report.Source != "current directory" {
		t.Fatalf("source = %q, want current directory", report.Source)
	}
	if !strings.EqualFold(report.CurrentDirectory, project) {
		t.Fatalf("current_directory = %q, want %q", report.CurrentDirectory, project)
	}
}

func TestDoctorReportsOllamaConfigurationWithoutTaskData(t *testing.T) {
	if _, err := exec.LookPath("python"); err != nil {
		t.Skip("python is not available on PATH")
	}
	root, err := filepath.Abs("../..")
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv("CRANE_PYTHON", "python")
	t.Setenv("CRANE_PYTHON_HOME", root)
	t.Setenv("CRANE_MODEL_PROVIDER", "ollama")
	t.Setenv("CRANE_MODEL", "doctor-model:latest")
	t.Setenv("OLLAMA_HOST", "http://127.0.0.1:1")
	t.Setenv("CRANE_OLLAMA_CONNECT_TIMEOUT_SECONDS", "0.1")

	var out, errOut bytes.Buffer
	if err := run([]string{"doctor"}, &out, &errOut); err != nil {
		t.Fatalf("doctor error = %v; stderr = %q", err, errOut.String())
	}
	for _, expected := range []string{
		"Provider: ollama",
		"Configured model: doctor-model:latest",
		"Ollama reachable: no",
		"ollama_unavailable",
	} {
		if !strings.Contains(out.String(), expected) {
			t.Fatalf("doctor output missing %q: %q", expected, out.String())
		}
	}
	if strings.Contains(out.String(), "private input") {
		t.Fatalf("doctor output exposed task data: %q", out.String())
	}
}

func TestDoctorAcceptsJSONOutputFlag(t *testing.T) {
	if _, err := exec.LookPath("python"); err != nil {
		t.Skip("python is not available on PATH")
	}
	root, err := filepath.Abs("../..")
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv("CRANE_PYTHON", "python")
	t.Setenv("CRANE_PYTHON_HOME", root)
	t.Setenv("OLLAMA_HOST", "http://127.0.0.1:1")
	t.Setenv("CRANE_OLLAMA_CONNECT_TIMEOUT_SECONDS", "0.1")

	var out, errOut bytes.Buffer
	if err := run([]string{"doctor", "--output", "json"}, &out, &errOut); err != nil {
		t.Fatalf("doctor --output json error = %v; stderr = %q", err, errOut.String())
	}
	var report map[string]any
	if err := json.Unmarshal(bytes.TrimSpace(out.Bytes()), &report); err != nil {
		t.Fatalf("doctor JSON = %q: %v", out.String(), err)
	}
	if _, ok := report["workspace"].(map[string]any); !ok {
		t.Fatalf("doctor JSON missing workspace diagnostics: %q", out.String())
	}
	if _, ok := report["issues"].([]any); !ok {
		t.Fatalf("doctor JSON missing issues: %q", out.String())
	}
}

func TestRunInitCreatesConfigurationAndReportsSetup(t *testing.T) {
	if runtime.GOOS != "windows" {
		t.Skip("first-run setup is validated on Windows")
	}
	pythonExe := findRealPython(t)
	if pythonExe == "" {
		t.Skip("a runnable Python interpreter is not available")
	}
	root := t.TempDir()
	t.Setenv("LOCALAPPDATA", root)
	repoRoot, err := filepath.Abs("../..")
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv("CRANE_PYTHON", pythonExe)
	t.Setenv("CRANE_PYTHON_HOME", repoRoot)
	t.Setenv("CRANE_MODEL_PROVIDER", "ollama")
	t.Setenv("CRANE_MODEL", "doctor-model:latest")
	t.Setenv("OLLAMA_HOST", "http://127.0.0.1:1")
	t.Setenv("CRANE_OLLAMA_CONNECT_TIMEOUT_SECONDS", "0.1")

	var out, errOut bytes.Buffer
	if err := run([]string{"init"}, &out, &errOut); err != nil {
		t.Fatalf("init error = %v; stdout = %q; stderr = %q", err, out.String(), errOut.String())
	}
	for _, expected := range []string{
		"CRANE first-run setup",
		"Configuration: ",
		"Template: ",
		"SQLite path: ",
		"Python runtime: yes",
	} {
		if !strings.Contains(out.String(), expected) {
			t.Fatalf("init output missing %q: %q", expected, out.String())
		}
	}
	configPath := filepath.Join(root, "CRANE", "config", "config.json")
	contents, err := os.ReadFile(configPath)
	if err != nil {
		t.Fatalf("read generated config: %v", err)
	}
	if strings.Contains(strings.ToLower(string(contents)), "token") {
		t.Fatalf("config exposed a secret-like key: %q", contents)
	}
}

func TestOperationalCommandValidation(t *testing.T) {
	var out, errOut bytes.Buffer
	for _, args := range [][]string{
		{"init", "--output", "xml"},
		{"start", "--timeout", "0"},
		{"stop", "--timeout", "0"},
		{"models", "--output", "xml"},
		{"mcp"},
		{"mcp", "add", "--id", "x", "--transport", "stdio"},
		{"mcp", "add", "--id", "x", "--transport", "streamable_http"},
		{"mcp", "remove"},
		{"tasks"},
	} {
		out.Reset()
		errOut.Reset()
		if err := run(args, &out, &errOut); err == nil {
			t.Fatalf("%v unexpectedly succeeded", args)
		}
	}
}

func TestStringListFlagCollectsRepeatableValues(t *testing.T) {
	var values stringListFlag
	if err := values.Set("first"); err != nil {
		t.Fatal(err)
	}
	if err := values.Set("second"); err != nil {
		t.Fatal(err)
	}
	if len(values) != 2 || values[0] != "first" || values[1] != "second" {
		t.Fatalf("values = %#v", values)
	}
	if err := values.Set(" "); err == nil {
		t.Fatal("empty value was accepted")
	}
}

func TestWindowsPowerShellLifecycleHostDetection(t *testing.T) {
	for _, executable := range []string{
		`C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe`,
		`C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe`,
		"powershell.exe",
		"powershell",
	} {
		if !isWindowsPowerShellHost(executable) {
			t.Fatalf("expected Windows PowerShell host: %q", executable)
		}
	}
	for _, executable := range []string{
		`C:\Program Files\PowerShell\7\pwsh.exe`,
		"pwsh",
		"pwsh.exe",
	} {
		if isWindowsPowerShellHost(executable) {
			t.Fatalf("did not expect Windows PowerShell host: %q", executable)
		}
	}
}

func TestLifecycleEnvironmentDropsPwshModuleStateForWindowsPowerShell(t *testing.T) {
	root := t.TempDir()
	t.Setenv("LOCALAPPDATA", root)
	t.Setenv("PSModulePath", `C:\Users\test\Documents\PowerShell\Modules;C:\Program Files\PowerShell\Modules`)
	t.Setenv("PSHOME", `C:\Program Files\PowerShell\7`)
	t.Setenv("POWERSHELL_DISTRIBUTION_CHANNEL", "MSI:Windows 10.0")

	environment := lifecycleEnvironment(`C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe`)
	values := make(map[string]string, len(environment))
	for _, entry := range environment {
		parts := strings.SplitN(entry, "=", 2)
		if len(parts) == 2 {
			values[strings.ToUpper(parts[0])] = parts[1]
		}
	}
	for _, dropped := range []string{"PSMODULEPATH", "PSHOME", "POWERSHELL_DISTRIBUTION_CHANNEL"} {
		if _, ok := values[dropped]; ok {
			t.Fatalf("expected %s to be removed for Windows PowerShell lifecycle commands", dropped)
		}
	}
	if values["CRANE_INSTALL_ROOT"] == "" || values["CRANE_INSTALL_ROOT"] == "stale-root" {
		t.Fatalf("expected CRANE_INSTALL_ROOT to be set to the discovered install root, got %q", values["CRANE_INSTALL_ROOT"])
	}
}

func TestLifecycleEnvironmentPreservesPwshModuleStateForPwsh(t *testing.T) {
	root := t.TempDir()
	t.Setenv("LOCALAPPDATA", root)
	const modulePath = `C:\Users\test\Documents\PowerShell\Modules;C:\Program Files\PowerShell\Modules`
	const psHome = `C:\Program Files\PowerShell\7`
	t.Setenv("PSModulePath", modulePath)
	t.Setenv("PSHOME", psHome)

	environment := lifecycleEnvironment(`C:\Program Files\PowerShell\7\pwsh.exe`)
	values := make(map[string]string, len(environment))
	for _, entry := range environment {
		parts := strings.SplitN(entry, "=", 2)
		if len(parts) == 2 {
			values[strings.ToUpper(parts[0])] = parts[1]
		}
	}
	if values["PSMODULEPATH"] != modulePath {
		t.Fatalf("expected PSModulePath to be preserved for pwsh, got %q", values["PSMODULEPATH"])
	}
	if values["PSHOME"] != psHome {
		t.Fatalf("expected PSHOME to be preserved for pwsh, got %q", values["PSHOME"])
	}
}

func TestWindowsPowerShellLifecycleEnvironmentRestoresBuiltInCmdlets(t *testing.T) {
	if runtime.GOOS != "windows" {
		t.Skip("Windows PowerShell is available only on Windows")
	}
	executable, err := powershellExecutable()
	if err != nil {
		t.Fatal(err)
	}
	if !isWindowsPowerShellHost(executable) {
		t.Skip("Windows PowerShell is not the lifecycle host on this machine")
	}

	t.Setenv("PSModulePath", `C:\NoSuchPowerShell7\Modules`)
	t.Setenv("PSHOME", `C:\NoSuchPowerShell7`)
	command := exec.Command(executable, "-NoProfile", "-NonInteractive", "-Command", `(Get-Command Get-FileHash).Source`)
	command.Env = lifecycleEnvironment(executable)
	output, err := command.CombinedOutput()
	if err != nil {
		t.Fatalf("Get-FileHash failed in Windows PowerShell lifecycle environment: %v; output = %s", err, output)
	}
}
