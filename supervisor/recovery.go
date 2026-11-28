package supervisor

import (
	"encoding/json"
	"errors"
	"fmt"
	"strings"

	"crane/persistence"
)

const (
	// maxRecoveryAttempts bounds automatic retries after an interrupted run. A
	// task that cannot make durable progress within this budget stays failed.
	maxRecoveryAttempts = 3
	maxRecoveryEvidence = 1000
)

type recoveryDecision struct {
	Action     string         `json:"action"`
	Reason     string         `json:"reason"`
	Checkpoint []byte         `json:"-"`
	Evidence   map[string]any `json:"evidence,omitempty"`
}

func (d recoveryDecision) resumable() bool {
	return d.Action == "resume" || d.Action == "confirmed"
}

// reconcileRecovery decides whether an interrupted task can be resumed. The
// checkpoint is the only trusted source of workflow position; durable events
// and MCP invocation records can prove that an already-intended side effect
// ended, but they can never prove that an unknown operation is safe to replay.
func (s *Supervisor) reconcileRecovery(taskID string, checkpoint []byte) (recoveryDecision, error) {
	if len(checkpoint) == 0 || !json.Valid(checkpoint) {
		return recoveryDecision{Action: "uncertain", Reason: "no_valid_checkpoint"}, nil
	}
	attempts, err := s.recoveryAttemptCount(taskID)
	if err != nil {
		return recoveryDecision{Action: "uncertain", Reason: "recovery_history_unavailable"}, nil
	}
	if attempts >= maxRecoveryAttempts {
		return recoveryDecision{Action: "exhausted", Reason: "recovery_attempt_limit"}, nil
	}

	state := map[string]any{}
	if err := json.Unmarshal(checkpoint, &state); err != nil {
		return recoveryDecision{Action: "uncertain", Reason: "invalid_checkpoint"}, nil
	}
	pendingValue := state["pending_operation"]
	if pendingValue == nil {
		if safeToResume(checkpoint) {
			return recoveryDecision{Action: "resume", Reason: "checkpoint_has_no_pending_operation"}, nil
		}
		return recoveryDecision{Action: "uncertain", Reason: "checkpoint_is_not_resumable"}, nil
	}
	pending, ok := pendingValue.(map[string]any)
	if !ok {
		return recoveryDecision{Action: "uncertain", Reason: "invalid_pending_operation"}, nil
	}
	evidence := recoveryEvidence(pending)
	operationID := recoveryString(pending["operation_id"])
	kind := recoveryString(pending["kind"])
	if operationID == "" || kind == "" {
		return recoveryDecision{Action: "uncertain", Reason: "incomplete_pending_operation", Evidence: evidence}, nil
	}

	events, err := s.store.ListTaskEventsByType(taskID, "operation_completed", maxRecoveryEvidence)
	if err != nil {
		return recoveryDecision{Action: "uncertain", Reason: "operation_evidence_unavailable", Evidence: evidence}, nil
	}
	for _, event := range events {
		payload := map[string]any{}
		if err := json.Unmarshal(event.Payload, &payload); err != nil {
			continue
		}
		if recoveryString(payload["operation_id"]) != operationID {
			continue
		}
		if digest := recoveryString(payload["action_digest"]); digest != "" &&
			recoveryString(pending["action_digest"]) != "" && digest != recoveryString(pending["action_digest"]) {
			continue
		}
		status := recoveryString(payload["status"])
		evidence["operation_status"] = status
		if status == "uncertain" || status == "" {
			return recoveryDecision{Action: "uncertain", Reason: "operation_completion_uncertain", Evidence: evidence}, nil
		}
		if status != "succeeded" && status != "failed" {
			return recoveryDecision{Action: "uncertain", Reason: "unknown_operation_status", Evidence: evidence}, nil
		}
		patched, err := patchCheckpointWithEvidence(state, pending, payload)
		if err != nil {
			evidence["patch_error"] = err.Error()
			return recoveryDecision{Action: "uncertain", Reason: "operation_state_not_reconstructable", Evidence: evidence}, nil
		}
		encoded, err := json.Marshal(patched)
		if err != nil {
			return recoveryDecision{Action: "uncertain", Reason: "checkpoint_not_serializable", Evidence: evidence}, nil
		}
		return recoveryDecision{Action: "confirmed", Reason: "operation_completion_evidenced", Checkpoint: encoded, Evidence: evidence}, nil
	}

	// A tool result can be persisted before the workflow records operation
	// completion. An exact invocation ID plus matching server/tool identity is
	// sufficient to prove that this one operation must not be replayed.
	if kind == "mcp_tool" && recoveryString(pending["invocation_id"]) != "" {
		invocations, err := s.store.ListMCPInvocationsByTask(taskID, 200)
		if err != nil {
			return recoveryDecision{Action: "uncertain", Reason: "invocation_evidence_unavailable", Evidence: evidence}, nil
		}
		for _, invocation := range invocations {
			if invocation.ID != recoveryString(pending["invocation_id"]) {
				continue
			}
			if invocation.ServerID != recoveryString(pending["server_id"]) || invocation.ToolName != recoveryString(pending["tool_name"]) {
				continue
			}
			switch invocation.Status {
			case "succeeded", "failed", "blocked":
			default:
				return recoveryDecision{Action: "uncertain", Reason: "invocation_still_in_flight", Evidence: evidence}, nil
			}
			toolEvidence := invocationEvidence(invocation)
			evidence["operation_status"] = invocation.Status
			evidence["invocation_id"] = invocation.ID
			patched, err := patchCheckpointWithEvidence(state, pending, toolEvidence)
			if err != nil {
				evidence["patch_error"] = err.Error()
				return recoveryDecision{Action: "uncertain", Reason: "invocation_state_not_reconstructable", Evidence: evidence}, nil
			}
			encoded, err := json.Marshal(patched)
			if err != nil {
				return recoveryDecision{Action: "uncertain", Reason: "checkpoint_not_serializable", Evidence: evidence}, nil
			}
			return recoveryDecision{Action: "confirmed", Reason: "invocation_evidenced", Checkpoint: encoded, Evidence: evidence}, nil
		}
	}

	return recoveryDecision{Action: "uncertain", Reason: "operation_completion_not_evidenced", Evidence: evidence}, nil
}

