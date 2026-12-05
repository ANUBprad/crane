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
	"runtime"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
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

// TestStartAfterStopInstallsLiveContext guards against the lifecycle race where
// Start observed the canceled context left by Stop, marked the supervisor
// running, and admitted tasks that could never execute.
func TestStartAfterStopInstallsLiveContext(t *testing.T) {
	s, store := newHelperSupervisor(t, "success")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	s.Stop()
	if s.IsRunning() {
		t.Fatal("supervisor still reported running after Stop()")
	}
	if err := s.Start(); err != nil {
		t.Fatalf("Start() after Stop() error = %v", err)
	}
	defer s.Stop()
	if ctx := s.lifecycleContext(); ctx == nil || ctx.Err() != nil {
		t.Fatalf("lifecycle context after Start() = %v, want a live context", ctx)
	}
	if _, err := s.AdmitTask("restart-task", "run after restart"); err != nil {
		t.Fatalf("AdmitTask() after restart error = %v", err)
	}
	waitForStatus(t, store, "restart-task", "succeeded")
}

// TestRequestShutdownMarksSupervisorStopped guards against RequestShutdown
// leaving the supervisor marked running with a canceled context.
func TestRequestShutdownMarksSupervisorStopped(t *testing.T) {
	s, store := newHelperSupervisor(t, "success")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	if err := s.RequestShutdown(); err != nil {
		t.Fatalf("RequestShutdown() error = %v", err)
	}
	if s.IsRunning() {
		t.Fatal("supervisor still reported running after RequestShutdown()")
	}
	if err := s.Start(); err != nil {
		t.Fatalf("Start() after RequestShutdown() error = %v", err)
	}
	defer s.Stop()
	if _, err := s.AdmitTask("shutdown-restart-task", "run after shutdown"); err != nil {
		t.Fatalf("AdmitTask() after restart error = %v", err)
	}
	waitForStatus(t, store, "shutdown-restart-task", "succeeded")
}

// TestConcurrentStartStopLeavesConsistentState exercises Start and Stop from
// multiple goroutines. A supervisor that ends up running must own a live
// lifecycle context, and a final Start must accept and execute work.
func TestConcurrentStartStopLeavesConsistentState(t *testing.T) {
	s, store := newHelperSupervisor(t, "success")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}

	const callers = 20
	var wg sync.WaitGroup
	begin := make(chan struct{})
	for index := 0; index < callers; index++ {
		wg.Add(1)
		go func(slot int) {
			defer wg.Done()
			<-begin
			if slot%2 == 0 {
				if err := s.Start(); err != nil {
					t.Errorf("concurrent Start() error = %v", err)
				}
				return
			}
			s.Stop()
		}(index)
	}
	close(begin)
	wg.Wait()

	if s.IsRunning() {
		if ctx := s.lifecycleContext(); ctx == nil || ctx.Err() != nil {
			t.Fatalf("running supervisor has lifecycle context %v, want a live context", ctx)
		}
	}

	if err := s.Start(); err != nil {
		t.Fatalf("Start() after concurrent lifecycle calls error = %v", err)
	}
	defer s.Stop()
	if _, err := s.AdmitTask("concurrent-lifecycle-task", "run after concurrent lifecycle calls"); err != nil {
		t.Fatalf("AdmitTask() error = %v", err)
	}
	waitForStatus(t, store, "concurrent-lifecycle-task", "succeeded")
}

