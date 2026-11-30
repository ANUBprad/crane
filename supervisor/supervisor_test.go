package supervisor

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"crane/persistence"
	"crane/python_protocol"
)

// TestHelperRuntime runs this test binary as a stand-in Python child process
// when CRANE_TEST_RUNTIME_HELPER=1. It speaks the same versioned NDJSON
// protocol as crane.python_runtime without requiring Python in Go unit tests.
func TestHelperRuntime(t *testing.T) {
	if os.Getenv("CRANE_TEST_RUNTIME_HELPER") != "1" {
		return
	}
	write := func(message any) {
		encoded, err := json.Marshal(message)
		if err != nil {
			return
		}
		_, _ = fmt.Fprintln(os.Stdout, string(encoded))
	}
	write(map[string]any{
		"version": python_protocol.ProtocolVersion, "type": python_protocol.TypeRuntimeIdentity,
		"runtime_version": "0.1.0", "python_version": "helper", "pid": os.Getpid(),
	})

	mode := os.Getenv("CRANE_TEST_RUNTIME_MODE")
	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 0, 64<<10), python_protocol.MaxMessageBytes)
	for scanner.Scan() {
		var message struct {
			Type       string          `json:"type"`
			TaskID     string          `json:"task_id"`
			Resume     bool            `json:"resume"`
			Workspace  string          `json:"workspace"`
			Checkpoint json.RawMessage `json:"checkpoint"`
		}
		if json.Unmarshal(scanner.Bytes(), &message) != nil {
			continue
		}
		switch message.Type {
		case python_protocol.TypeTaskSubmission:
			if message.Resume {
				if mode == "approval-wait" {
					write(map[string]any{
						"version": python_protocol.ProtocolVersion, "type": python_protocol.TypeTaskState,
						"task_id": message.TaskID, "state": "running", "current_step": "resumed_after_approval",
						"graph_steps": 1, "wall_clock_ms": 1, "cancelled": false,
						"checkpoint": message.Checkpoint,
					})
					continue
				}
				if strings.HasPrefix(mode, "crash-") {
					write(taskStateMessage(message.TaskID, "running", "resumed_after_recovery", false))
					write(taskResultMessage(message.TaskID, "succeeded", map[string]any{"response": "recovered-result"}, ""))
					return
				}
				write(map[string]any{
					"version": python_protocol.ProtocolVersion, "type": python_protocol.TypeTaskState,
					"task_id": message.TaskID, "state": "running", "current_step": "resumed_after_restart",
					"graph_steps": 1, "wall_clock_ms": 1, "cancelled": false,
					"checkpoint": message.Checkpoint,
				})
				write(map[string]any{
					"version": python_protocol.ProtocolVersion, "type": python_protocol.TypeTaskEvent,
					"task_id": message.TaskID, "event_type": "workflow_started",
					"payload": map[string]any{"provider": "helper"},
				})
				write(taskResultMessage(message.TaskID, "succeeded", map[string]any{"response": "helper result"}, ""))
				return
			}
			if strings.HasPrefix(mode, "crash-") {
				write(crashCheckpointMessage(message.TaskID, mode))
				write(map[string]any{
					"version": python_protocol.ProtocolVersion, "type": python_protocol.TypeTaskEvent,
					"task_id": message.TaskID, "event_type": "operation_pending",
					"payload": crashPendingOperation(message.TaskID, mode),
				})
				if mode != "crash-unconfirmed" && mode != "crash-approval" {
					write(map[string]any{
						"version": python_protocol.ProtocolVersion, "type": python_protocol.TypeTaskEvent,
						"task_id": message.TaskID, "event_type": "operation_completed",
						"payload": crashCompletedOperation(message.TaskID, mode),
					})
				}
				os.Exit(7)
			}
			if mode == "approval-wait" {
				write(map[string]any{
					"version": python_protocol.ProtocolVersion, "type": python_protocol.TypeTaskState,
					"task_id": message.TaskID, "state": "running", "current_step": "resumed_after_approval",
					"graph_steps": 1, "wall_clock_ms": 1, "cancelled": false,
					"checkpoint": message.Checkpoint,
				})
				continue
			}
			if mode == "wait" {
				write(taskStateMessage(message.TaskID, "running", "executing", false))
				continue
			}
			if mode == "workspace-echo" {
				write(taskStateMessage(message.TaskID, "running", "executing", false))
				write(taskResultMessage(message.TaskID, "succeeded", map[string]any{
					"response":  "helper result",
					"workspace": message.Workspace,
				}, ""))
				return
			}
			write(taskStateMessage(message.TaskID, "running", "executing", false))
			write(map[string]any{
				"version": python_protocol.ProtocolVersion, "type": python_protocol.TypeTaskEvent,
				"task_id": message.TaskID, "event_type": "workflow_started",
				"payload": map[string]any{"provider": "helper"},
			})
			write(taskResultMessage(message.TaskID, "succeeded", map[string]any{"response": "helper result"}, ""))
			return
		case python_protocol.TypeTaskCancellation:
			write(taskStateMessage(message.TaskID, "cancelled", "cancelled", true))
			write(map[string]any{
				"version": python_protocol.ProtocolVersion, "type": python_protocol.TypeTaskEvent,
				"task_id": message.TaskID, "event_type": "cancelled",
				"payload": map[string]any{"reason": "supervisor_request"},
			})
			write(taskResultMessage(message.TaskID, "cancelled", nil, "task cancelled by supervisor request"))
			return
		}
	}
}

func taskStateMessage(id, state, step string, cancelled bool) map[string]any {
	return map[string]any{
		"version": python_protocol.ProtocolVersion, "type": python_protocol.TypeTaskState,
		"task_id": id, "state": state, "current_step": step, "graph_steps": 1,
		"wall_clock_ms": 1, "result_summary": nil, "failure_reason": nil,
		"cancelled": cancelled,
		"checkpoint": map[string]any{
			"task_id": id, "state": state, "current_step": step,
			"cancelled": cancelled, "last_tool_side_effect": nil,
		},
	}
}

