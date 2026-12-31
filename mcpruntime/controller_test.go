package mcpruntime

import (
	"bytes"
	"context"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"crane/persistence"
)

func controllerTestRoot(t *testing.T) string {
	t.Helper()
	wd, err := os.Getwd()
	if err != nil {
		t.Fatalf("Getwd() error = %v", err)
	}
	root := filepath.Dir(wd)
	if _, err := os.Stat(filepath.Join(root, "crane", "mcp_runtime", "test_server.py")); err != nil {
		t.Fatalf("test MCP server was not found under %s: %v", root, err)
	}
	return root
}

func controllerPython(t *testing.T) string {
	t.Helper()
	if configured := strings.TrimSpace(os.Getenv("CRANE_PYTHON")); configured != "" {
		return configured
	}
	return "python"
}

func newControllerStore(t *testing.T) *persistence.Store {
	t.Helper()
	store, err := persistence.NewStore(filepath.Join(t.TempDir(), "crane.db"))
	if err != nil {
		t.Fatalf("NewStore() error = %v", err)
	}
	t.Cleanup(func() { _ = store.Close() })
	return store
}

func startController(t *testing.T, store *persistence.Store, root string) *Controller {
	t.Helper()
	controller := New(store, Config{PythonHome: root})
	if err := controller.Start(); err != nil {
		t.Fatalf("Controller.Start() error = %v", err)
	}
	t.Cleanup(func() { _ = controller.Close() })
	return controller
}

func enableBuiltinForTest(t *testing.T, store *persistence.Store, controller *Controller) {
	t.Helper()
	record, err := store.GetMCPServer("crane-builtin")
	if err != nil {
		t.Fatalf("GetMCPServer(crane-builtin) error = %v", err)
	}
	record.Enabled = true
	if err := store.UpsertMCPServer(record); err != nil {
		t.Fatalf("enable built-in server: %v", err)
	}
	if err := controller.Configure([]persistence.MCPServerRecord{record}); err != nil {
		t.Fatalf("configure built-in server: %v", err)
	}
	if err := controller.Connect(record.ID); err != nil {
		t.Fatalf("connect built-in server: %v", err)
	}
}

func TestEnsureBuiltinServerSeedsAbsoluteEntryPath(t *testing.T) {
	root := controllerTestRoot(t)
	entry, err := filepath.Abs(filepath.Join(root, "crane", "mcp_runtime", "builtin_entry.py"))
	if err != nil {
		t.Fatalf("Abs() error = %v", err)
	}
	want := filepath.ToSlash(entry)
	store := newControllerStore(t)
	controller := New(store, Config{PythonHome: root})

	controller.ensureBuiltinServer()

	record, err := store.GetMCPServer("crane-builtin")
	if err != nil {
		t.Fatalf("GetMCPServer(crane-builtin) error = %v", err)
	}
	if len(record.Args) != 1 || record.Args[0] != want {
		t.Fatalf("built-in args = %#v, want [%q]", record.Args, want)
	}
	if record.Enabled {
		t.Fatal("built-in server must remain disabled until explicitly enabled")
	}
}

func TestEnsureBuiltinServerRepairsLegacyRelativeEntryPath(t *testing.T) {
	root := controllerTestRoot(t)
	entry, err := filepath.Abs(filepath.Join(root, "crane", "mcp_runtime", "builtin_entry.py"))
	if err != nil {
		t.Fatalf("Abs() error = %v", err)
	}
	want := filepath.ToSlash(entry)
	store := newControllerStore(t)
	legacy := persistence.MCPServerRecord{
		ID:                       "crane-builtin",
		Name:                     "CRANE Built-in Tools",
		Transport:                "stdio",
		Command:                  "python",
		Args:                     []string{filepath.ToSlash(filepath.Join("crane", "mcp_runtime", "builtin_entry.py"))},
		Env:                      map[string]string{},
		Enabled:                  true,
		ConnectTimeoutSeconds:    10,
		InvocationTimeoutSeconds: 60,
		Status:                   "registered",
	}
	if err := store.UpsertMCPServer(legacy); err != nil {
		t.Fatalf("seed legacy built-in server: %v", err)
	}
	controller := New(store, Config{PythonHome: root})

	controller.ensureBuiltinServer()

	record, err := store.GetMCPServer("crane-builtin")
	if err != nil {
		t.Fatalf("GetMCPServer(crane-builtin) error = %v", err)
	}
	if len(record.Args) != 1 || record.Args[0] != want {
		t.Fatalf("repaired built-in args = %#v, want [%q]", record.Args, want)
	}
	if !record.Enabled {
		t.Fatal("repair must preserve the user's explicit enable decision")
	}
}

