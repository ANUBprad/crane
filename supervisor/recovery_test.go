package supervisor

import (
	"encoding/json"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"crane/persistence"
)

func checkpointBytes(t *testing.T, value map[string]any) []byte {
	t.Helper()
	encoded, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return encoded
}

func recoveryTestCheckpoint(t *testing.T, taskID, mode string) []byte {
	t.Helper()
	message := crashCheckpointMessage(taskID, mode)
	encoded, err := json.Marshal(message["checkpoint"])
	if err != nil {
		t.Fatal(err)
	}
	return encoded
}

func appendOperationEvent(t *testing.T, store *persistence.Store, taskID, eventType string, payload map[string]any) {
	t.Helper()
	if _, err := store.AppendTaskEvent(taskID, eventType, payload); err != nil {
		t.Fatal(err)
	}
}

func eventTypes(t *testing.T, store *persistence.Store, taskID string) []string {
	t.Helper()
	events, err := store.GetTaskEventsAfter(taskID, 0, 200)
	if err != nil {
		t.Fatal(err)
	}
	types := make([]string, 0, len(events))
	for _, event := range events {
		types = append(types, event.Type)
	}
	return types
}

func containsEvent(types []string, wanted string) bool {
	for _, value := range types {
		if value == wanted {
			return true
		}
	}
	return false
}

func checkpointVersionCount(t *testing.T, store *persistence.Store, taskID string) int {
	t.Helper()
	version, ok := store.LatestCheckpointVersion(taskID)
	if !ok {
		return 0
	}
	return version
}

func TestRuntimeCrashWithoutCompletionEvidenceFailsConservatively(t *testing.T) {
	s, store := newHelperSupervisor(t, "crash-unconfirmed")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()

	taskID := "runtime-crash-unconfirmed"
	if _, err := s.AdmitTask(taskID, "perform a consequential tool action"); err != nil {
		t.Fatal(err)
	}
	record := waitForStatusTimeout(t, store, taskID, "failed", 20*time.Second)
	if !strings.Contains(record.Result, `"code":"ambiguous_recovery"`) {
		t.Fatalf("unexpected failure result: %q", record.Result)
	}
	types := eventTypes(t, store, taskID)
	if !containsEvent(types, "runtime_crash") {
		t.Fatalf("runtime crash was not recorded: %#v", types)
	}
	if containsEvent(types, "recovery_resumed") {
		t.Fatalf("unproven operation was resumed: %#v", types)
	}
	checkpoint, ok := store.GetLatestTaskState(taskID)
	if !ok {
		t.Fatal("pre-operation checkpoint was not retained")
	}
	var state map[string]any
	if err := json.Unmarshal(checkpoint, &state); err != nil {
		t.Fatal(err)
	}
	if state["pending_operation"] == nil {
		t.Fatal("unproven pending operation was removed from the checkpoint")
	}
}

func TestQueuedTaskRecoveryRestoresDurableWorkspace(t *testing.T) {
	project, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	s, store := newHelperSupervisor(t, "workspace-echo")
	taskID := "queued-workspace-recovery"
	if _, err := store.CreateTaskWithWorkspace(taskID, "queued", "inspect the authorized project", project); err != nil {
		t.Fatal(err)
	}
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()

	record := waitForStatusTimeout(t, store, taskID, "succeeded", 20*time.Second)
	if record.Workspace != project {
		t.Fatalf("persisted workspace = %q, want %q", record.Workspace, project)
	}
	var result map[string]string
	if err := json.Unmarshal([]byte(record.Result), &result); err != nil {
		t.Fatal(err)
	}
	if result["workspace"] != project {
		t.Fatalf("runtime received workspace %q, want %q", result["workspace"], project)
	}
	if types := eventTypes(t, store, taskID); !containsEvent(types, "recovery_queued") {
		t.Fatalf("queued task was not recovered: %#v", types)
	}
}

func TestRuntimeCrashWithCompletionEvidenceResumesWithoutReplay(t *testing.T) {
	for _, mode := range []string{"crash-confirmed", "crash-validation", "crash-repair"} {
		t.Run(mode, func(t *testing.T) {
			s, store := newHelperSupervisor(t, mode)
			if err := s.Start(); err != nil {
				t.Fatal(err)
			}
			defer s.Stop()

			taskID := "crash-" + mode
			if _, err := s.AdmitTask(taskID, "finish the evidenced operation"); err != nil {
				t.Fatal(err)
			}
			record := waitForStatusTimeout(t, store, taskID, "succeeded", 20*time.Second)
			if !strings.Contains(record.Result, `"response":"recovered-result"`) {
				t.Fatalf("unexpected resumed result: %q", record.Result)
			}
			types := eventTypes(t, store, taskID)
			for _, required := range []string{"runtime_crash", "recovery_resumed", "task_finished"} {
				if !containsEvent(types, required) {
					t.Fatalf("missing %q event: %#v", required, types)
				}
			}
			if checkpointVersionCount(t, store, taskID) < 3 {
				t.Fatalf("recovery did not add a checkpoint version: %d", checkpointVersionCount(t, store, taskID))
			}
		})
	}
}