func taskResultMessage(id, status string, result any, failure string) map[string]any {
	return map[string]any{
		"version": python_protocol.ProtocolVersion, "type": python_protocol.TypeTaskResult,
		"task_id": id, "status": status, "result": result,
		"result_summary": status, "failure_reason": failure,
		"graph_steps": 2, "wall_clock_ms": 2, "current_step": status,
		"checkpoint": map[string]any{"task_id": id, "state": status, "current_step": status},
	}
}

func crashOperationKind(mode string) string {
	switch mode {
	case "crash-validate", "crash-validation":
		return "generation_validate"
	case "crash-repair":
		return "generation_repair"
	default:
		return "mcp_tool"
	}
}

func crashOperationStep(mode string) string {
	switch mode {
	case "crash-validate", "crash-validation":
		return "validate_project"
	case "crash-repair":
		return "repair_project"
	default:
		return "execute_tool"
	}
}

func crashPendingOperation(taskID, mode string) map[string]any {
	if mode == "crash-approval" {
		return map[string]any{}
	}
	kind := crashOperationKind(mode)
	operation := map[string]any{
		"operation_id":  "op-" + taskID,
		"kind":          kind,
		"step_id":       crashOperationStep(mode),
		"started_at":    1,
		"action_digest": "digest-" + taskID,
	}
	if kind == "mcp_tool" {
		operation["invocation_id"] = "inv-" + taskID
		operation["server_id"] = "builtin"
		operation["tool_name"] = "web_search"
	}
	return operation
}

func crashCompletedOperation(taskID, mode string) map[string]any {
	operation := crashPendingOperation(taskID, mode)
	payload := map[string]any{
		"operation_id":  operation["operation_id"],
		"kind":          operation["kind"],
		"step_id":       operation["step_id"],
		"action_digest": operation["action_digest"],
		"status":        "succeeded",
	}
	if operation["kind"] == "mcp_tool" {
		payload["invocation_id"] = operation["invocation_id"]
		payload["invocation_status"] = "succeeded"
		payload["tool_call"] = map[string]any{
			"invocation_id": operation["invocation_id"],
			"step_id":       operation["step_id"],
			"server_id":     "builtin",
			"tool_name":     "web_search",
			"status":        "succeeded",
		}
		payload["last_action_output"] = map[string]any{
			"step_id": operation["step_id"], "status": "succeeded", "result": "recovered tool evidence",
		}
		return payload
	}
	payload["generation_updates"] = map[string]any{
		"status": "validated", "applied": []any{}, "validation_results": []any{},
	}
	payload["last_action_output"] = map[string]any{"status": "succeeded", "output": map[string]any{"recovered": true}}
	return payload
}

func crashCheckpointMessage(taskID, mode string) map[string]any {
	checkpoint := map[string]any{
		"task_id": taskID, "state": "running", "execution_status": "running",
		"current_step": "executing:" + crashOperationStep(mode), "cancelled": false,
		"plan": []any{map[string]any{
			"step_id": crashOperationStep(mode), "status": "running",
			"description": "evidenced operation", "required_tools": []any{},
		}},
		"pending_steps": []any{crashOperationStep(mode)},
	}
	if mode == "crash-approval" {
		checkpoint = map[string]any{
			"task_id": taskID, "state": "waiting_for_approval",
			"execution_status": "waiting_for_approval", "current_step": "repair_project",
			"generation": map[string]any{"pending_approval": map[string]any{
				"scope":  "generation:repair:" + taskID + ":abc123",
				"reason": "Approve the interrupted repair",
			}},
		}
	} else {
		checkpoint["pending_operation"] = crashPendingOperation(taskID, mode)
		if crashOperationKind(mode) == "mcp_tool" {
			checkpoint["selected_tool"] = map[string]any{"server_id": "builtin", "tool_name": "web_search"}
		}
	}
	return map[string]any{
		"version": python_protocol.ProtocolVersion, "type": python_protocol.TypeTaskState,
		"task_id": taskID, "state": checkpoint["state"], "current_step": checkpoint["current_step"],
		"graph_steps": 1, "wall_clock_ms": 1, "cancelled": false, "checkpoint": checkpoint,
	}
}

// TestNewSupervisor creates a new Supervisor and verifies it is non-nil.
func TestNewSupervisor(t *testing.T) {
	s := New()
	if s == nil {
		t.Fatal("Expected non-nil Supervisor")
	}
}

// TestSupervisorStop verifies Stop() does not panic.
func TestSupervisorStop(t *testing.T) {
	s := New()
	s.Stop() // should not panic
}