func (s *Supervisor) recoveryAttemptCount(taskID string) (int, error) {
	events, err := s.store.ListTaskEventsByType(taskID, "recovery_resumed", maxRecoveryEvidence)
	if err != nil {
		return 0, err
	}
	return len(events), nil
}

func recoveryEvidence(pending map[string]any) map[string]any {
	return map[string]any{
		"operation_id":  recoveryString(pending["operation_id"]),
		"kind":          recoveryString(pending["kind"]),
		"step_id":       recoveryString(pending["step_id"]),
		"action_digest": recoveryString(pending["action_digest"]),
		"invocation_id": recoveryString(pending["invocation_id"]),
	}
}

func invocationEvidence(record persistence.MCPInvocationRecord) map[string]any {
	result := map[string]any{}
	_ = json.Unmarshal(record.Result, &result)
	output := map[string]any{
		"server_id":   record.ServerID,
		"tool_name":   record.ToolName,
		"status":      record.Status,
		"result":      boundedString(recoveryString(result["text"]), 8000),
		"error":       record.Error,
		"duration_ms": record.DurationMS,
	}
	toolCall := map[string]any{
		"invocation_id": record.ID,
		"server_id":     record.ServerID,
		"tool_name":     record.ToolName,
		"arguments":     json.RawMessage(record.Arguments),
		"status":        record.Status,
		"error":         record.Error,
		"duration_ms":   record.DurationMS,
	}
	return map[string]any{
		"status":             record.Status,
		"invocation_status":  record.Status,
		"invocation_id":      record.ID,
		"error":              record.Error,
		"tool_call":          toolCall,
		"tool_output":        output,
		"last_action_output": output,
	}
}

func patchCheckpointWithEvidence(state, pending, evidence map[string]any) (map[string]any, error) {
	patched := map[string]any{}
	for key, value := range state {
		patched[key] = value
	}
	kind := recoveryString(pending["kind"])
	status := recoveryString(evidence["status"])
	switch kind {
	case "mcp_tool":
		if err := patchToolEvidence(patched, pending, evidence, status); err != nil {
			return nil, err
		}
	case "generation_apply", "generation_validate", "generation_repair":
		patchGenerationEvidence(patched, pending, evidence, status)
	default:
		return nil, fmt.Errorf("unsupported operation kind %q", kind)
	}
	stepID := recoveryString(pending["step_id"])
	if stepID != "" {
		if status == "succeeded" {
			markStepStatus(patched, stepID, "completed")
		} else {
			markStepStatus(patched, stepID, "failed")
		}
	}
	patched["pending_operation"] = nil
	patched["state"] = "running"
	patched["execution_status"] = "running"
	patched["failure_reason"] = nil
	patched["resumable"] = true
	patched["current_step"] = "recovered"
	return patched, nil
}