func TestSupervisorRestartResumesSafeAndConfirmedCheckpoints(t *testing.T) {
	t.Run("safe checkpoint", func(t *testing.T) {
		s, store := newHelperSupervisor(t, "success")
		taskID := "restart-safe-task"
		if _, err := store.CreateTask(taskID, "running", "resume safe work"); err != nil {
			t.Fatal(err)
		}
		checkpoint := map[string]any{
			"task_id": taskID, "state": "running", "execution_status": "running",
			"current_step": "planning", "cancelled": false,
		}
		if err := store.SaveTaskState(taskID, checkpointBytes(t, checkpoint)); err != nil {
			t.Fatal(err)
		}
		if err := s.Start(); err != nil {
			t.Fatal(err)
		}
		defer s.Stop()
		record := waitForStatusTimeout(t, store, taskID, "succeeded", 20*time.Second)
		if !strings.Contains(record.Result, `"response":"helper result"`) {
			t.Fatalf("unexpected resumed result: %q", record.Result)
		}
		types := eventTypes(t, store, taskID)
		if !containsEvent(types, "recovery_resumed") {
			t.Fatalf("safe checkpoint was not resumed: %#v", types)
		}
	})

	t.Run("confirmed operation", func(t *testing.T) {
		s, store := newHelperSupervisor(t, "success")
		taskID := "restart-confirmed-task"
		if _, err := store.CreateTask(taskID, "running", "resume evidenced work"); err != nil {
			t.Fatal(err)
		}
		if err := store.SaveTaskState(taskID, recoveryTestCheckpoint(t, taskID, "crash-confirmed")); err != nil {
			t.Fatal(err)
		}
		appendOperationEvent(t, store, taskID, "operation_completed", crashCompletedOperation(taskID, "crash-confirmed"))
		if err := s.Start(); err != nil {
			t.Fatal(err)
		}
		defer s.Stop()
		record := waitForStatusTimeout(t, store, taskID, "succeeded", 20*time.Second)
		if !strings.Contains(record.Result, `"response":"helper result"`) {
			t.Fatalf("unexpected resumed result: %q", record.Result)
		}
	})
}

func TestMCPCompletionBeforeCheckpointResumesFromInvocationEvidence(t *testing.T) {
	s, store := newHelperSupervisor(t, "success")
	taskID := "inv-evidence-task"
	if _, err := store.CreateTask(taskID, "running", "resume after MCP completion"); err != nil {
		t.Fatal(err)
	}
	if err := store.SaveTaskState(taskID, recoveryTestCheckpoint(t, taskID, "crash-unconfirmed")); err != nil {
		t.Fatal(err)
	}
	if err := store.RecordMCPInvocation(persistence.MCPInvocationRecord{
		ID:         "inv-" + taskID,
		TaskID:     taskID,
		ServerID:   "builtin",
		ServerName: "builtin",
		ToolName:   "web_search",
		Arguments:  json.RawMessage(`{}`),
		Result:     json.RawMessage(`{"text":"completed before checkpoint","structured":null}`),
		Status:     "succeeded",
	}); err != nil {
		t.Fatal(err)
	}
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()
	record := waitForStatusTimeout(t, store, taskID, "succeeded", 20*time.Second)
	if !strings.Contains(record.Result, `"response":"helper result"`) {
		t.Fatalf("unexpected resumed result: %q", record.Result)
	}
	events, err := store.ListTaskEventsByType(taskID, "recovery_resumed", 20)
	if err != nil {
		t.Fatal(err)
	}
	if len(events) != 1 {
		t.Fatalf("recovery_resumed events = %d, want 1", len(events))
	}
	var payload map[string]any
	if err := json.Unmarshal(events[0].Payload, &payload); err != nil {
		t.Fatal(err)
	}
	if payload["reason"] != "invocation_evidenced" {
		t.Fatalf("unexpected reconciliation evidence: %#v", payload)
	}
}