func invocationText(t *testing.T, result InvokeResult) string {
	t.Helper()
	invocation := result.Invocation
	if status, _ := invocation["status"].(string); status != "succeeded" {
		t.Fatalf("invocation status = %v, detail = %v", status, invocation["error"])
	}
	payload, _ := invocation["result"].(map[string]any)
	text, _ := payload["text"].(string)
	if text == "" {
		t.Fatalf("invocation result had no text: %#v", invocation["result"])
	}
	return text
}

func TestControllerStdioServerPolicyAndInvocation(t *testing.T) {
	root := controllerTestRoot(t)
	python := controllerPython(t)
	t.Setenv("CRANE_MCP_ALLOWED_COMMANDS", "python,pythonw,node,"+python)
	store := newControllerStore(t)
	controller := startController(t, store, root)

	server := persistence.MCPServerRecord{
		ID:                       "stdio-test",
		Name:                     "Stdio Test",
		Transport:                "stdio",
		Command:                  python,
		Args:                     []string{filepath.Join(root, "crane", "mcp_runtime", "test_server.py")},
		Enabled:                  true,
		ConnectTimeoutSeconds:    10,
		InvocationTimeoutSeconds: 30,
	}
	if err := controller.AddServer(server); err != nil {
		t.Fatalf("AddServer() error = %v", err)
	}
	if err := controller.Connect(server.ID); err != nil {
		t.Fatalf("Connect() error = %v", err)
	}
	tools, err := controller.ListTools(server.ID)
	if err != nil || len(tools) != 5 {
		t.Fatalf("ListTools() = %#v, %v", tools, err)
	}
	policies := map[string]string{}
	for _, tool := range tools {
		policies[tool.ToolName] = tool.PolicyClass
	}
	if policies["get_test_echo"] != "allowed" || policies["delete_test_record"] != "approval_required" || policies["get_invocation_counts"] != "allowed" || policies["tool_probe"] != "allowed" || policies["get_tool_probe_status"] != "allowed" {
		t.Fatalf("unexpected tool policies: %#v", policies)
	}

	approvalsBefore, err := controller.ListApprovals()
	if err != nil {
		t.Fatalf("ListApprovals() error = %v", err)
	}
	unknown, err := controller.Invoke(server.ID, "not_a_discovered_tool", map[string]any{})
	if err == nil || !strings.Contains(err.Error(), "mcp_tool_not_found") {
		t.Fatalf("unknown tool Invoke() = %#v, %v; want mcp_tool_not_found", unknown, err)
	}
	approvalsAfter, err := controller.ListApprovals()
	if err != nil || len(approvalsAfter) != len(approvalsBefore) {
		t.Fatalf("unknown tool created approval requests: before=%d after=%d error=%v", len(approvalsBefore), len(approvalsAfter), err)
	}

	readOnly, err := controller.Invoke(server.ID, "get_test_echo", map[string]any{"value": "hello"})
	if err != nil {
		t.Fatalf("read-only Invoke() error = %v", err)
	}
	if text := invocationText(t, readOnly); !strings.Contains(text, "hello") {
		t.Fatalf("read-only result = %q", text)
	}
	if readOnly.ApprovalRequestID != "" {
		t.Fatalf("read-only tool requested approval: %q", readOnly.ApprovalRequestID)
	}

	blocked, err := controller.Invoke(server.ID, "delete_test_record", map[string]any{"record_id": "rec-1"})
	if err != nil {
		t.Fatalf("consequential Invoke() error = %v", err)
	}
	if status, _ := blocked.Invocation["status"].(string); status != "blocked" {
		t.Fatalf("consequential tool status = %v, invocation = %#v", status, blocked.Invocation)
	}
	if blocked.ApprovalRequestID == "" {
		t.Fatal("consequential tool did not create an approval request")
	}
	approved, err := controller.DecideApproval(blocked.ApprovalRequestID, "granted", "test-user")
	if err != nil || approved.Status != "granted" {
		t.Fatalf("DecideApproval() = %#v, %v", approved, err)
	}
	allowed, err := controller.Invoke(server.ID, "delete_test_record", map[string]any{"record_id": "rec-1"})
	if err != nil {
		t.Fatalf("approved Invoke() error = %v", err)
	}
	if text := invocationText(t, allowed); !strings.Contains(text, "rec-1") {
		t.Fatalf("approved result = %q", text)
	}

	invocations, err := controller.ListInvocations(20)
	if err != nil || len(invocations) != 2 {
		t.Fatalf("ListInvocations() count = %d, error = %v", len(invocations), err)
	}
}