func patchToolEvidence(state, pending, evidence map[string]any, status string) error {
	invocationID := recoveryString(evidence["invocation_id"])
	if invocationID == "" {
		invocationID = recoveryString(pending["invocation_id"])
	}
	if invocationID == "" {
		return errors.New("missing invocation identifier")
	}
	output := boundedValueMap(evidence["tool_output"])
	if len(output) == 0 {
		output = boundedValueMap(evidence["last_action_output"])
	}
	if len(output) == 0 {
		output = map[string]any{}
	}
	output["invocation_id"] = invocationID
	output["step_id"] = recoveryString(pending["step_id"])
	output["server_id"] = recoveryString(pending["server_id"])
	output["tool_name"] = recoveryString(pending["tool_name"])
	if value := recoveryString(evidence["invocation_status"]); value != "" {
		output["status"] = value
	} else if value := recoveryString(output["status"]); value != "" {
		output["status"] = value
	} else {
		output["status"] = status
	}
	if value := recoveryString(evidence["error"]); value != "" {
		output["error"] = boundedString(value, 2000)
	}

	calls, _ := state["tool_calls"].([]any)
	for _, item := range calls {
		if call, ok := item.(map[string]any); ok && recoveryString(call["invocation_id"]) == invocationID {
			return nil
		}
	}
	call := recoveryWhitelistMap(evidence["tool_call"],
		"invocation_id", "step_id", "server_id", "tool_name", "arguments", "result", "error", "status", "duration_ms", "timestamp")
	if len(call) == 0 {
		call = map[string]any{
			"invocation_id": invocationID,
			"step_id":       recoveryString(pending["step_id"]),
			"server_id":     recoveryString(pending["server_id"]),
			"tool_name":     recoveryString(pending["tool_name"]),
			"status":        recoveryString(output["status"]),
		}
	}
	call["invocation_id"] = invocationID
	state["tool_calls"] = append(calls, call)

	outputs, _ := state["tool_outputs"].([]any)
	state["tool_outputs"] = append(outputs, output)
	persistent := recoveryMap(state["persistent_state"])
	persistent["last_action_output"] = output
	state["persistent_state"] = persistent
	state["selected_tool"] = nil
	return nil
}

func patchGenerationEvidence(state, pending, evidence map[string]any, status string) {
	generation := recoveryMap(state["generation"])
	updates := recoveryMap(evidence["generation_updates"])
	for _, key := range []string{"status", "applied", "validation_results", "repair_attempts"} {
		if value, ok := updates[key]; ok {
			generation[key] = value
		}
	}
	if clears, ok := evidence["generation_clear"].([]any); ok {
		for _, raw := range clears {
			if key := recoveryString(raw); key != "" {
				delete(generation, key)
			}
		}
	}
	state["generation"] = generation
	if output := recoveryMap(evidence["last_action_output"]); len(output) > 0 {
		persistent := recoveryMap(state["persistent_state"])
		persistent["last_action_output"] = recoveryWhitelistMap(output, "status", "error", "output", "model_output")
		state["persistent_state"] = persistent
	}
	for _, raw := range recoverySlice(evidence["recovered_step_ids"]) {
		markStepStatus(state, recoveryString(raw), "completed")
	}
	if status == "succeeded" && recoveryString(pending["kind"]) == "generation_apply" {
		generation["status"] = "files_applied"
	}
	state["selected_tool"] = nil
}

func markStepStatus(state map[string]any, stepID, status string) {
	steps, _ := state["plan"].([]any)
	pending, completed, failed := []any{}, []any{}, []any{}
	for index, raw := range steps {
		step, ok := raw.(map[string]any)
		if !ok {
			continue
		}
		if recoveryString(step["step_id"]) == stepID {
			clone := map[string]any{}
			for key, value := range step {
				clone[key] = value
			}
			clone["status"] = status
			steps[index] = clone
			step = clone
		}
		switch recoveryString(step["status"]) {
		case "completed":
			completed = append(completed, recoveryString(step["step_id"]))
		case "failed", "skipped":
			failed = append(failed, recoveryString(step["step_id"]))
		default:
			pending = append(pending, recoveryString(step["step_id"]))
		}
	}
	state["plan"] = steps
	state["pending_steps"] = pending
	state["completed_steps"] = completed
	state["failed_steps"] = failed
}

func recoveryMap(value any) map[string]any {
	if result, ok := value.(map[string]any); ok {
		return result
	}
	return map[string]any{}
}

func recoverySlice(value any) []any {
	if result, ok := value.([]any); ok {
		return result
	}
	return []any{}
}

func recoveryString(value any) string {
	switch typed := value.(type) {
	case string:
		return typed
	case json.RawMessage:
		return string(typed)
	default:
		return ""
	}
}

func recoveryWhitelistMap(value any, keys ...string) map[string]any {
	source := recoveryMap(value)
	result := map[string]any{}
	for _, key := range keys {
		if item, ok := source[key]; ok {
			result[key] = item
		}
	}
	return result
}

func boundedValueMap(value any) map[string]any {
	source := recoveryMap(value)
	result := map[string]any{}
	for _, key := range []string{"step_id", "server_id", "tool_name", "status", "error", "result", "duration_ms", "invocation_id"} {
		if item, ok := source[key]; ok {
			if text, ok := item.(string); ok {
				result[key] = boundedString(text, 8000)
				continue
			}
			result[key] = item
		}
	}
	return result
}

func boundedString(value string, limit int) string {
	value = strings.TrimSpace(value)
	if limit > 0 && len(value) > limit {
		return value[:limit] + "...[truncated]"
	}
	return value
}