func TestMCPSubmissionContextAndToolResultPersistence(t *testing.T) {
	store, err := persistence.NewStore(filepath.Join(t.TempDir(), "crane.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	sup := NewWithStore(store)

	server := persistence.MCPServerRecord{
		ID: "demo", Name: "Demo", Transport: "stdio", Command: "python",
		Args: []string{"server.py"}, Env: map[string]string{"CRANE_MCP_REGION": "private"},
		Enabled: true, ConnectTimeoutSeconds: 5, InvocationTimeoutSeconds: 20,
	}
	if err := store.UpsertMCPServer(server); err != nil {
		t.Fatal(err)
	}
	taskID := "mcp-task"
	fingerprint := persistence.ApprovalFingerprint(taskID, "demo", "delete_test_record", map[string]any{"id": "one"})
	request := persistence.ApprovalRequestRecord{
		ID: "approval-1", TaskID: taskID, ServerID: "demo", ToolName: "delete_test_record",
		Arguments: json.RawMessage(`{"id":"one"}`), Fingerprint: fingerprint,
	}
	if err := store.CreateApprovalRequest(request); err != nil {
		t.Fatal(err)
	}
	if _, err := store.DecideApprovalRequest("approval-1", "granted", "local-user"); err != nil {
		t.Fatal(err)
	}

	servers, grants, err := sup.mcpSubmissionContext(taskID)
	if err != nil {
		t.Fatal(err)
	}
	if len(servers) != 1 || servers[0].Env["CRANE_MCP_REGION"] != "private" {
		t.Fatalf("MCP submission context = %#v", servers)
	}
	if len(grants) != 1 || grants[0] != fingerprint {
		t.Fatalf("approval grants = %#v", grants)
	}

	if _, err := store.CreateTask("mcp-task", "queued", "use a tool"); err != nil {
		t.Fatal(err)
	}
	frame := []byte(`{"version":"0.1.0","type":"tool_result","task_id":"mcp-task","invocation_id":"inv-mcp-1","server_id":"demo","server_name":"Demo","tool_name":"get_test_echo","arguments":{"value":"token=abc123"},"result":{"text":"ok"},"policy_decision":"allowed","duration_ms":4,"status":"succeeded"}`)
	if sup.handleProtocolFrame("mcp-task", &runningTask{id: "mcp-task", done: make(chan struct{})}, frame) {
		t.Fatal("tool_result frame ended the task")
	}
	invocations, err := store.ListMCPInvocations(10)
	if err != nil || len(invocations) != 1 {
		t.Fatalf("ListMCPInvocations() = %#v, %v", invocations, err)
	}
	if strings.Contains(string(invocations[0].Arguments), "abc123") {
		t.Fatalf("tool_result leaked a secret: %s", invocations[0].Arguments)
	}
}

func TestBlockedMCPActionIsApprovableAndGrantIsConsumedOnce(t *testing.T) {
	s, store := newHelperSupervisor(t, "approval-wait")
	taskID := "mcp-approval-task"
	arguments := map[string]any{"url": "https://example.com/docs"}
	fingerprint := persistence.ApprovalFingerprint(taskID, "crane-builtin", "fetch_url", arguments)
	if _, err := store.CreateTask(taskID, "waiting_approval", "fetch the documented page"); err != nil {
		t.Fatal(err)
	}
	checkpoint, err := json.Marshal(map[string]any{
		"task_id":          taskID,
		"state":            "waiting_for_approval",
		"execution_status": "waiting_for_approval",
		"generation": map[string]any{
			"pending_approval": map[string]any{
				"scope":  fingerprint,
				"digest": fingerprint,
				"action": "mcp_tool",
				"reason": "Approve exact MCP action crane-builtin.fetch_url",
			},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := store.SaveTaskState(taskID, checkpoint); err != nil {
		t.Fatal(err)
	}
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()

	blocked := []byte(`{"version":"0.1.0","type":"tool_result","task_id":"mcp-approval-task","invocation_id":"inv-blocked-1","server_id":"crane-builtin","server_name":"Built-in","tool_name":"fetch_url","arguments":{"url":"https://example.com/docs"},"result":{},"error":"This tool requires explicit approval for this exact action","policy_decision":"approval_required","duration_ms":3,"status":"blocked"}`)
	if s.handleProtocolFrame(taskID, &runningTask{id: taskID, done: make(chan struct{})}, blocked) {
		t.Fatal("blocked tool_result frame ended the task")
	}
	approval, err := store.GetApprovalByFingerprint(fingerprint)
	if err != nil {
		t.Fatalf("blocked action did not create an approval request: %v", err)
	}
	if approval.Status != "pending" || approval.TaskID != taskID {
		t.Fatalf("approval request = %#v", approval)
	}

	if _, err := s.ApproveTask(taskID, true, fingerprint+"-wrong"); err == nil {
		t.Fatal("approval with a different exact scope must be rejected")
	}
	if _, err := s.ApproveTask(taskID, true, fingerprint); err != nil {
		t.Fatalf("ApproveTask() = %v", err)
	}
	waitForStatus(t, store, taskID, "running")

	_, grants, err := s.mcpSubmissionContext(taskID)
	if err != nil || len(grants) != 1 || grants[0] != fingerprint {
		t.Fatalf("MCP grants after approval = %#v, %v", grants, err)
	}
	approved, err := store.GetApprovalRequest(approval.ID)
	if err != nil || approved.Status != "granted" {
		t.Fatalf("approval decision = %#v, %v", approved, err)
	}

	authorized := []byte(`{"version":"0.1.0","type":"tool_result","task_id":"mcp-approval-task","invocation_id":"inv-authorized-1","server_id":"crane-builtin","server_name":"Built-in","tool_name":"fetch_url","arguments":{"url":"https://example.com/docs"},"result":{"text":"page body"},"policy_decision":"approval_required","duration_ms":7,"status":"succeeded"}`)
	if s.handleProtocolFrame(taskID, &runningTask{id: taskID, done: make(chan struct{})}, authorized) {
		t.Fatal("authorized tool_result frame ended the task")
	}
	consumed, err := store.GetApprovalRequest(approval.ID)
	if err != nil || consumed.Status != "consumed" {
		t.Fatalf("approval grant was not consumed after one attempt: %#v, %v", consumed, err)
	}
	_, grants, err = s.mcpSubmissionContext(taskID)
	if err != nil || len(grants) != 0 {
		t.Fatalf("consumed approval is still active: %#v, %v", grants, err)
	}
}

func TestMCPApprovalRestartBetweenApprovalAndExecution(t *testing.T) {
	s, store := newHelperSupervisor(t, "approval-wait")
	taskID := "mcp-restart-approval"
	args := map[string]any{"url": "https://example.com/docs"}
	fingerprint := persistence.ApprovalFingerprint(taskID, "crane-builtin", "fetch_url", args)
	if _, err := store.CreateTask(taskID, "waiting_approval", "fetch the documented page"); err != nil {
		t.Fatal(err)
	}
	checkpoint, _ := json.Marshal(map[string]any{
		"task_id": taskID, "state": "waiting_for_approval", "execution_status": "waiting_for_approval",
		"generation": map[string]any{"pending_approval": map[string]any{"scope": fingerprint, "digest": fingerprint, "action": "mcp_tool"}},
	})
	if err := store.SaveTaskState(taskID, checkpoint); err != nil {
		t.Fatal(err)
	}
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	blocked := []byte(`{"version":"0.1.0","type":"tool_result","task_id":"mcp-restart-approval","invocation_id":"inv-blocked-1","server_id":"crane-builtin","server_name":"Built-in","tool_name":"fetch_url","arguments":{"url":"https://example.com/docs"},"result":{},"error":"This tool requires explicit approval for this exact action","policy_decision":"approval_required","duration_ms":3,"status":"blocked"}`)
	if s.handleProtocolFrame(taskID, &runningTask{id: taskID, done: make(chan struct{})}, blocked) {
		t.Fatal("blocked frame ended task")
	}
	approval, err := store.GetApprovalByFingerprint(fingerprint)
	if err != nil {
		t.Fatalf("approval request not created: %v", err)
	}
	s.Stop()

	restarted := NewWithStore(store)
	restarted.pythonRuntimePath = os.Args[0]
	restarted.pythonArgs = []string{"-test.run=^TestHelperRuntime$"}
	t.Setenv("CRANE_TEST_RUNTIME_HELPER", "1")
	t.Setenv("CRANE_TEST_RUNTIME_MODE", "approval-wait")
	if err := restarted.Start(); err != nil {
		t.Fatal(err)
	}
	defer restarted.Stop()
	waitForStatus(t, store, taskID, "waiting_approval")
	if _, err := restarted.ApproveTask(taskID, true, fingerprint); err != nil {
		t.Fatalf("ApproveTask after restart: %v", err)
	}
	waitForStatus(t, store, taskID, "running")

	authorized := []byte(`{"version":"0.1.0","type":"tool_result","task_id":"mcp-restart-approval","invocation_id":"inv-authorized-1","server_id":"crane-builtin","server_name":"Built-in","tool_name":"fetch_url","arguments":{"url":"https://example.com/docs"},"result":{"text":"page body"},"policy_decision":"approval_required","duration_ms":7,"status":"succeeded"}`)
	if restarted.handleProtocolFrame(taskID, &runningTask{id: taskID, done: make(chan struct{})}, authorized) {
		t.Fatal("authorized frame ended task")
	}
	consumed, err := store.GetApprovalRequest(approval.ID)
	if err != nil || consumed.Status != "consumed" {
		t.Fatalf("approval not consumed after restart+execution: %#v, %v", consumed, err)
	}
	_, grants, err := restarted.mcpSubmissionContext(taskID)
	if err != nil || len(grants) != 0 {
		t.Fatalf("grant still active after consumption: %#v, %v", grants, err)
	}
	ckpt, ok := store.GetLatestTaskState(taskID)
	if !ok {
		t.Fatal("checkpoint missing")
	}
	var state map[string]any
	if err := json.Unmarshal(ckpt, &state); err == nil {
		if raw, ok := state["granted_approvals"].([]any); ok {
			for _, g := range raw {
				if g == fingerprint {
					t.Fatalf("consumed grant still in checkpoint: %#v", state["granted_approvals"])
				}
			}
		}
	}
	invocations, err := store.ListMCPInvocations(10)
	if err != nil {
		t.Fatal(err)
	}
	count := 0
	for _, inv := range invocations {
		if inv.TaskID == taskID && inv.ToolName == "fetch_url" && inv.Status == "succeeded" {
			count++
		}
	}
	if count != 1 {
		t.Fatalf("expected exactly 1 succeeded MCP invocation, got %d", count)
	}
}

func TestFinalizeScrubsStaleGrantsFromCheckpointAndDB(t *testing.T) {
	store, err := persistence.NewStore(filepath.Join(t.TempDir(), "crane.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	s := NewWithStore(store)
	taskID := "stale-grant-task"
	if _, err := store.CreateTask(taskID, "running", "test"); err != nil {
		t.Fatal(err)
	}
	fp := persistence.ApprovalFingerprint(taskID, "srv", "tool", map[string]any{"x": 1})
	req := persistence.ApprovalRequestRecord{ID: "req-stale", TaskID: taskID, ServerID: "srv", ToolName: "tool", Arguments: json.RawMessage(`{"x":1}`), Fingerprint: fp}
	if err := store.CreateApprovalRequest(req); err != nil {
		t.Fatal(err)
	}
	if _, err := store.DecideApprovalRequest("req-stale", "granted", "local-user"); err != nil {
		t.Fatal(err)
	}
	ckpt, _ := json.Marshal(map[string]any{"task_id": taskID, "state": "running", "granted_approvals": []string{fp}, "generation": map[string]any{}})
	if err := store.SaveTaskState(taskID, ckpt); err != nil {
		t.Fatal(err)
	}
	if err := s.finalize(taskID, "succeeded", `{"ok":true}`, "", ckpt); err != nil {
		t.Fatal(err)
	}
	consumed, err := store.GetApprovalRequest("req-stale")
	if err != nil || consumed.Status != "consumed" {
		t.Fatalf("stale grant not consumed: %#v %v", consumed, err)
	}
	latest, ok := store.GetLatestTaskState(taskID)
	if !ok {
		t.Fatal("missing checkpoint")
	}
	var state map[string]any
	if err := json.Unmarshal(latest, &state); err != nil {
		t.Fatal(err)
	}
	if raw, ok := state["granted_approvals"].([]any); ok && len(raw) != 0 {
		t.Fatalf("stale grant remained in checkpoint: %#v", raw)
	}
}

// TestVersion verifies the Version() function returns the expected version string.
func TestVersion(t *testing.T) {
	ver := Version()
	if ver == "" {
		t.Fatal("Expected non-empty version string")
	}
	if ver != "0.1.0" {
		t.Fatalf("Expected version 0.1.0, got: %s", ver)
	}
}

// TestHealthCheck verifies HealthCheck() does not panic.
func TestHealthCheck(t *testing.T) {
	err := HealthCheck()
	// Should not panic; may return an error if the default store is unavailable.
	_ = err
}

// TestPersistentState_jsonMarshalUnmarshal verifies that TaskState can be
// marshaled and unmarshaled correctly via JSON.
func TestPersistentState_jsonMarshalUnmarshal(t *testing.T) {
	state := python_protocol.TaskState{
		Message: python_protocol.Message{
			Version: python_protocol.ProtocolVersion,
			Type:    python_protocol.TypeTaskState,
		},
		TaskId:      "test-struct-1",
		State:       "running",
		CurrentStep: "initialization",
		GraphSteps:  0,
		WallClockMs: 0,
		Cancelled:   false,
	}
	data, err := json.Marshal(state)
	if err != nil {
		t.Fatalf("Failed to marshal TaskState: %v", err)
	}
	if len(data) == 0 {
		t.Fatal("Expected non-empty marshalled data")
	}

	var decoded python_protocol.TaskState
	err = json.Unmarshal(data, &decoded)
	if err != nil {
		t.Fatalf("Failed to unmarshal TaskState: %v", err)
	}
	if decoded.TaskId != "test-struct-1" {
		t.Fatalf("Expected task_id test-struct-1, got: %s", decoded.TaskId)
	}
}

func TestSupervisorLifecycleAndRuntimeProbe(t *testing.T) {
	store, err := persistence.NewStore(filepath.Join(t.TempDir(), "crane.db"))
	if err != nil {
		t.Fatal(err)
	}
	supervisor := NewWithStore(store)
	defer supervisor.Close()
	if supervisor.IsRunning() {
		t.Fatal("supervisor reported running before Start()")
	}
	if err := supervisor.Start(); err != nil {
		t.Fatalf("Start() error = %v", err)
	}
	if !supervisor.IsRunning() {
		t.Fatal("supervisor did not report running after Start()")
	}
	if err := supervisor.HealthCheck(); err != nil {
		t.Fatalf("HealthCheck() error = %v", err)
	}

	if _, err := exec.LookPath("python"); err != nil {
		t.Skip("python is not available on PATH")
	}
	root, err := filepath.Abs("..")
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv("CRANE_PYTHON_HOME", root)
	t.Setenv("CRANE_PYTHON", "python")
	available, detail := supervisor.RuntimeAvailable()
	if !available || detail == "" {
		t.Fatalf("RuntimeAvailable() = %v, %q", available, detail)
	}

	supervisor.Stop()
	if supervisor.IsRunning() {
		t.Fatal("supervisor still reported running after Stop()")
	}
	if err := supervisor.HealthCheck(); err == nil {
		t.Fatal("HealthCheck() succeeded after Stop()")
	}
}

func newHelperSupervisor(t *testing.T, mode string) (*Supervisor, *persistence.Store) {
	t.Helper()
	store, err := persistence.NewStore(filepath.Join(t.TempDir(), "crane.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = store.Close() })
	s := NewWithStore(store)
	s.pythonRuntimePath = os.Args[0]
	s.pythonArgs = []string{"-test.run=^TestHelperRuntime$"}
	t.Setenv("CRANE_TEST_RUNTIME_HELPER", "1")
	t.Setenv("CRANE_TEST_RUNTIME_MODE", mode)
	return s, store
}

func waitForStatus(t *testing.T, store *persistence.Store, id, status string) persistence.TaskRecord {
	t.Helper()
	deadline := time.Now().Add(8 * time.Second)
	for time.Now().Before(deadline) {
		record, err := store.GetTaskRecord(id)
		if err == nil && record.Status == status {
			return record
		}
		time.Sleep(20 * time.Millisecond)
	}
	record, err := store.GetTaskRecord(id)
	if err != nil {
		t.Fatalf("GetTaskRecord(%q): %v", id, err)
	}
	t.Fatalf("task %q status = %q, want %q", id, record.Status, status)
	return record
}

func hasEventType(events []persistence.TaskEvent, eventType string) bool {
	for _, event := range events {
		if event.Type == eventType {
			return true
		}
	}
	return false
}

func TestAdmitTaskExecutesAndPersistsResult(t *testing.T) {
	s, store := newHelperSupervisor(t, "success")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()

	if _, err := s.AdmitTask("exec-task", "do useful work"); err != nil {
		t.Fatalf("AdmitTask() error = %v", err)
	}
	record := waitForStatus(t, store, "exec-task", "succeeded")
	if record.Result == "" || record.Result != `{"response":"helper result"}` {
		t.Fatalf("unexpected persisted result: %q", record.Result)
	}
	if record.WorkflowRef == "" {
		t.Fatal("workflow reference was not persisted")
	}
	checkpoint, ok := store.GetLatestTaskState("exec-task")
	if !ok || !json.Valid(checkpoint) {
		t.Fatalf("checkpoint was not persisted: %s", checkpoint)
	}
	events, err := store.GetTaskEventsAfter("exec-task", 0, 100)
	if err != nil {
		t.Fatal(err)
	}
	for _, required := range []string{"task_admitted", "task_starting", "checkpoint", "workflow_started", "task_finished"} {
		if !hasEventType(events, required) {
			t.Fatalf("missing persisted event %q in %#v", required, events)
		}
	}
}

func TestAdmitTasksKeepWorkspaceContextIsolated(t *testing.T) {
	s, store := newHelperSupervisor(t, "workspace-echo")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()

	workspaceA, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	workspaceB, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	tasks := map[string]string{
		"workspace-task-a": workspaceA,
		"workspace-task-b": workspaceB,
	}
	for taskID, workspace := range tasks {
		if _, err := s.AdmitTaskWithContext(taskID, "inspect the authorized project", "", nil, workspace); err != nil {
			t.Fatalf("AdmitTaskWithContext(%q): %v", taskID, err)
		}
	}
	for taskID, workspace := range tasks {
		record := waitForStatusTimeout(t, store, taskID, "succeeded", 20*time.Second)
		if record.Workspace != workspace {
			t.Fatalf("task %q persisted workspace = %q, want %q", taskID, record.Workspace, workspace)
		}
		var result map[string]string
		if err := json.Unmarshal([]byte(record.Result), &result); err != nil {
			t.Fatal(err)
		}
		if result["workspace"] != workspace {
			t.Fatalf("task %q runtime workspace = %q, want %q", taskID, result["workspace"], workspace)
		}
	}
}

func TestAdmissionRejectsDuplicateTask(t *testing.T) {
	s, _ := newHelperSupervisor(t, "success")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()
	if _, err := s.AdmitTask("duplicate-task", "first"); err != nil {
		t.Fatal(err)
	}
	_, err := s.AdmitTask("duplicate-task", "second")
	if !errors.Is(err, persistence.ErrDuplicateTask) {
		t.Fatalf("duplicate admission error = %v, want ErrDuplicateTask", err)
	}
}

func TestCancelTaskConfirmsPythonOutcome(t *testing.T) {
	s, store := newHelperSupervisor(t, "wait")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()
	if _, err := s.AdmitTask("cancel-task", "long running work"); err != nil {
		t.Fatal(err)
	}
	waitForStatus(t, store, "cancel-task", "running")
	record, err := s.CancelTask("cancel-task")
	if err != nil {
		t.Fatalf("CancelTask() error = %v", err)
	}
	if record.Status != "cancelled" {
		t.Fatalf("status after cancel = %q (result=%q error=%q), want cancelled", record.Status, record.Result, record.Error)
	}
	events, err := store.GetTaskEventsAfter("cancel-task", 0, 100)
	if err != nil {
		t.Fatal(err)
	}
	if !hasEventType(events, "cancellation_requested") || !hasEventType(events, "cancelled") {
		t.Fatalf("cancellation events missing: %#v", events)
	}
}

func newRealPythonSupervisor(t *testing.T) (*Supervisor, *persistence.Store) {
	t.Helper()
	if _, err := exec.LookPath("python"); err != nil {
		t.Skip("python is not available on PATH")
	}
	root, err := filepath.Abs("..")
	if err != nil {
		t.Fatal(err)
	}
	store, err := persistence.NewStore(filepath.Join(t.TempDir(), "crane.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = store.Close() })
	s := NewWithStore(store)
	s.SetPythonRuntime("python")
	t.Setenv("CRANE_PYTHON_HOME", root)
	return s, store
}

func waitForStatusTimeout(t *testing.T, store *persistence.Store, id, status string, timeout time.Duration) persistence.TaskRecord {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		record, err := store.GetTaskRecord(id)
		if err == nil && record.Status == status {
			return record
		}
		time.Sleep(25 * time.Millisecond)
	}
	record, err := store.GetTaskRecord(id)
	if err != nil {
		t.Fatalf("GetTaskRecord(%q): %v", id, err)
	}
	t.Fatalf("task %q status = %q, want %q", id, record.Status, status)
	return record
}

func TestRealPythonRuntimeExecutesThroughLangGraph(t *testing.T) {
	s, store := newRealPythonSupervisor(t)
	t.Setenv("CRANE_MODEL_PROVIDER", "local")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()
	if _, err := s.AdmitTask("real-python-task", "Review this repository for execution facts"); err != nil {
		t.Fatal(err)
	}
	record := waitForStatusTimeout(t, store, "real-python-task", "succeeded", 30*time.Second)
	if !strings.Contains(record.Result, `"execution_mode":"deterministic_local"`) {
		t.Fatalf("unexpected real Python result: %q", record.Result)
	}
	if !strings.Contains(record.Result, `"model_output":null`) {
		t.Fatalf("deterministic mode invented model output: %q", record.Result)
	}
}

func TestRealPythonRuntimeProviderFailureIsExplicit(t *testing.T) {
	s, store := newRealPythonSupervisor(t)
	t.Setenv("CRANE_MODEL_PROVIDER", "ollama")
	t.Setenv("CRANE_MODEL", "")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()
	if _, err := s.AdmitTask("provider-failure-task", "This task must not silently fall back"); err != nil {
		t.Fatal(err)
	}
	record := waitForStatusTimeout(t, store, "provider-failure-task", "failed", 30*time.Second)
	if !strings.Contains(record.Result, `"code":"provider_not_configured"`) {
		t.Fatalf("unexpected provider failure result: %q", record.Result)
	}
	if strings.Contains(record.Result, `"execution_mode":"deterministic_local"`) {
		t.Fatalf("provider failure silently fell back: %q", record.Result)
	}
}

// useFakeLangChainOllama keeps the supervisor integration tests fast while
// preserving the real provider configuration, LangGraph and SQLite path. The
// real ChatOllama constructor is covered separately by the Python tests.
func useFakeLangChainOllama(t *testing.T) {
	t.Helper()
	dir := t.TempDir()
	stub := `import os


class _Response:
    def __init__(self, content):
        self.content = content


class ChatOllama:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def invoke(self, prompt):
        if os.environ.get("CRANE_TEST_FAKE_CHAT_FAILURE") == "1":
            raise RuntimeError("mocked invocation failure")
        return _Response("Mocked Ollama response")
`
	if err := os.WriteFile(filepath.Join(dir, "langchain_ollama.py"), []byte(stub), 0o600); err != nil {
		t.Fatal(err)
	}
	existing := os.Getenv("PYTHONPATH")
	if existing == "" {
		t.Setenv("PYTHONPATH", dir)
		return
	}
	t.Setenv("PYTHONPATH", dir+string(os.PathListSeparator)+existing)
}

func fakeOllamaServer() *httptest.Server {
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/tags" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprint(w, `{"models":[{"name":"crane-test:latest"}]}`)
	}))
}

func TestRealPythonRuntimeOllamaProviderPersistsModelOutput(t *testing.T) {
	server := fakeOllamaServer()
	defer server.Close()
	s, store := newRealPythonSupervisor(t)
	t.Setenv("CRANE_MODEL_PROVIDER", "ollama")
	t.Setenv("CRANE_MODEL", "crane-test:latest")
	t.Setenv("OLLAMA_HOST", server.URL)
	useFakeLangChainOllama(t)
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()
	if _, err := s.AdmitTask("ollama-provider-task", "Return a concise mocked provider response"); err != nil {
		t.Fatal(err)
	}
	record := waitForStatusTimeout(t, store, "ollama-provider-task", "succeeded", 55*time.Second)
	for _, expected := range []string{
		`"execution_mode":"langchain_ollama"`,
		`"provider":"ollama"`,
		`"model":"crane-test:latest"`,
		`"model_output":"Mocked Ollama response"`,
	} {
		if !strings.Contains(record.Result, expected) {
			t.Fatalf("persisted result missing %s: %q", expected, record.Result)
		}
	}
}

func TestRealPythonRuntimeOllamaFailurePersistsWithoutFallback(t *testing.T) {
	server := fakeOllamaServer()
	defer server.Close()
	s, store := newRealPythonSupervisor(t)
	t.Setenv("CRANE_MODEL_PROVIDER", "ollama")
	t.Setenv("CRANE_MODEL", "crane-test:latest")
	t.Setenv("OLLAMA_HOST", server.URL)
	t.Setenv("CRANE_TEST_FAKE_CHAT_FAILURE", "1")
	useFakeLangChainOllama(t)
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()
	if _, err := s.AdmitTask("ollama-failure-task", "This task must not silently fall back"); err != nil {
		t.Fatal(err)
	}
	record := waitForStatusTimeout(t, store, "ollama-failure-task", "failed", 55*time.Second)
	if !strings.Contains(record.Result, `"code":"provider_invocation_failed"`) {
		t.Fatalf("unexpected Ollama failure result: %q", record.Result)
	}
	if strings.Contains(record.Result, `"execution_mode":"deterministic_local"`) {
		t.Fatalf("Ollama failure fell back to deterministic local: %q", record.Result)
	}
	if record.Status != "failed" {
		t.Fatalf("expected failed status, got %q", record.Status)
	}
}

func TestCancelImmediatelyAfterAdmissionStaysCancelled(t *testing.T) {
	s, store := newHelperSupervisor(t, "wait")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()

	ids := make([]string, 0, 10)
	cancelledIDs := make([]string, 0, 10)
	for i := 0; i < 10; i++ {
		id := fmt.Sprintf("race-cancel-%d", i)
		ids = append(ids, id)
		if _, err := s.AdmitTask(id, "cancel before registration"); err != nil {
			t.Fatal(err)
		}
		record, err := s.CancelTask(id)
		if err != nil {
			t.Fatalf("CancelTask(%q) error = %v", id, err)
		}
		if record.Status == "cancelled" {
			cancelledIDs = append(cancelledIDs, id)
			continue
		}
		if isTerminal(record.Status) {
			// A helper can race to a terminal state before cancellation is recorded;
			// the safety property below still applies to confirmed cancellations.
			t.Logf("CancelTask(%q) raced to terminal status %q before cancellation was confirmed", id, record.Status)
			continue
		}
		t.Fatalf("CancelTask(%q) status = %q, want cancelled", id, record.Status)
	}
	if len(cancelledIDs) == 0 {
		t.Fatal("expected at least one confirmed cancellation in race test")
	}
	// Give any already-started child time to report a late result; that result
	// must not overwrite the supervisor's confirmed cancellation.
	time.Sleep(500 * time.Millisecond)
	for _, id := range cancelledIDs {
		record, err := store.GetTaskRecord(id)
		if err != nil {
			t.Fatal(err)
		}
		if record.Status != "cancelled" {
			t.Fatalf("task %q status drifted to %q after cancellation", id, record.Status)
		}
	}
}

func TestTaskExecutionTimeoutAllowsBoundedLocalInference(t *testing.T) {
	if taskExecutionTimeout < 180*time.Second || taskExecutionTimeout > 300*time.Second {
		t.Fatalf("taskExecutionTimeout = %s, want a bounded timeout that allows a cold local model", taskExecutionTimeout)
	}
}

func TestApprovalCheckpointSurvivesSupervisorRestartAndResumesExactGrant(t *testing.T) {
	s, store := newHelperSupervisor(t, "approval-wait")
	taskID := "restart-approval-task"
	scope := "generation:repair:restart-approval-task:abc123"
	if _, err := store.CreateTask(taskID, "queued", "continue the approved repair"); err != nil {
		t.Fatal(err)
	}
	if err := store.UpdateTaskStatus(taskID, "waiting_approval"); err != nil {
		t.Fatal(err)
	}
	pausedAt := float64(time.Now().Add(-45*time.Second).UnixNano()) / float64(time.Second)
	checkpointValue := map[string]any{
		"state":            "waiting_for_approval",
		"execution_status": "waiting_for_approval",
		"current_step":     "repair_project",
		"approval_wait_ms": 30_000,
		"paused_at":        pausedAt,
		"generation": map[string]any{
			"pending_approval": map[string]any{
				"scope":  scope,
				"reason": "Approve the generated repair",
			},
		},
	}
	checkpoint, err := json.Marshal(checkpointValue)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.SaveTaskState(taskID, checkpoint); err != nil {
		t.Fatal(err)
	}
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	waitForStatus(t, store, taskID, "waiting_approval")
	s.Stop()

	// A fresh supervisor instance must rediscover the persisted approval scope.
	restarted := NewWithStore(store)
	restarted.pythonRuntimePath = os.Args[0]
	restarted.pythonArgs = []string{"-test.run=^TestHelperRuntime$"}
	if err := restarted.Start(); err != nil {
		t.Fatal(err)
	}
	defer restarted.Stop()
	record, err := store.GetTaskRecord(taskID)
	if err != nil {
		t.Fatal(err)
	}
	if record.Status != "waiting_approval" || record.PendingApprovalScope != scope ||
		record.PendingApprovalReason != "Approve the generated repair" {
		t.Fatalf("approval request was not preserved after restart: %#v", record)
	}
	if _, err := restarted.ApproveTask(taskID, true, scope+"-wrong"); err == nil {
		t.Fatal("approval with a different scope must be rejected after restart")
	}
	if _, err := restarted.ApproveTask(taskID, true, scope); err != nil {
		t.Fatalf("ApproveTask() after restart: %v", err)
	}
	waitForStatus(t, store, taskID, "running")
	resumed, ok := store.GetLatestTaskState(taskID)
	if !ok {
		t.Fatal("resumed checkpoint was not persisted")
	}
	var state map[string]any
	if err := json.Unmarshal(resumed, &state); err != nil {
		t.Fatal(err)
	}
	if envelopeType, _ := state["type"].(string); envelopeType == python_protocol.TypeTaskState {
		t.Fatalf("persisted state is a protocol envelope, not a resumable checkpoint: %#v", state)
	}
	grants, _ := state["granted_approvals"].([]any)
	found := false
	for _, grant := range grants {
		if grant == scope {
			found = true
		}
	}
	if !found {
		t.Fatalf("exact approval scope was not forwarded into resumed checkpoint: %#v", state)
	}
	if currentStep, _ := state["current_step"].(string); currentStep != "repair_project" {
		t.Fatalf("resumed checkpoint lost workflow step: %#v", state)
	}
	if waitMS, ok := state["approval_wait_ms"].(float64); !ok || waitMS != 30_000 {
		t.Fatalf("resumed checkpoint lost approval wait accounting: %#v", state)
	}
	if resumedPausedAt, ok := state["paused_at"].(float64); !ok || resumedPausedAt != pausedAt {
		t.Fatalf("resumed checkpoint lost approval pause timestamp: %#v", state)
	}
	if _, err := restarted.CancelTask(taskID); err != nil {
		t.Fatalf("cancel resumed helper task: %v", err)
	}
}

func TestStartupRecoveryPolicies(t *testing.T) {
	t.Run("queued task resumes", func(t *testing.T) {
		s, store := newHelperSupervisor(t, "success")
		if _, err := store.CreateTask("recover-queued", "queued", "work"); err != nil {
			t.Fatal(err)
		}
		if err := s.Start(); err != nil {
			t.Fatal(err)
		}
		defer s.Stop()
		waitForStatus(t, store, "recover-queued", "succeeded")
	})

	t.Run("ambiguous running task fails safely", func(t *testing.T) {
		s, store := newHelperSupervisor(t, "success")
		if _, err := store.CreateTask("recover-ambiguous", "queued", "work"); err != nil {
			t.Fatal(err)
		}
		if err := store.UpdateTaskStatus("recover-ambiguous", "running"); err != nil {
			t.Fatal(err)
		}
		if err := store.SaveTaskState("recover-ambiguous", []byte(`{"state":"running","current_step":"executing","selected_tool":{"name":"mutation"}}`)); err != nil {
			t.Fatal(err)
		}
		if err := s.Start(); err != nil {
			t.Fatal(err)
		}
		defer s.Stop()
		record := waitForStatus(t, store, "recover-ambiguous", "failed")
		if record.Result != `{"code":"ambiguous_recovery"}` {
			t.Fatalf("unexpected recovery result: %q", record.Result)
		}
	})

	t.Run("unconfirmed cancellation fails", func(t *testing.T) {
		s, store := newHelperSupervisor(t, "success")
		if _, err := store.CreateTask("recover-cancelling", "queued", "work"); err != nil {
			t.Fatal(err)
		}
		if err := store.UpdateTaskStatus("recover-cancelling", "cancelling"); err != nil {
			t.Fatal(err)
		}
		if err := s.Start(); err != nil {
			t.Fatal(err)
		}
		defer s.Stop()
		record := waitForStatus(t, store, "recover-cancelling", "failed")
		if record.Result != `{"code":"cancellation_unconfirmed"}` {
			t.Fatalf("unexpected recovery result: %q", record.Result)
		}
	})

	t.Run("waiting approval is preserved", func(t *testing.T) {
		s, store := newHelperSupervisor(t, "success")
		if _, err := store.CreateTask("recover-approval", "queued", "work"); err != nil {
			t.Fatal(err)
		}
		if err := store.UpdateTaskStatus("recover-approval", "waiting_approval"); err != nil {
			t.Fatal(err)
		}
		if err := s.Start(); err != nil {
			t.Fatal(err)
		}
		defer s.Stop()
		waitForStatus(t, store, "recover-approval", "waiting_approval")
	})
}

type discardWriteCloser struct{}

func (discardWriteCloser) Write(data []byte) (int, error) { return len(data), nil }
func (discardWriteCloser) Close() error                   { return nil }

func TestRetiredRuntimeCannotOverwriteApprovedCheckpoint(t *testing.T) {
	s, store := newHelperSupervisor(t, "success")
	taskID := "retired-runtime-task"
	if _, err := store.CreateTask(taskID, "running", "work"); err != nil {
		t.Fatal(err)
	}
	checkpoint := []byte(`{"state":"running","execution_status":"running","current_step":"repair_project"}`)
	if err := store.SaveTaskState(taskID, checkpoint); err != nil {
		t.Fatal(err)
	}

	active := &runningTask{
		id:     taskID,
		cancel: func() {},
		stdin:  discardWriteCloser{},
		done:   make(chan struct{}),
	}
	s.active[taskID] = active
	s.retireActiveTask(taskID)

	if !active.retired.Load() {
		t.Fatal("active runtime was not marked retired")
	}
	if _, exists := s.active[taskID]; exists {
		t.Fatal("retired runtime remained registered as active")
	}
	if err := active.finish(s, "failed", `{"code":"stale"}`, "stale runtime result", nil); err != nil {
		t.Fatalf("retired finish() error = %v", err)
	}

	record, err := store.GetTaskRecord(taskID)
	if err != nil {
		t.Fatal(err)
	}
	if record.Status != "running" {
		t.Fatalf("retired runtime changed task status to %q", record.Status)
	}
	latest, ok := store.GetLatestTaskState(taskID)
	if !ok || string(latest) != string(checkpoint) {
		t.Fatalf("retired runtime overwrote the approved checkpoint: %s", latest)
	}
}