func TestControllerStreamableHTTPInvocation(t *testing.T) {
	root := controllerTestRoot(t)
	python := controllerPython(t)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("net.Listen() error = %v", err)
	}
	port := listener.Addr().(*net.TCPAddr).Port
	_ = listener.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cmd := exec.CommandContext(ctx, python, "-m", "crane.mcp_runtime.test_server", "--http", "--port", strconv.Itoa(port))
	cmd.Dir = root
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	if err := cmd.Start(); err != nil {
		t.Fatalf("start HTTP MCP server: %v", err)
	}
	defer func() {
		cancel()
		_ = cmd.Process.Kill()
		_ = cmd.Wait()
	}()

	url := "http://127.0.0.1:" + strconv.Itoa(port) + "/mcp"
	deadline := time.Now().Add(15 * time.Second)
	ready := false
	for time.Now().Before(deadline) {
		connection, err := net.DialTimeout("tcp", net.JoinHostPort("127.0.0.1", strconv.Itoa(port)), 500*time.Millisecond)
		if err == nil {
			_ = connection.Close()
			ready = true
			break
		}
		time.Sleep(200 * time.Millisecond)
	}
	if !ready {
		t.Fatalf("HTTP MCP server did not start: %s", stderr.String())
	}

	store := newControllerStore(t)
	controller := startController(t, store, root)
	server := persistence.MCPServerRecord{
		ID:                       "http-test",
		Name:                     "HTTP Test",
		Transport:                "streamable_http",
		URL:                      url,
		Enabled:                  true,
		ConnectTimeoutSeconds:    10,
		InvocationTimeoutSeconds: 30,
	}
	if err := controller.AddServer(server); err != nil {
		t.Fatalf("AddServer() error = %v", err)
	}
	if err := controller.Connect(server.ID); err != nil {
		t.Fatalf("Connect() error = %v", err)
	}
	tools, err := controller.ListTools(server.ID)
	if err != nil || len(tools) != 5 {
		t.Fatalf("ListTools() = %#v, %v; want five discovered HTTP tools", tools, err)
	}
	foundEcho := false
	for _, tool := range tools {
		if tool.ToolName == "get_test_echo" {
			foundEcho = true
			break
		}
	}
	if !foundEcho {
		t.Fatalf("HTTP tool discovery did not include get_test_echo: %#v", tools)
	}
	result, err := controller.Invoke(server.ID, "get_test_echo", map[string]any{"value": "http-ok"})
	if err != nil {
		t.Fatalf("Invoke() error = %v", err)
	}
	if text := invocationText(t, result); !strings.Contains(text, "http-ok") {
		t.Fatalf("HTTP tool result = %q", text)
	}
}