func TestRuntimeCrashWhileAwaitingApprovalPreservesExactScope(t *testing.T) {
	s, store := newHelperSupervisor(t, "crash-approval")
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()

	taskID := "approval-crash-task"
	if _, err := s.AdmitTask(taskID, "resume approved repair after crash"); err != nil {
		t.Fatal(err)
	}
	record := waitForStatusTimeout(t, store, taskID, "waiting_approval", 20*time.Second)
	scope := record.PendingApprovalScope
	if scope == "" {
		t.Fatal("approval scope was lost after runtime crash")
	}
	if _, err := s.ApproveTask(taskID, true, scope); err != nil {
		t.Fatalf("ApproveTask() after crash: %v", err)
	}
	waitForStatusTimeout(t, store, taskID, "succeeded", 20*time.Second)
	types := eventTypes(t, store, taskID)
	if containsEvent(types, "recovery_resumed") {
		t.Fatalf("approval pause was incorrectly auto-resumed: %#v", types)
	}
	if !containsEvent(types, "approval_granted") {
		t.Fatalf("approval was not recorded: %#v", types)
	}
}

func TestDeadlineFinalizesExplicitlyWithoutRecovery(t *testing.T) {
	s, store := newHelperSupervisor(t, "wait")
	original := taskExecutionTimeout
	taskExecutionTimeout = time.Second
	defer func() { taskExecutionTimeout = original }()
	if err := s.Start(); err != nil {
		t.Fatal(err)
	}
	defer s.Stop()

	taskID := "deadline-task"
	if _, err := s.AdmitTask(taskID, "work that exceeds the supervisor budget"); err != nil {
		t.Fatal(err)
	}
	record := waitForStatusTimeout(t, store, taskID, "failed", 20*time.Second)
	if !strings.Contains(record.Result, `"code":"task_deadline_exceeded"`) {
		t.Fatalf("unexpected deadline result: %q", record.Result)
	}
	types := eventTypes(t, store, taskID)
	if !containsEvent(types, "task_deadline_exceeded") {
		t.Fatalf("deadline event missing: %#v", types)
	}
	if containsEvent(types, "recovery_resumed") {
		t.Fatalf("deadline work was replayed: %#v", types)
	}
}

func TestReconcileRecoveryIsConservativeAndBounded(t *testing.T) {
	s, store := newHelperSupervisor(t, "success")
	taskID := "reconcile-unit-task"
	if _, err := store.CreateTask(taskID, "running", "unit reconciliation"); err != nil {
		t.Fatal(err)
	}
	checkpoint := recoveryTestCheckpoint(t, taskID, "crash-unconfirmed")

	decision, err := s.reconcileRecovery(taskID, checkpoint)
	if err != nil {
		t.Fatal(err)
	}
	if decision.Action != "uncertain" {
		t.Fatalf("unproven operation decision = %q, want uncertain", decision.Action)
	}

	appendOperationEvent(t, store, taskID, "operation_completed", crashCompletedOperation(taskID, "crash-unconfirmed"))
	decision, err = s.reconcileRecovery(taskID, checkpoint)
	if err != nil {
		t.Fatal(err)
	}
	if decision.Action != "confirmed" {
		t.Fatalf("evidenced operation decision = %q, want confirmed", decision.Action)
	}
	var patched map[string]any
	if err := json.Unmarshal(decision.Checkpoint, &patched); err != nil {
		t.Fatal(err)
	}
	if patched["pending_operation"] != nil {
		t.Fatalf("confirmed checkpoint retained pending operation: %#v", patched["pending_operation"])
	}
	completed, _ := patched["completed_steps"].([]any)
	if len(completed) != 1 || completed[0] != "execute_tool" {
		t.Fatalf("confirmed checkpoint did not record completed step: %#v", completed)
	}

	for i := 0; i < maxRecoveryAttempts; i++ {
		appendOperationEvent(t, store, taskID, "recovery_resumed", map[string]any{"attempt": i + 1})
	}
	decision, err = s.reconcileRecovery(taskID, checkpoint)
	if err != nil {
		t.Fatal(err)
	}
	if decision.Action != "exhausted" {
		t.Fatalf("bounded decision = %q, want exhausted", decision.Action)
	}
}

func TestReconcileRecoveryDoesNotTrustUncertaintyOrLeakSecrets(t *testing.T) {
	s, store := newHelperSupervisor(t, "success")
	taskID := "reconcile-uncertain-task"
	if _, err := store.CreateTask(taskID, "running", "unit reconciliation"); err != nil {
		t.Fatal(err)
	}
	checkpoint := recoveryTestCheckpoint(t, taskID, "crash-unconfirmed")
	payload := crashCompletedOperation(taskID, "crash-confirmed")
	payload["status"] = "uncertain"
	payload["error"] = "token=supersecret"
	appendOperationEvent(t, store, taskID, "operation_completed", payload)

	decision, err := s.reconcileRecovery(taskID, checkpoint)
	if err != nil {
		t.Fatal(err)
	}
	if decision.Action != "uncertain" {
		t.Fatalf("uncertain operation decision = %q, want uncertain", decision.Action)
	}
	encoded, err := json.Marshal(decision.Evidence)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(encoded), "supersecret") {
		t.Fatalf("recovery evidence leaked a secret: %s", encoded)
	}
}