// TestShutdownWaitsForInFlightAdmission pauses an admission immediately before
// it registers the task, starts shutdown, and verifies shutdown parks on the
// admission gate. Once released, shutdown must not return until the admitted
// task goroutine has finished.
func TestShutdownWaitsForInFlightAdmission(t *testing.T) {
	s, _ := newHelperSupervisor(t, "success")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}

	beforeAdd := make(chan struct{})
	releaseAdd := make(chan struct{})
	taskFinished := make(chan struct{})
	var beforeAddOnce, taskFinishedOnce sync.Once
	s.admissionTestHooks = &admissionTestHooks{
		beforeAdd: func() {
			beforeAddOnce.Do(func() {
				close(beforeAdd)
				<-releaseAdd
			})
		},
		afterTask: func() { taskFinishedOnce.Do(func() { close(taskFinished) }) },
	}

	admitErr := make(chan error, 1)
	go func() {
		_, err := s.AdmitTask("inflight-admission", "work")
		admitErr <- err
	}()

	<-beforeAdd // The admission holds the read gate and has not called wg.Add.

	stopDone := make(chan struct{})
	go func() {
		s.Stop()
		close(stopDone)
	}()

	// A pending writer makes TryRLock fail. Spin until shutdown is parked on
	// the admission write lock, which proves it has not reached wg.Wait.
	deadline := time.Now().Add(5 * time.Second)
	for {
		if s.admissionMu.TryRLock() {
			s.admissionMu.RUnlock()
			select {
			case <-stopDone:
				t.Fatal("shutdown returned while an admission was still in flight")
			default:
			}
			if time.Now().After(deadline) {
				t.Fatal("shutdown did not reach the admission gate")
			}
			runtime.Gosched()
			continue
		}
		break
	}

	select {
	case <-stopDone:
		t.Fatal("shutdown returned while an admission was still in flight")
	default:
	}

	close(releaseAdd)
	if err := <-admitErr; err != nil {
		t.Fatalf("AdmitTask() error = %v", err)
	}
	<-stopDone

	// Stop waits on wg and the task goroutine closes taskFinished before
	// wg.Done, so this signal is already closed whenever Stop returns.
	select {
	case <-taskFinished:
	default:
		t.Fatal("shutdown returned before the admitted task was accounted for")
	}
}