func TestControllerBuiltinRunPythonTimeoutIsFailedAndConsumesApproval(t *testing.T) {
	root := controllerTestRoot(t)
	python := controllerPython(t)
	if resolved, err := exec.LookPath(python); err == nil {
		t.Setenv("PATH", filepath.Dir(resolved)+string(os.PathListSeparator)+os.Getenv("PATH"))
	}
	t.Setenv("PYTHONPATH", root+string(os.PathListSeparator)+os.Getenv("PYTHONPATH"))
	t.Setenv("CRANE_MCP_ALLOWED_COMMANDS", "python,pythonw,node,"+python)
	store := newControllerStore(t)
	controller := startController(t, store, root)
	enableBuiltinForTest(t, store, controller)

	arguments := map[string]any{
		"code":            "import time\nprint('started', flush=True)\ntime.sleep(5)",
		"timeout_seconds": 1,
	}
	blocked, err := controller.Invoke("crane-builtin", "run_python", arguments)
	if err != nil {
		t.Fatalf("initial built-in Invoke() error = %v", err)
	}
	if status, _ := blocked.Invocation["status"].(string); status != "blocked" {
		t.Fatalf("initial built-in status = %v, invocation = %#v", status, blocked.Invocation)
	}
	if blocked.ApprovalRequestID == "" {
		t.Fatal("run_python did not request exact approval")
	}
	decision, err := controller.DecideApproval(blocked.ApprovalRequestID, "granted", "test-user")
	if err != nil || decision.Status != "granted" {
		t.Fatalf("DecideApproval() = %#v, %v", decision, err)
	}

	result, err := controller.Invoke("crane-builtin", "run_python", arguments)
	if err != nil {
		t.Fatalf("approved built-in Invoke() error = %v", err)
	}
	status, _ := result.Invocation["status"].(string)
	if status != "failed" {
		t.Fatalf("timed-out built-in status = %v, invocation = %#v", status, result.Invocation)
	}
	errorText, _ := result.Invocation["error"].(string)
	if !strings.Contains(errorText, "timed out") {
		t.Fatalf("timed-out built-in error = %q", errorText)
	}
	payload, _ := result.Invocation["result"].(map[string]any)
	text, _ := payload["text"].(string)
	if !strings.Contains(text, "started") {
		t.Fatalf("timed-out built-in result did not retain partial output: %q", text)
	}

	fingerprint := persistence.ApprovalFingerprint("mcp-daemon", "crane-builtin", "run_python", arguments)
	grants, err := store.GrantedApprovalFingerprints("mcp-daemon")
	if err != nil {
		t.Fatalf("GrantedApprovalFingerprints() error = %v", err)
	}
	if hasFingerprint(grants, fingerprint) {
		t.Fatal("exact approval grant survived a timed-out attempt")
	}
	replay, err := controller.Invoke("crane-builtin", "run_python", arguments)
	if err != nil {
		t.Fatalf("replay Invoke() error = %v", err)
	}
	if replayStatus, _ := replay.Invocation["status"].(string); replayStatus != "blocked" {
		t.Fatalf("replay after timeout status = %v, invocation = %#v", replayStatus, replay.Invocation)
	}

	invocations, err := store.ListMCPInvocations(20)
	if err != nil {
		t.Fatalf("ListMCPInvocations() error = %v", err)
	}
	found := false
	for _, invocation := range invocations {
		if invocation.ToolName == "run_python" && invocation.Status == "failed" && strings.Contains(invocation.Error, "timed out") {
			found = true
			break
		}
	}
	if !found {
		t.Fatalf("persisted invocation did not record the timeout: %#v", invocations)
	}
}

func TestControllerStartIncludesStderrOnFailure(t *testing.T) {
	store := newControllerStore(t)
	python := controllerPython(t)
	// Force an immediate failure with identifiable stderr.
	controller := New(store, Config{
		PythonPath:   python,
		PythonArgs:   []string{"-c", "import sys; sys.stderr.write('mcp-start-fail'); sys.exit(7)"},
		StartTimeout: 15 * time.Second,
	})
	err := controller.Start()
	if err == nil {
		t.Fatal("Controller.Start() expected error")
	}
	if !strings.Contains(err.Error(), "mcp-start-fail") {
		t.Fatalf("Start() error = %q, want stderr detail", err)
	}
}