// TestStartAfterTimedOutShutdownDoesNotRecoverOwnedTask proves a new lifecycle
// cannot recover a durable task while its previous execution is still alive
// after a shutdown timeout. The old goroutine is held at a barrier before it
// touches durable state, so the interleaving is deterministic.
func TestStartAfterTimedOutShutdownDoesNotRecoverOwnedTask(t *testing.T) {
	s, store := newHelperSupervisor(t, "success")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}

	const taskID = "owned-task"
	entered := make(chan struct{})
	release := make(chan struct{})
	finished := make(chan struct{}, 4)
	var gateOnce sync.Once
	var executions int32
	s.admissionTestHooks = &admissionTestHooks{
		beforeExecute: func(id string) {
			if id != taskID {
				return
			}
			atomic.AddInt32(&executions, 1)
			gateOnce.Do(func() {
				close(entered)
				<-release
			})
		},
		afterTask: func() { finished <- struct{}{} },
	}

	if _, err := s.AdmitTask(taskID, "work"); err != nil {
		t.Fatalf("AdmitTask() error = %v", err)
	}
	<-entered // The goroutine owns the task and has not executed durable work.
	_, timedOutWG := s.lifecycleSnapshot()

	// Force a shutdown timeout while that execution is still owned.
	s.shutdownTimeout = 25 * time.Millisecond
	s.Stop()
	if s.IsRunning() {
		t.Fatal("supervisor still reported running after timed-out Stop()")
	}
	if got := atomic.LoadInt32(&executions); got != 1 {
		t.Fatalf("executions before restart = %d, want 1", got)
	}

	// Start again while the old execution is still winding down. Recovery must
	// skip the still-owned task instead of scheduling a duplicate runtime.
	if err := s.Start(); err != nil {
		t.Fatalf("Start() after timed-out shutdown error = %v", err)
	}
	_, restartedWG := s.lifecycleSnapshot()
	if restartedWG == timedOutWG {
		t.Fatal("Start reused the WaitGroup left behind by the timed-out shutdown")
	}
	if got := atomic.LoadInt32(&executions); got != 1 {
		t.Fatalf("recovery scheduled a duplicate execution for a still-owned task: %d", got)
	}
	record, err := store.GetTaskRecord(taskID)
	if err != nil {
		t.Fatal(err)
	}
	if record.Status != "queued" {
		t.Fatalf("still-owned task status = %q, want queued (recovery must not mutate it)", record.Status)
	}

	// Release the old execution. It is bound to the canceled lifecycle and must
	// exit without performing work or releasing the task prematurely.
	close(release)
	<-finished // afterTask fires after ownership release.
	s.shutdownTimeout = 10 * time.Second

	if got := atomic.LoadInt32(&executions); got != 1 {
		t.Fatalf("executions after old execution exited = %d, want 1", got)
	}

	// With the previous execution quiesced, a later lifecycle recovers the
	// durable task exactly once.
	if err := s.RequestShutdown(); err != nil {
		t.Fatalf("RequestShutdown() after quiescence error = %v", err)
	}
	if err := s.Start(); err != nil {
		t.Fatalf("Start() after quiescence error = %v", err)
	}
	defer s.Stop()
	waitForStatus(t, store, taskID, "succeeded")
	if got := atomic.LoadInt32(&executions); got != 2 {
		t.Fatalf("total executions after recovery = %d, want 2 (one aborted, one recovered)", got)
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

// TestMain lets the test binary act as a deterministic health-check fixture.
// When the supervisor launches it with the production health arguments, the
// helper records the invocation and emits the configured response without
// starting the Go test framework or parsing flags.
func TestMain(m *testing.M) {
	if os.Getenv(testHealthHelperEnv) == "1" {
		os.Exit(runTestHealthHelper())
	}
	os.Exit(m.Run())
}

const (
	testHealthHelperEnv  = "CRANE_TEST_HEALTH_HELPER"
	testHealthModeEnv    = "CRANE_TEST_HEALTH_MODE"
	testHealthCounterEnv = "CRANE_TEST_HEALTH_COUNTER"
	testHealthDelayEnv   = "CRANE_TEST_HEALTH_DELAY_MS"
	testHealthGateEnv    = "CRANE_TEST_HEALTH_GATE"
)

func runTestHealthHelper() int {
	if counter := os.Getenv(testHealthCounterEnv); counter != "" {
		if file, err := os.OpenFile(counter, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600); err == nil {
			_, _ = fmt.Fprintln(file, "probe")
			_ = file.Close()
		}
	}
	writeHealthy := func() {
		fmt.Printf(`{"protocol":"crane-agent/%s","status":"healthy","version":%q,"python_version":"test"}`+"\n",
			python_protocol.ProtocolVersion, python_protocol.ProtocolVersion)
	}
	switch os.Getenv(testHealthModeEnv) {
	case "delay":
		delay := 300
		if raw := os.Getenv(testHealthDelayEnv); raw != "" {
			if parsed, err := strconv.Atoi(raw); err == nil && parsed > 0 {
				delay = parsed
			}
		}
		time.Sleep(time.Duration(delay) * time.Millisecond)
		writeHealthy()
	case "slow":
		time.Sleep(10 * time.Second)
		writeHealthy()
	case "gate":
		gate := os.Getenv(testHealthGateEnv)
		deadline := time.Now().Add(15 * time.Second)
		for {
			if _, err := os.Stat(gate); err == nil {
				break
			}
			if time.Now().After(deadline) {
				return 4
			}
			time.Sleep(10 * time.Millisecond)
		}
		writeHealthy()
	case "malformed":
		fmt.Print("{malformed")
	case "protocol":
		fmt.Printf(`{"protocol":"crane-agent/9.9.9","status":"healthy","version":%q,"python_version":"test"}`+"\n",
			python_protocol.ProtocolVersion)
	case "unhealthy":
		fmt.Printf(`{"protocol":"crane-agent/%s","status":"degraded","version":%q,"python_version":"test"}`+"\n",
			python_protocol.ProtocolVersion, python_protocol.ProtocolVersion)
	case "exit":
		return 3
	default:
		writeHealthy()
	}
	return 0
}

type healthProbeFixture struct {
	supervisor *Supervisor
	counter    string
	gate       string
}

func newHealthProbeFixture(t *testing.T, mode string) *healthProbeFixture {
	t.Helper()
	store, err := persistence.NewStore(filepath.Join(t.TempDir(), "crane.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = store.Close() })
	s := NewWithStore(store)
	s.pythonRuntimePath = os.Args[0]
	s.healthProbeTimeout = 2 * time.Second
	fixture := &healthProbeFixture{
		supervisor: s,
		counter:    filepath.Join(t.TempDir(), "health-probes.log"),
		gate:       filepath.Join(t.TempDir(), "health-gate"),
	}
	t.Setenv(testHealthHelperEnv, "1")
	t.Setenv(testHealthModeEnv, mode)
	t.Setenv(testHealthCounterEnv, fixture.counter)
	t.Setenv(testHealthGateEnv, fixture.gate)
	t.Setenv("CRANE_PYTHON_HOME", "")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(s.Stop)
	return fixture
}

func probeInvocationCount(t *testing.T, path string) int {
	t.Helper()
	data, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return 0
	}
	if err != nil {
		t.Fatalf("read probe counter: %v", err)
	}
	trimmed := strings.TrimSpace(string(data))
	if trimmed == "" {
		return 0
	}
	return len(strings.Split(trimmed, "\n"))
}

func waitForProbeInvocation(t *testing.T, path string, want int) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if probeInvocationCount(t, path) >= want {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("probe invocation count = %d, want at least %d", probeInvocationCount(t, path), want)
}

func probeWaiterCount(s *Supervisor) int {
	s.healthMu.Lock()
	defer s.healthMu.Unlock()
	if s.healthProbe == nil {
		return 0
	}
	return s.healthProbe.waiters
}

func waitForProbeWaiters(t *testing.T, s *Supervisor, want int) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if probeWaiterCount(s) >= want {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("probe waiters = %d, want at least %d", probeWaiterCount(s), want)
}

// TestRuntimeAvailableConcurrentCallsShareOneProbe holds a single health
// subprocess open while ten callers enter RuntimeAvailable. Exactly one
// subprocess may be launched, and every caller must receive its result.
func TestRuntimeAvailableConcurrentCallsShareOneProbe(t *testing.T) {
	fixture := newHealthProbeFixture(t, "gate")
	fixture.supervisor.healthProbeTimeout = 10 * time.Second

	const callers = 10
	type probeResult struct {
		available bool
		detail    string
	}
	results := make([]probeResult, callers)
	start := make(chan struct{})
	var wg sync.WaitGroup
	for index := 0; index < callers; index++ {
		wg.Add(1)
		go func(slot int) {
			defer wg.Done()
			<-start
			available, detail := fixture.supervisor.RuntimeAvailable()
			results[slot] = probeResult{available: available, detail: detail}
		}(index)
	}
	close(start)

	// Wait until the leader has launched its subprocess and every other caller
	// has attached to the same in-flight probe before releasing the gate. The
	// gate keeps the leader blocked, so no caller can observe a completed probe
	// and start a second one.
	waitForProbeInvocation(t, fixture.counter, 1)
	waitForProbeWaiters(t, fixture.supervisor, callers-1)
	if err := os.WriteFile(fixture.gate, []byte("release"), 0o600); err != nil {
		t.Fatal(err)
	}
	wg.Wait()

	invocations := probeInvocationCount(t, fixture.counter)
	if invocations != 1 {
		t.Fatalf("health subprocess invocations = %d, want exactly 1 for %d concurrent callers", invocations, callers)
	}
	t.Logf("health subprocess invocations = %d for %d concurrent callers", invocations, callers)
	if !results[0].available || results[0].detail != "Python test" {
		t.Fatalf("shared probe result = (%v, %q), want (true, %q)", results[0].available, results[0].detail, "Python test")
	}
	for index := 1; index < callers; index++ {
		if results[index] != results[0] {
			t.Fatalf("caller %d result = (%v, %q), want shared result (%v, %q)",
				index, results[index].available, results[index].detail, results[0].available, results[0].detail)
		}
	}
}

// TestRuntimeAvailableTimeoutIsDistinctAndDoesNotPoisonProbes verifies a
// timeout is reported within a bounded duration, is distinguishable from an
// unhealthy response, and does not prevent a later fresh probe from succeeding.
func TestRuntimeAvailableTimeoutIsDistinctAndDoesNotPoisonProbes(t *testing.T) {
	fixture := newHealthProbeFixture(t, "slow")
	fixture.supervisor.healthProbeTimeout = 2 * time.Second

	start := time.Now()
	available, detail := fixture.supervisor.RuntimeAvailable()
	elapsed := time.Since(start)
	if available {
		t.Fatalf("timed-out probe reported available with detail %q", detail)
	}
	if detail != healthDetailTimeout {
		t.Fatalf("timeout detail = %q, want %q", detail, healthDetailTimeout)
	}
	if elapsed > 5*time.Second {
		t.Fatalf("timed-out probe took %s, want a bounded duration", elapsed)
	}
	if strings.Contains(detail, healthDetailUnhealthy) || strings.Contains(detail, healthDetailInvalid) {
		t.Fatalf("timeout is not distinguishable from an unhealthy response: %q", detail)
	}
	if got := probeInvocationCount(t, fixture.counter); got != 1 {
		t.Fatalf("health subprocess invocations = %d, want 1", got)
	}

	t.Setenv(testHealthModeEnv, "healthy")
	fixture.supervisor.healthProbeTimeout = 2 * time.Second
	start = time.Now()
	available, detail = fixture.supervisor.RuntimeAvailable()
	if !available || detail != "Python test" {
		t.Fatalf("fresh probe after timeout = (%v, %q), want (true, %q)", available, detail, "Python test")
	}
	if elapsed = time.Since(start); elapsed > 5*time.Second {
		t.Fatalf("fresh probe after timeout took %s", elapsed)
	}
	if got := probeInvocationCount(t, fixture.counter); got != 2 {
		t.Fatalf("health subprocess invocations = %d, want 2 (timeout then fresh probe)", got)
	}
}

// TestRuntimeAvailableFailedProbeRecovers verifies a failed subprocess does
// not poison the next probe.
func TestRuntimeAvailableFailedProbeRecovers(t *testing.T) {
	fixture := newHealthProbeFixture(t, "exit")
	fixture.supervisor.healthProbeTimeout = 2 * time.Second

	available, detail := fixture.supervisor.RuntimeAvailable()
	if available {
		t.Fatalf("failed probe reported available with detail %q", detail)
	}
	if !strings.Contains(detail, healthDetailProcessFailed) {
		t.Fatalf("failed probe detail = %q, want it to contain %q", detail, healthDetailProcessFailed)
	}
	if got := probeInvocationCount(t, fixture.counter); got != 1 {
		t.Fatalf("health subprocess invocations = %d, want 1", got)
	}

	t.Setenv(testHealthModeEnv, "healthy")
	available, detail = fixture.supervisor.RuntimeAvailable()
	if !available || detail != "Python test" {
		t.Fatalf("fresh probe after failure = (%v, %q), want (true, %q)", available, detail, "Python test")
	}
	if got := probeInvocationCount(t, fixture.counter); got != 2 {
		t.Fatalf("health subprocess invocations = %d, want 2 (failure then fresh probe)", got)
	}
}

// TestRuntimeAvailableLaunchFailureIsDistinct verifies an executable that
// cannot be started is reported differently from a timeout or unhealthy reply.
func TestRuntimeAvailableLaunchFailureIsDistinct(t *testing.T) {
	fixture := newHealthProbeFixture(t, "healthy")
	fixture.supervisor.pythonRuntimePath = filepath.Join(t.TempDir(), "missing-python-runtime.exe")
	fixture.supervisor.healthProbeTimeout = time.Second

	available, detail := fixture.supervisor.RuntimeAvailable()
	if available {
		t.Fatalf("missing runtime reported available with detail %q", detail)
	}
	if !strings.Contains(detail, healthDetailStartFailed) {
		t.Fatalf("launch failure detail = %q, want it to contain %q", detail, healthDetailStartFailed)
	}
	if strings.Contains(detail, healthDetailTimeout) || strings.Contains(detail, healthDetailUnhealthy) {
		t.Fatalf("launch failure is not distinguishable from timeout/unhealthy: %q", detail)
	}
	if got := probeInvocationCount(t, fixture.counter); got != 0 {
		t.Fatalf("health subprocess invocations = %d, want 0 for an unstartable runtime", got)
	}
}

// TestRuntimeAvailableRejectsInvalidHealthResponses asserts malformed JSON,
// protocol mismatch and a non-healthy status each produce an error result.
func TestRuntimeAvailableRejectsInvalidHealthResponses(t *testing.T) {
	tests := []struct {
		name       string
		mode       string
		wantDetail string
	}{
		{name: "malformed json", mode: "malformed", wantDetail: healthDetailInvalid},
		{name: "protocol mismatch", mode: "protocol", wantDetail: healthDetailUnhealthy},
		{name: "non-healthy status", mode: "unhealthy", wantDetail: healthDetailUnhealthy},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			fixture := newHealthProbeFixture(t, test.mode)
			available, detail := fixture.supervisor.RuntimeAvailable()
			if available {
				t.Fatalf("invalid health response reported available with detail %q", detail)
			}
			if detail != test.wantDetail {
				t.Fatalf("detail = %q, want %q", detail, test.wantDetail)
			}
			if got := probeInvocationCount(t, fixture.counter); got != 1 {
				t.Fatalf("health subprocess invocations = %d, want 1", got)
			}
		})
	}
}