func TestDefaultStartTimeoutIsColdStartSafe(t *testing.T) {
	if defaultStartTimeout < 60*time.Second {
		t.Fatalf("defaultStartTimeout = %s, want >= 60s for packaged cold start", defaultStartTimeout)
	}
}

func TestControllerRepeatedBlockedInvocationReturnsPersistedApprovalID(t *testing.T) {
	root := controllerTestRoot(t)
	python := controllerPython(t)
	t.Setenv("CRANE_MCP_ALLOWED_COMMANDS", "python,pythonw,node,"+python)
	store := newControllerStore(t)
	controller := startController(t, store, root)
	server := persistence.MCPServerRecord{
		ID:                       "approval-dedupe-test",
		Name:                     "Approval Dedupe Test",
		Transport:                "stdio",
		Command:                  python,
		Args:                     []string{filepath.Join(root, "crane", "mcp_runtime", "test_server.py")},
		Enabled:                  true,
		ConnectTimeoutSeconds:    10,
		InvocationTimeoutSeconds: 30,
	}
	if err := controller.AddServer(server); err != nil {
		t.Fatalf("AddServer() error = %v", err)
	}
	if err := controller.Connect(server.ID); err != nil {
		t.Fatalf("Connect() error = %v", err)
	}

	arguments := map[string]any{"record_id": "rec-dedupe"}
	first, err := controller.Invoke(server.ID, "delete_test_record", arguments)
	if err != nil {
		t.Fatalf("first Invoke() error = %v", err)
	}
	second, err := controller.Invoke(server.ID, "delete_test_record", arguments)
	if err != nil {
		t.Fatalf("second Invoke() error = %v", err)
	}
	if first.ApprovalRequestID == "" || first.ApprovalRequestID != second.ApprovalRequestID {
		t.Fatalf("approval IDs = %q, %q; want the same persisted ID", first.ApprovalRequestID, second.ApprovalRequestID)
	}
	decision, err := controller.DecideApproval(second.ApprovalRequestID, "granted", "test-user")
	if err != nil || decision.Status != "granted" {
		t.Fatalf("DecideApproval() = %#v, %v", decision, err)
	}
	allowed, err := controller.Invoke(server.ID, "delete_test_record", arguments)
	if err != nil {
		t.Fatalf("approved Invoke() error = %v", err)
	}
	if text := invocationText(t, allowed); !strings.Contains(text, "rec-dedupe") {
		t.Fatalf("approved result = %q", text)
	}
}

func TestEnsureBuiltinServerUsesAllowedConfiguration(t *testing.T) {
	// Isolate from any runtime installed on the host. Without an explicit home,
	// builtinEntryArg falls back to runtimeenv discovery and would resolve the
	// installed entry script instead of exercising the portable relative path.
	t.Setenv("CRANE_PYTHON_HOME", t.TempDir())
	store := newControllerStore(t)
	controller := New(store, Config{})
	controller.ensureBuiltinServer()

	record, err := store.GetMCPServer("crane-builtin")
	if err != nil {
		t.Fatalf("GetMCPServer() error = %v", err)
	}
	if err := persistence.ValidateMCPServerRecord(record); err != nil {
		t.Fatalf("built-in server failed validation: %v", err)
	}
	if record.Command != "python" {
		t.Fatalf("built-in command = %q, want python", record.Command)
	}
	if len(record.Args) != 1 || record.Args[0] != "crane/mcp_runtime/builtin_entry.py" {
		t.Fatalf("built-in args = %#v", record.Args)
	}
	if len(record.Env) != 0 {
		t.Fatalf("built-in env = %#v, want none", record.Env)
	}
	if record.Enabled {
		t.Fatal("built-in server must be opt-in for autonomous task execution")
	}
}