// TestRuntimeAvailableStopDuringProbeDoesNotDeadlock stops the supervisor
// while a health subprocess is gated open, then verifies Start() can run a
// fresh probe.
func TestRuntimeAvailableStopDuringProbeDoesNotDeadlock(t *testing.T) {
	fixture := newHealthProbeFixture(t, "gate")
	fixture.supervisor.healthProbeTimeout = 10 * time.Second

	type probeResult struct {
		available bool
		detail    string
	}
	resultCh := make(chan probeResult, 1)
	go func() {
		available, detail := fixture.supervisor.RuntimeAvailable()
		resultCh <- probeResult{available: available, detail: detail}
	}()
	waitForProbeInvocation(t, fixture.counter, 1)

	stopDone := make(chan struct{})
	go func() {
		fixture.supervisor.Stop()
		close(stopDone)
	}()
	select {
	case <-stopDone:
	case <-time.After(3 * time.Second):
		t.Fatal("Stop() blocked while a health probe was in flight")
	}

	select {
	case result := <-resultCh:
		if result.available {
			t.Fatalf("in-flight probe reported available after Stop() with detail %q", result.detail)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("in-flight probe did not finish after Stop() canceled it")
	}

	if available, detail := fixture.supervisor.RuntimeAvailable(); available || detail != "supervisor is not running" {
		t.Fatalf("RuntimeAvailable() after Stop() = (%v, %q), want (false, %q)",
			available, detail, "supervisor is not running")
	}

	if err := fixture.supervisor.Start(); err != nil {
		t.Fatalf("Start() after Stop(): %v", err)
	}
	t.Setenv(testHealthModeEnv, "healthy")
	fixture.supervisor.healthProbeTimeout = 2 * time.Second
	before := probeInvocationCount(t, fixture.counter)
	available, detail := fixture.supervisor.RuntimeAvailable()
	if !available || detail != "Python test" {
		t.Fatalf("fresh probe after Start() = (%v, %q), want (true, %q)", available, detail, "Python test")
	}
	if got := probeInvocationCount(t, fixture.counter); got != before+1 {
		t.Fatalf("health subprocess invocations = %d, want %d after a fresh probe", got, before+1)
	}
}
