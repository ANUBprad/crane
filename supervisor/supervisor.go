package supervisor

import (
	"bytes"
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"crane/internal/runtimeenv"
	workspacepath "crane/internal/workspace"
	"crane/mcpruntime"
	"crane/persistence"
	"crane/python_protocol"
)

const (
	// Python's first import of the LangGraph stack can take several seconds on
	// a cold Windows machine or under build load. Keep the probe bounded, but
	// do not report a healthy runtime as unavailable during that cold start.
	runtimeProbeTimeout     = 15 * time.Second
	maxConcurrentTasks      = 2
	cancelAckTimeout        = 5 * time.Second
	processCleanupTimeout   = 3 * time.Second
	maxTaskInputBytes       = 64 << 10
	maxEventSubscribers     = 32
	eventBufferSize         = 128
	approvalRejectionReason = "approval rejected by user"
)

var (
	// A locally installed CPU-only chat model can take several minutes to load
	// and answer its first request. Keep the bound, but allow real inference.
	// It is a variable so deterministic supervisor tests can exercise deadline
	// handling without waiting for the production budget.
	taskExecutionTimeout = 180 * time.Second

	// ErrTaskNotAdmittable is returned before a task record is created.
	ErrTaskNotAdmittable = errors.New("task is not admittable")
	// ErrTaskNotActive reports a cancellation for a task with no live runtime.
	ErrTaskNotActive = errors.New("task has no active runtime")
)

type taskContext struct {
	ConversationID string
	Messages       []python_protocol.ConversationMessage
	Workspace      string
}

type runningTask struct {
	id      string
	cancel  context.CancelFunc
	stdin   io.WriteCloser
	stderr  *boundedBuffer
	write   sync.Mutex
	done    chan struct{}
	once    sync.Once
	retired atomic.Bool

	assistantMu          sync.Mutex
	assistantText        strings.Builder
	assistantLastSnap    time.Time
	assistantLastSnapLen int
}

func (r *runningTask) send(message any) error {
	encoded, err := json.Marshal(message)
	if err != nil {
		return err
	}
	encoded = append(encoded, '\n')
	r.write.Lock()
	defer r.write.Unlock()
	_, err = r.stdin.Write(encoded)
	return err
}

// retireActiveTask stops a still-live runtime before a replacement run starts.
// Approval can arrive while the old runtime is writing its final checkpoint;
// without retirement its late result can overwrite the granted checkpoint.
func (s *Supervisor) retireActiveTask(id string) {
	s.activeMu.Lock()
	active := s.active[id]
	if active != nil {
		delete(s.active, id)
	}
	s.activeMu.Unlock()
	if active == nil {
		return
	}
	active.retired.Store(true)
	active.cancel()
	_ = active.stdin.Close()
}

type eventSubscription struct {
	ch   chan persistence.TaskEvent
	once sync.Once
}

func (s *eventSubscription) close() {
	s.once.Do(func() { close(s.ch) })
}

type eventHub struct {
	mu    sync.Mutex
	store *persistence.Store
	subs  map[string]map[*eventSubscription]struct{}
}

func newEventHub(store *persistence.Store) *eventHub {
	return &eventHub{store: store, subs: make(map[string]map[*eventSubscription]struct{})}
}

func (h *eventHub) subscribe(id string, after int64) (<-chan persistence.TaskEvent, func(), error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if len(h.subs[id]) >= maxEventSubscribers {
		return nil, nil, errors.New("event subscriber limit reached")
	}
	replay := make([]persistence.TaskEvent, 0, eventBufferSize)
	cursor := after
	for {
		page, err := h.store.GetTaskEventsAfter(id, cursor, eventBufferSize)
		if err != nil {
			return nil, nil, err
		}
		if len(page) == 0 {
			break
		}
		replay = append(replay, page...)
		cursor = page[len(page)-1].Seq
		if len(page) < eventBufferSize {
			break
		}
	}
	bufSize := eventBufferSize
	if len(replay)+eventBufferSize > bufSize {
		bufSize = len(replay) + eventBufferSize
	}
	sub := &eventSubscription{ch: make(chan persistence.TaskEvent, bufSize)}
	for _, event := range replay {
		sub.ch <- event
	}
	if h.subs[id] == nil {
		h.subs[id] = make(map[*eventSubscription]struct{})
	}
	h.subs[id][sub] = struct{}{}
	return sub.ch, func() {
		h.mu.Lock()
		defer h.mu.Unlock()
		if subscribers := h.subs[id]; subscribers != nil {
			delete(subscribers, sub)
			if len(subscribers) == 0 {
				delete(h.subs, id)
			}
		}
		sub.close()
	}, nil
}

func (h *eventHub) publish(event persistence.TaskEvent) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for sub := range h.subs[event.TaskID] {
		select {
		case sub.ch <- event:
		default:
			delete(h.subs[event.TaskID], sub)
			sub.close()
		}
	}
}

// Supervisor owns process supervision, task admission and durable lifecycle.
type Supervisor struct {
	pythonRuntimePath string
	pythonArgs        []string
	shutdownTimeout   time.Duration
	store             *persistence.Store
	started           atomic.Bool
	ctx               context.Context
	cancel            context.CancelFunc
	wg                sync.WaitGroup
	limits            chan struct{}
	activeMu          sync.Mutex
	active            map[string]*runningTask
	taskContexts      map[string]taskContext
	emitMu            sync.Mutex
	events            *eventHub
}

// New creates a new Supervisor with the default per-user persistence store.
func New() *Supervisor {
	store, err := persistence.NewStore(persistence.DBPath())
	if err != nil {
		fmt.Fprintf(os.Stderr, "Warning: failed to initialize SQLite store: %v\n", persistence.RedactMCPValue(err.Error()))
		store = nil
	}
	return NewWithStore(store)
}

// NewWithStore creates a Supervisor around an existing persistence store.
func NewWithStore(store *persistence.Store) *Supervisor {
	ctx, cancel := context.WithCancel(context.Background())
	return &Supervisor{
		store:           store,
		ctx:             ctx,
		cancel:          cancel,
		shutdownTimeout: 10 * time.Second,
		limits:          make(chan struct{}, maxConcurrentTasks),
		active:          make(map[string]*runningTask),
		taskContexts:    make(map[string]taskContext),
		events:          newEventHub(store),
	}
}

// Start validates dependencies, reconciles interrupted work and marks the
// supervisor ready. Queued work begins only after startup reconciliation.
func (s *Supervisor) Start() error {
	if s == nil || s.store == nil {
		return errors.New("supervisor persistence store is not initialized")
	}
	if err := s.store.HealthCheck(); err != nil {
		return fmt.Errorf("supervisor store health check: %w", err)
	}
	if s.ctx == nil {
		s.ctx, s.cancel = context.WithCancel(context.Background())
	}
	s.started.Store(true)
	if err := s.recoverInterruptedTasks(); err != nil {
		s.started.Store(false)
		return err
	}
	return nil
}

// IsRunning reports supervisor lifecycle state, not mere API liveness.
func (s *Supervisor) IsRunning() bool {
	return s != nil && s.started.Load()
}

// Store returns the supervisor-owned persistence store.
func (s *Supervisor) Store() *persistence.Store {
	if s == nil {
		return nil
	}
	return s.store
}

// SetPythonRuntime overrides the Python executable used for probes and tasks.
func (s *Supervisor) SetPythonRuntime(path string) {
	if s != nil {
		s.pythonRuntimePath = path
	}
}

// RuntimeAvailable probes the Python agent runtime through its health command.
func (s *Supervisor) RuntimeAvailable() (bool, string) {
	if !s.IsRunning() {
		return false, "supervisor is not running"
	}
	candidates := []string{s.pythonRuntimePath}
	if s.pythonRuntimePath == "" {
		candidates = runtimeenv.PythonCandidates()
	}
	for _, runtimePath := range candidates {
		if runtimePath == "" {
			continue
		}
		ctx, cancel := context.WithTimeout(context.Background(), runtimeProbeTimeout)
		cmd := exec.CommandContext(ctx, runtimePath, "-m", "crane.python_runtime", "--health")
		runtimeenv.Configure(cmd)
		output, err := cmd.Output()
		cancel()
		if err != nil {
			continue
		}
		var response struct {
			Protocol      string `json:"protocol"`
			Status        string `json:"status"`
			Version       string `json:"version"`
			PythonVersion string `json:"python_version"`
		}
		if json.Unmarshal(output, &response) != nil {
			return false, "python runtime returned an invalid health response"
		}
		if response.Status != "healthy" || response.Version != python_protocol.ProtocolVersion ||
			response.Protocol != "crane-agent/"+python_protocol.ProtocolVersion {
			return false, "python runtime health check did not pass"
		}
		detail := "Python"
		if response.PythonVersion != "" {
			detail += " " + response.PythonVersion
		}
		return true, detail
	}
	return false, "python runtime is unavailable"
}

// HealthCheck verifies supervisor state and store responsiveness.
func (s *Supervisor) HealthCheck() error {
	if !s.IsRunning() {
		return errors.New("supervisor is not running")
	}
	return s.store.HealthCheck()
}

// AdmitTask durably accepts one task and then schedules bounded execution.
func (s *Supervisor) AdmitTask(id, input string) (persistence.TaskRecord, error) {
	return s.AdmitTaskWithContext(id, input, "", nil, "")
}

// AdmitTaskWithContext durably accepts one task with optional conversation context and workspace.
func (s *Supervisor) AdmitTaskWithContext(id, input string, conversationID string, conversationMessages []python_protocol.ConversationMessage, workspace string) (persistence.TaskRecord, error) {
	if !s.IsRunning() {
		return persistence.TaskRecord{}, errors.New("supervisor is not running")
	}
	if !persistence.ValidTaskID(id) {
		return persistence.TaskRecord{}, ErrTaskNotAdmittable
	}
	if strings.TrimSpace(input) == "" || len(input) > maxTaskInputBytes {
		return persistence.TaskRecord{}, ErrTaskNotAdmittable
	}
	if conversationID != "" && !persistence.ValidConversationID(conversationID) {
		return persistence.TaskRecord{}, ErrTaskNotAdmittable
	}
	if len(conversationMessages) > 200 {
		return persistence.TaskRecord{}, ErrTaskNotAdmittable
	}
	workspace = strings.TrimSpace(workspace)
	if workspace != "" {
		canonical, err := workspacepath.Validate(workspace)
		if err != nil {
			return persistence.TaskRecord{}, fmt.Errorf("%w: %v", ErrTaskNotAdmittable, err)
		}
		workspace = canonical
	}
	if _, err := s.store.CreateTaskWithWorkspace(id, "queued", input, workspace); err != nil {
		return persistence.TaskRecord{}, err
	}
	if conversationID != "" || len(conversationMessages) > 0 || workspace != "" {
		s.activeMu.Lock()
		s.taskContexts[id] = taskContext{
			ConversationID: conversationID,
			Messages:       append([]python_protocol.ConversationMessage(nil), conversationMessages...),
			Workspace:      workspace,
		}
		s.activeMu.Unlock()
	}
	s.emitEvent(id, "task_admitted", map[string]any{"status": "queued"})
	s.enqueue(id, input, nil, false)
	return s.store.GetTaskRecord(id)
}

// CancelTask requests supervisor-owned cancellation and waits for a bounded
// acknowledgement. An unconfirmed outcome is recorded as failed, not cancelled.
func (s *Supervisor) CancelTask(id string) (persistence.TaskRecord, error) {
	if !s.IsRunning() {
		return persistence.TaskRecord{}, errors.New("supervisor is not running")
	}
	if !persistence.ValidTaskID(id) {
		return persistence.TaskRecord{}, persistence.ErrTaskNotFound
	}
	record, err := s.store.GetTaskRecord(id)
	if err != nil {
		return persistence.TaskRecord{}, err
	}
	if isTerminal(record.Status) {
		return record, nil
	}
	changed, err := s.store.TransitionTask(id, "cancelling", "queued", "starting", "running", "waiting_approval")
	if err != nil {
		return persistence.TaskRecord{}, err
	}
	if !changed {
		return s.store.GetTaskRecord(id)
	}
	s.emitEvent(id, "cancellation_requested", map[string]any{"status": "cancelling"})

	s.activeMu.Lock()
	active := s.active[id]
	s.activeMu.Unlock()
	if active == nil {
		if err := s.finalize(id, "cancelled", "", "task cancelled before execution", nil); err != nil {
			return persistence.TaskRecord{}, err
		}
		return s.store.GetTaskRecord(id)
	}
	if err := active.send(python_protocol.TaskCancellation{
		Message: python_protocol.Message{Version: python_protocol.ProtocolVersion, Type: python_protocol.TypeTaskCancellation},
		TaskID:  id,
		Reason:  "supervisor_request",
	}); err != nil {
		active.cancel()
	}
	select {
	case <-active.done:
	case <-time.After(cancelAckTimeout):
		_ = active.finish(s, "failed", `{"code":"cancellation_unconfirmed"}`, "cancellation outcome could not be confirmed", nil)
		active.cancel()
		<-active.done
	}
	return s.store.GetTaskRecord(id)
}

func isMCPFingerprintScope(scope string) bool {
	if len(scope) != 64 {
		return false
	}
	_, err := hex.DecodeString(scope)
	return err == nil
}

func approvalRequestIDForInvocation(invocationID string) string {
	id := "approval-" + strings.TrimSpace(invocationID)
	if len(id) > 128 {
		id = id[:128]
	}
	return id
}

func toolResultArguments(raw json.RawMessage) any {
	if len(raw) == 0 {
		return map[string]any{}
	}
	var decoded any
	if err := json.Unmarshal(raw, &decoded); err != nil {
		return map[string]any{}
	}
	if arguments, ok := decoded.(map[string]any); ok {
		return arguments
	}
	return map[string]any{}
}

// recordMCPApprovalRequest turns a policy-blocked model tool call into a
// durable exact-action approval request. The workflow checkpoint carries the
// same fingerprint as its pending scope, so task approval can grant only this
// precise server, tool and redacted argument set.
func (s *Supervisor) recordMCPApprovalRequest(taskID string, result *python_protocol.ToolResult) {
	if result.Status != "blocked" || result.PolicyDecision != "approval_required" {
		return
	}
	fingerprint := persistence.ApprovalFingerprint(taskID, result.ServerID, result.ToolName, toolResultArguments(result.Arguments), s.taskWorkspace(taskID))
	if fingerprint == "" {
		return
	}
	request := persistence.ApprovalRequestRecord{
		ID:          approvalRequestIDForInvocation(result.InvocationID),
		TaskID:      taskID,
		ServerID:    result.ServerID,
		ToolName:    result.ToolName,
		Arguments:   result.Arguments,
		Fingerprint: fingerprint,
	}
	if err := s.store.CreateApprovalRequest(request); err != nil {
		s.emitEvent(taskID, "mcp_approval_request_error", map[string]any{"code": "approval_request_not_saved"})
	}
}

func (s *Supervisor) scrubCheckpointGrant(taskID, fingerprint string) {
	if fingerprint == "" {
		return
	}
	checkpoint, hasCheckpoint := s.store.GetLatestTaskState(taskID)
	if !hasCheckpoint || !json.Valid(checkpoint) {
		return
	}
	var ckpt map[string]any
	if err := json.Unmarshal(checkpoint, &ckpt); err != nil {
		return
	}
	raw, ok := ckpt["granted_approvals"].([]any)
	if !ok {
		return
	}
	filtered := make([]string, 0, len(raw))
	changed := false
	for _, item := range raw {
		value, ok := item.(string)
		if !ok {
			continue
		}
		if value == fingerprint {
			changed = true
			continue
		}
		filtered = append(filtered, value)
	}
	if !changed {
		return
	}
	ckpt["granted_approvals"] = filtered
	if data, err := json.Marshal(ckpt); err == nil {
		_ = s.store.SaveTaskState(taskID, data)
	}
}

func (s *Supervisor) consumeGrantForToolResult(taskID string, result *python_protocol.ToolResult) {
	if result.Status == "blocked" || result.PolicyDecision == "allowed" {
		return
	}
	fingerprint := persistence.ApprovalFingerprint(taskID, result.ServerID, result.ToolName, toolResultArguments(result.Arguments), s.taskWorkspace(taskID))
	if fingerprint == "" {
		return
	}
	if err := s.store.ConsumeGrantedApproval(taskID, fingerprint); err != nil {
		s.emitEvent(taskID, "mcp_approval_consume_error", map[string]any{"code": "approval_grant_not_consumed"})
	}
	s.scrubCheckpointGrant(taskID, fingerprint)
}

// decideMCPApproval links a task-level decision to the exact MCP request it
// approves. A fingerprint scope is bound to one task and one argument set.
func (s *Supervisor) decideMCPApproval(taskID, scope, decision string) error {
	if !isMCPFingerprintScope(scope) {
		return nil
	}
	record, err := s.store.GetApprovalByFingerprint(scope)
	if errors.Is(err, persistence.ErrApprovalNotFound) {
		return nil
	}
	if err != nil {
		return err
	}
	if record.TaskID != taskID {
		return errors.New("approval scope belongs to another task")
	}
	if record.Status == "pending" {
		_, err := s.store.DecideApprovalRequest(record.ID, decision, "task-approval")
		return err
	}
	if record.Status == decision {
		return nil
	}
	return fmt.Errorf("approval request is %q", record.Status)
}

// ApproveTask grants an approval scope and resumes a waiting-for-approval task.
// If approved is false, the task remains terminal/failed with a clear rejection.
func (s *Supervisor) ApproveTask(id string, approved bool, scope string) (persistence.TaskRecord, error) {
	if !s.IsRunning() {
		return persistence.TaskRecord{}, errors.New("supervisor is not running")
	}
	if !persistence.ValidTaskID(id) {
		return persistence.TaskRecord{}, persistence.ErrTaskNotFound
	}
	record, err := s.store.GetTaskRecord(id)
	if err != nil {
		return persistence.TaskRecord{}, err
	}
	checkpoint, hasCheckpoint := s.store.GetLatestTaskState(id)
	var ckpt map[string]any
	if hasCheckpoint && json.Valid(checkpoint) {
		_ = json.Unmarshal(checkpoint, &ckpt)
	}
	execStatus, _ := ckpt["execution_status"].(string)
	waiting := execStatus == "waiting_for_approval" || record.Status == "waiting_approval"
	if !waiting {
		return record, errors.New("task is not waiting for approval")
	}
	pendingScope, pendingReason := persistence.ApprovalPendingFromCheckpoint(checkpoint)
	if pendingScope != "" {
		if scope != pendingScope {
			return record, fmt.Errorf("approval_scope_mismatch: expected %q", pendingScope)
		}
	} else if pendingReason != "" {
		// Keep reason-only approvals informative without inventing a scope.
		scope = ""
	}
	decision := "denied"
	if approved {
		decision = "granted"
	}
	if err := s.decideMCPApproval(id, scope, decision); err != nil {
		return record, err
	}
	if !approved {
		s.emitEvent(id, "approval_rejected", map[string]any{"scope": scope})
		// The workflow checkpoint is the source of pending approval state. A
		// rejection must persist a terminal checkpoint too; otherwise the latest
		// checkpoint keeps advertising a scope that can never be granted.
		if err := s.store.SaveTaskState(id, rejectedApprovalCheckpoint(ckpt)); err != nil {
			return persistence.TaskRecord{}, err
		}
		if err := s.finalize(id, "failed", record.Result, approvalRejectionReason, nil); err != nil {
			return persistence.TaskRecord{}, err
		}
		return s.store.GetTaskRecord(id)
	}

	// Retire any runtime that is still finalizing the approval pause before the
	// replacement run is enqueued with the newly granted checkpoint.
	s.retireActiveTask(id)

	// Merge granted approvals in checkpoint.
	grants := []string{}
	if existing, ok := ckpt["granted_approvals"].([]any); ok {
		for _, g := range existing {
			if gs, ok := g.(string); ok && gs != "" {
				grants = append(grants, gs)
			}
		}
	}
	if scope != "" {
		found := false
		for _, g := range grants {
			if g == scope {
				found = true
				break
			}
		}
		if !found {
			grants = append(grants, scope)
		}
	}
	if ckpt == nil {
		ckpt = map[string]any{}
	}
	ckpt["granted_approvals"] = grants
	ckpt["execution_status"] = "running"
	ckpt["state"] = "running"
	ckpt["failure_reason"] = nil
	ckpt["resumable"] = true
	updatedCheckpoint, _ := json.Marshal(ckpt)
	_ = s.store.SaveTaskState(id, updatedCheckpoint)
	if err := s.store.UpdateTaskStatus(id, "queued"); err != nil {
		return persistence.TaskRecord{}, err
	}
	// Restore persisted conversation/workspace context if this supervisor did
	// not already own it before the approval pause.
	s.restoreTaskContext(id, updatedCheckpoint)
	task, err := s.store.GetTask(id)
	if err != nil {
		return persistence.TaskRecord{}, err
	}
	s.emitEvent(id, "approval_granted", map[string]any{"scope": scope})
	s.enqueue(id, task["input"], updatedCheckpoint, true)
	return s.store.GetTaskRecord(id)
}

// rejectedApprovalCheckpoint rewrites a waiting-for-approval checkpoint into a
// terminal one. The workflow checkpoint is the durable source of approval
// state, so a rejection must not leave a stale scope available to a later
// approval request or task-list response.
func rejectedApprovalCheckpoint(checkpoint map[string]any) []byte {
	terminal := make(map[string]any, len(checkpoint)+6)
	for key, value := range checkpoint {
		terminal[key] = value
	}
	if generation, ok := terminal["generation"].(map[string]any); ok {
		cleared := make(map[string]any, len(generation))
		for key, value := range generation {
			if key != "pending_approval" {
				cleared[key] = value
			}
		}
		terminal["generation"] = cleared
	}
	delete(terminal, "pending_approval_scope")
	delete(terminal, "pending_approval_reason")
	if steps, ok := terminal["plan"].([]any); ok {
		updated := make([]any, len(steps))
		for index, raw := range steps {
			step, ok := raw.(map[string]any)
			if !ok {
				updated[index] = raw
				continue
			}
			clone := make(map[string]any, len(step))
			for key, value := range step {
				clone[key] = value
			}
			if status, _ := clone["status"].(string); status == "waiting_approval" || status == "waiting_input" {
				clone["status"] = "failed"
			}
			updated[index] = clone
		}
		terminal["plan"] = updated
	}
	terminal["state"] = "failed"
	terminal["execution_status"] = "failed"
	terminal["failure_reason"] = approvalRejectionReason
	terminal["result_summary"] = "Approval rejected by user"
	terminal["resumable"] = false
	encoded, err := json.Marshal(terminal)
	if err != nil {
		return []byte(`{"state":"failed","execution_status":"failed","failure_reason":"approval rejected by user"}`)
	}
	return encoded
}

// SubscribeTaskEvents replays persisted events after a cursor and delivers
// live events. Disconnecting never cancels the underlying task.
func (s *Supervisor) SubscribeTaskEvents(id string, after int64) (<-chan persistence.TaskEvent, func(), error) {
	if !s.IsRunning() {
		return nil, nil, errors.New("supervisor is not running")
	}
	if !persistence.ValidTaskID(id) {
		return nil, nil, persistence.ErrTaskNotFound
	}
	if _, err := s.store.GetTaskRecord(id); err != nil {
		return nil, nil, err
	}
	return s.events.subscribe(id, after)
}

func (s *Supervisor) handleAssistantDelta(task *runningTask, taskID string, payload json.RawMessage) {
	var p struct {
		Delta string `json:"delta"`
		Text  string `json:"text"`
	}
	_ = json.Unmarshal(payload, &p)
	delta := p.Delta
	if delta == "" {
		delta = p.Text
	}
	if delta != "" && task != nil {
		task.assistantMu.Lock()
		task.assistantText.WriteString(delta)
		fullLen := task.assistantText.Len()
		shouldSnap := task.assistantLastSnap.IsZero() || time.Since(task.assistantLastSnap) >= 2*time.Second || fullLen-task.assistantLastSnapLen >= 2048
		var snapText string
		if shouldSnap {
			snapText = task.assistantText.String()
			task.assistantLastSnap = time.Now()
			task.assistantLastSnapLen = fullLen
		}
		task.assistantMu.Unlock()
		if shouldSnap && strings.TrimSpace(snapText) != "" {
			s.emitEventWithPersist(taskID, "assistant.snapshot", map[string]any{"text": snapText, "partial": true}, true)
		}
	}
	// Publish ephemeral delta for live clients.
	s.emitEventWithPersist(taskID, "assistant.delta", json.RawMessage(payload), false)
}

func (s *Supervisor) emitEvent(taskID, eventType string, payload any) {
	s.emitEventWithPersist(taskID, eventType, payload, !ephemeralEventType(eventType))
}

func ephemeralEventType(eventType string) bool {
	switch eventType {
	case "assistant.delta":
		return true
	default:
		return false
	}
}

func (s *Supervisor) emitEventWithPersist(taskID, eventType string, payload any, persist bool) {
	publish := func(seq int64) {
		event := persistence.TaskEvent{
			ID: seq, Seq: seq, EventVersion: persistence.EventSchemaVersion,
			TaskID: taskID, Timestamp: time.Now().UTC().Format(time.RFC3339Nano),
			Type: eventType, Payload: mustJSON(payload),
		}
		s.events.publish(event)
	}
	if !persist {
		publish(0)
		return
	}
	// Persist and publish under one lock so concurrent emitters cannot commit
	// seq N+1 before publishing seq N. Consumers rely on monotonic delivery.
	s.emitMu.Lock()
	defer s.emitMu.Unlock()
	seq, err := s.store.AppendTaskEvent(taskID, eventType, payload)
	if err != nil {
		return
	}
	publish(seq)
}

func mustJSON(value any) json.RawMessage {
	encoded, err := json.Marshal(value)
	if err != nil {
		return json.RawMessage(`{}`)
	}
	return encoded
}

func (s *Supervisor) enqueue(id, input string, checkpoint []byte, resume bool) {
	s.wg.Add(1)
	go func() {
		defer s.wg.Done()
		s.executeTask(id, input, checkpoint, resume)
	}()
}

func (s *Supervisor) executeTask(id, input string, checkpoint []byte, resume bool) {
	select {
	case s.limits <- struct{}{}:
	case <-s.ctx.Done():
		return
	}
	defer func() { <-s.limits }()

	record, err := s.store.GetTaskRecord(id)
	if err != nil || isTerminal(record.Status) {
		return
	}
	if record.Status == "cancelling" || record.Status == "cancelled" {
		_ = s.finalize(id, "cancelled", "", "task cancelled before execution", nil)
		return
	}
	changed, err := s.store.TransitionTask(id, "starting", "queued", "starting")
	if err != nil {
		return
	}
	if !changed && record.Status != "starting" && record.Status != "running" {
		return
	}
	s.emitEvent(id, "task_starting", map[string]any{"status": "starting"})

	taskCtx, cancel := context.WithTimeout(s.ctx, taskExecutionTimeout)
	defer cancel()
	cmd := s.pythonCommand(taskCtx)
	stdin, err := cmd.StdinPipe()
	if err != nil {
		_ = s.finalize(id, "failed", "", "unable to create Python runtime input", nil)
		return
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		_ = stdin.Close()
		_ = s.finalize(id, "failed", "", "unable to create Python runtime output", nil)
		return
	}
	stderr := &boundedBuffer{limit: 16 << 10}
	cmd.Stderr = stderr
	if err := cmd.Start(); err != nil {
		_ = stdin.Close()
		_ = s.finalize(id, "failed", "", "unable to start Python runtime", nil)
		return
	}
	task := &runningTask{id: id, cancel: cancel, stdin: stdin, stderr: stderr, done: make(chan struct{})}
	s.activeMu.Lock()
	s.active[id] = task
	s.activeMu.Unlock()
	keepContext := false
	defer func() {
		s.activeMu.Lock()
		if s.active[id] == task {
			delete(s.active, id)
			if !keepContext {
				delete(s.taskContexts, id)
			}
		}
		s.activeMu.Unlock()
	}()

	servers, grants, err := s.mcpSubmissionContext(id)
	if err != nil {
		cancel()
		_ = task.finish(s, "failed", "", "unable to load MCP execution context", nil)
		return
	}
	s.activeMu.Lock()
	ctxMeta := s.taskContexts[id]
	s.activeMu.Unlock()
	if ctxMeta.Workspace == "" {
		ctxMeta.Workspace = s.taskWorkspace(id)
	}
	submission := python_protocol.TaskSubmission{
		Message:              python_protocol.Message{Version: python_protocol.ProtocolVersion, Type: python_protocol.TypeTaskSubmission},
		TaskID:               id,
		Input:                input,
		Resume:               resume,
		Checkpoint:           checkpoint,
		TimeoutMs:            taskExecutionTimeout.Milliseconds(),
		MCPServers:           servers,
		GrantedApprovals:     grants,
		ConversationID:       ctxMeta.ConversationID,
		ConversationMessages: ctxMeta.Messages,
		Workspace:            ctxMeta.Workspace,
	}
	if err := task.send(submission); err != nil {
		cancel()
		_ = task.finish(s, "failed", "", "unable to submit task to Python runtime", nil)
		return
	}
	// A cancellation can arrive between admission and child registration. Once
	// the child exists, forward that decision so its later result cannot revive
	// a task the supervisor already cancelled.
	if record, err := s.store.GetTaskRecord(id); err == nil &&
		(record.Status == "cancelling" || isTerminal(record.Status)) {
		cancellation := python_protocol.TaskCancellation{
			Message: python_protocol.Message{Version: python_protocol.ProtocolVersion, Type: python_protocol.TypeTaskCancellation},
			TaskID:  id,
			Reason:  "supervisor_request",
		}
		if err := task.send(cancellation); err != nil {
			cancel()
		}
	}

	reader := python_protocol.NewFrameReader(stdout)
	for {
		frame, readErr := python_protocol.ReadFrame(reader)
		if readErr != nil {
			break
		}
		if s.handleProtocolFrame(id, task, frame) {
			break
		}
	}
	cancel()
	// Wait must not run until stdout reads have finished; Cmd.Wait closes the
	// parent's pipe copies and can otherwise drop terminal protocol frames.
	waitDone := make(chan error, 1)
	go func() { waitDone <- cmd.Wait() }()
	var waitErr error
	select {
	case waitErr = <-waitDone:
	case <-time.After(processCleanupTimeout):
		if cmd.Process != nil {
			_ = cmd.Process.Kill()
		}
		waitErr = <-waitDone
	}
	_ = stdin.Close()
	if stderrText := strings.TrimSpace(stderr.String()); stderrText != "" {
		fmt.Fprintln(os.Stderr, "CRANE: task runtime stderr: "+fmt.Sprint(persistence.RedactMCPValue(stderrText)))
	}
	if record, err := s.store.GetTaskRecord(id); err == nil && isTerminal(record.Status) {
		return
	}
	if task.retired.Load() {
		return
	}
	if s.ctx.Err() != nil {
		s.emitEvent(id, "recovery_deferred", map[string]any{"reason": "supervisor_shutdown"})
		return
	}
	if errors.Is(taskCtx.Err(), context.DeadlineExceeded) {
		s.emitEvent(id, "task_deadline_exceeded", map[string]any{"timeout_ms": taskExecutionTimeout.Milliseconds()})
		_ = task.finish(s, "failed", `{"code":"task_deadline_exceeded"}`, "Exceeded supervisor execution budget", nil)
		return
	}
	resumeCheckpoint, shouldResume := s.handleRuntimeCrash(id, task, waitErr)
	if shouldResume {
		// The replacement run inherits the Conversation/workspace context. Keep
		// it out of this run's deferred cleanup until the replacement exits.
		keepContext = true
		s.restoreTaskContext(id, resumeCheckpoint)
		s.enqueue(id, input, resumeCheckpoint, true)
	}
}

// handleRuntimeCrash reconciles a runtime exit that produced no terminal
// result. It resumes only when the persisted checkpoint is safe or an exact
// side-effect completion is evidenced; otherwise it finalizes conservatively.
func (s *Supervisor) handleRuntimeCrash(id string, task *runningTask, waitErr error) ([]byte, bool) {
	payload := map[string]any{"reason": boundedRuntimeExitReason(waitErr)}
	checkpoint, ok := s.store.GetLatestTaskState(id)
	if !ok {
		payload["decision"] = "uncertain"
		s.emitEvent(id, "runtime_crash", payload)
		_ = task.finish(s, "failed", `{"code":"runtime_crash"}`, "Python runtime exited before a checkpoint was available", nil)
		return nil, false
	}
	var state map[string]any
	if err := json.Unmarshal(checkpoint, &state); err == nil {
		if status, _ := state["execution_status"].(string); status == "waiting_for_approval" {
			payload["decision"] = "approval_wait_preserved"
			s.emitEvent(id, "runtime_crash", payload)
			_ = s.store.UpdateTaskStatus(id, "waiting_approval")
			s.restoreTaskContext(id, checkpoint)
			return nil, false
		}
	}
	decision, err := s.reconcileRecovery(id, checkpoint)
	if err != nil {
		decision = recoveryDecision{Action: "uncertain", Reason: "reconciliation_failed"}
	}
	payload["decision"] = decision.Action
	payload["detail"] = decision.Reason
	payload["evidence"] = decision.Evidence
	s.emitEvent(id, "runtime_crash", payload)
	switch decision.Action {
	case "confirmed":
		if err := s.store.SaveTaskState(id, decision.Checkpoint); err != nil {
			_ = task.finish(s, "failed", `{"code":"recovery_checkpoint_failed"}`, "Recovered checkpoint could not be persisted", nil)
			return nil, false
		}
		checkpoint = decision.Checkpoint
		fallthrough
	case "resume":
		changed, err := s.store.TransitionTask(id, "starting", "queued", "starting", "running")
		if err != nil {
			_ = task.finish(s, "failed", `{"code":"recovery_transition_failed"}`, "Recovered task could not be requeued", nil)
			return nil, false
		}
		if !changed {
			// Another recovery path won the transition; never enqueue a second
			// runtime for the same task.
			s.emitEvent(id, "recovery_skipped", map[string]any{"reason": "recovery_transition_not_won", "decision": decision.Action})
			return nil, false
		}
		s.emitEvent(id, "recovery_resumed", map[string]any{
			"reason": decision.Reason, "checkpoint": true, "evidence": decision.Evidence,
		})
		return checkpoint, true
	case "exhausted":
		_ = task.finish(s, "failed", `{"code":"recovery_attempt_limit"}`, "Automatic recovery attempt limit reached", nil)
	default:
		_ = task.finish(s, "failed", `{"code":"ambiguous_recovery"}`, "Runtime exited during an operation whose completion could not be proven", nil)
	}
	return nil, false
}

func boundedRuntimeExitReason(err error) string {
	if err == nil {
		return "runtime_exited_without_terminal_result"
	}
	return boundedString(persistence.RedactMCPValue(err.Error()).(string), 500)
}

// restoreTaskContext rebuilds conversation and workspace context after a
// supervisor or runtime restart. Persisted conversation messages remain the
// durable source; in-memory context is only a bounded cache.
func (s *Supervisor) taskWorkspace(id string) string {
	if s == nil || s.store == nil {
		return ""
	}
	s.activeMu.Lock()
	workspace := s.taskContexts[id].Workspace
	s.activeMu.Unlock()
	if workspace != "" {
		return workspace
	}
	record, err := s.store.GetTaskRecord(id)
	if err != nil {
		return ""
	}
	return record.Workspace
}

func (s *Supervisor) restoreTaskContext(id string, checkpoint []byte) {
	s.activeMu.Lock()
	ctx := s.taskContexts[id]
	s.activeMu.Unlock()
	// The durable task record is authoritative after a restart. The checkpoint
	// remains a compatibility source for tasks admitted by older builds.
	if record, err := s.store.GetTaskRecord(id); err == nil && record.Workspace != "" {
		ctx.Workspace = record.Workspace
	}
	var state map[string]any
	if len(checkpoint) > 0 && json.Unmarshal(checkpoint, &state) == nil {
		if ctx.ConversationID == "" {
			ctx.ConversationID, _ = state["conversation_id"].(string)
		}
		if ctx.Workspace == "" {
			ctx.Workspace, _ = state["workspace"].(string)
		}
	}
	if len(ctx.Messages) == 0 && persistence.ValidConversationID(ctx.ConversationID) {
		messages, err := s.store.GetRecentConversationMessages(ctx.ConversationID, 200)
		if err == nil {
			for _, message := range messages {
				ctx.Messages = append(ctx.Messages, python_protocol.ConversationMessage{Role: message.Role, Content: message.Content})
			}
		}
	}
	s.activeMu.Lock()
	s.taskContexts[id] = ctx
	s.activeMu.Unlock()
}

// mcpSubmissionContext supplies the task child with enabled server configs and
// exact approval grants for that task context. Environment values travel only on
// this private process boundary; they are never written to task events or API
// responses.
func (s *Supervisor) mcpSubmissionContext(taskID string) ([]python_protocol.MCPServerConfigMessage, []string, error) {
	records, err := s.store.ListMCPServers()
	if err != nil {
		return nil, nil, err
	}
	servers := make([]python_protocol.MCPServerConfigMessage, 0, len(records))
	for _, record := range records {
		if !record.Enabled || len(servers) >= 32 {
			continue
		}
		servers = append(servers, python_protocol.MCPServerConfigMessage{
			ServerID:                 record.ID,
			Name:                     record.Name,
			Transport:                record.Transport,
			Command:                  record.Command,
			Args:                     append([]string{}, record.Args...),
			Env:                      record.Env,
			URL:                      record.URL,
			AuthTokenEnv:             record.AuthTokenEnv,
			Enabled:                  record.Enabled,
			ConnectTimeoutSeconds:    record.ConnectTimeoutSeconds,
			InvocationTimeoutSeconds: record.InvocationTimeoutSeconds,
			AllowRemoteEndpoint:      record.AllowRemoteEndpoint,
		})
	}
	grants, err := s.store.GrantedApprovalFingerprints(taskID)
	if err != nil {
		return nil, nil, err
	}
	if len(grants) > 128 {
		grants = grants[:128]
	}
	return servers, grants, nil
}

func (s *Supervisor) pythonCommand(ctx context.Context) *exec.Cmd {
	runtimePath := s.pythonRuntimePath
	if runtimePath == "" {
		candidates := runtimeenv.PythonCandidates()
		runtimePath = candidates[0]
	}
	args := append([]string{}, s.pythonArgs...)
	if len(args) == 0 {
		args = []string{"-m", "crane.python_runtime", "--protocol"}
	}
	cmd := exec.CommandContext(ctx, runtimePath, args...)
	runtimeenv.Configure(cmd)
	return cmd
}

func (s *Supervisor) handleProtocolFrame(id string, task *runningTask, frame []byte) bool {
	if task.retired.Load() {
		return true
	}
	base, err := python_protocol.Unmarshal(frame)
	if err != nil {
		s.emitEvent(id, "protocol_error", map[string]any{"code": "invalid_message"})
		return true
	}
	switch base.Type {
	case python_protocol.TypeRuntimeIdentity:
		identity, err := python_protocol.DecodeRuntimeIdentity(frame)
		if err == nil {
			ref := fmt.Sprintf("python/%s/pid/%d", identity.RuntimeVersion, identity.PID)
			_ = s.store.SetTaskWorkflowRef(id, ref)
		}
	case python_protocol.TypeTaskState:
		state, err := python_protocol.DecodeTaskState(frame)
		if err != nil {
			s.emitEvent(id, "protocol_error", map[string]any{"code": "invalid_task_state"})
			return true
		}
		if task.retired.Load() {
			return true
		}
		version := 0
		// Persist the workflow checkpoint, not the protocol envelope. The
		// checkpoint is what a replacement Python runtime consumes on resume;
		// storing the envelope would lose nested workflow state such as the
		// plan, generation records and granted approvals.
		if err := s.store.SaveTaskState(id, state.Checkpoint); err == nil {
			if latest, ok := s.store.LatestCheckpointVersion(id); ok {
				version = latest
			}
		}
		s.emitEvent(id, "checkpoint", map[string]any{
			"state": state.State, "step": state.CurrentStep, "version": version,
		})
		if state.State == "running" {
			_, _ = s.store.TransitionTask(id, "running", "starting", "running")
		}
	case python_protocol.TypeToolResult:
		result, err := python_protocol.DecodeToolResult(frame)
		if err != nil {
			s.emitEvent(id, "protocol_error", map[string]any{"code": "invalid_tool_result"})
			return false
		}
		if err := mcpruntime.PersistToolResult(s.store, *result); err != nil {
			s.emitEvent(id, "mcp_result_persistence_error", map[string]any{"code": "tool_result_not_saved"})
			return false
		}
		s.recordMCPApprovalRequest(id, result)
		s.consumeGrantForToolResult(id, result)
		s.emitEvent(id, "mcp_tool_result", map[string]any{
			"invocation_id":   result.InvocationID,
			"server_id":       result.ServerID,
			"tool_name":       result.ToolName,
			"status":          result.Status,
			"policy_decision": result.PolicyDecision,
		})
	case python_protocol.TypeTaskEvent:
		event, err := python_protocol.DecodeTaskEvent(frame)
		if err != nil {
			return false
		}
		if event.EventType == "assistant.delta" {
			s.handleAssistantDelta(task, id, event.Payload)
			return false
		}
		s.emitEvent(id, event.EventType, json.RawMessage(event.Payload))
	case python_protocol.TypeTaskResult:
		result, err := python_protocol.DecodeTaskResult(frame)
		if err != nil {
			s.emitEvent(id, "protocol_error", map[string]any{"code": "invalid_task_result"})
			return true
		}
		if task.retired.Load() {
			return true
		}
		if len(result.Checkpoint) > 0 {
			_ = s.store.SaveTaskState(id, result.Checkpoint)
		}
		resultJSON := "{}"
		if len(result.Result) > 0 {
			resultJSON = string(result.Result)
		}
		errorText := result.FailureReason
		if result.Status == "cancelled" && errorText == "" {
			errorText = "task cancelled by supervisor request"
		}
		if result.Status == "failed" && task.stderr != nil {
			if stderrText := strings.TrimSpace(task.stderr.String()); stderrText != "" {
				fmt.Fprintln(os.Stderr, "CRANE: task runtime stderr: "+fmt.Sprint(persistence.RedactMCPValue(stderrText)))
			}
		}
		_ = task.finish(s, result.Status, resultJSON, errorText, result.Checkpoint)
		return true
	case python_protocol.TypeTaskError, python_protocol.TypeErrorResponse:
		code := "python_runtime_error"
		message := "Python runtime reported an execution error"
		if base.Type == python_protocol.TypeTaskError {
			if decoded, err := python_protocol.DecodeTaskError(frame); err == nil {
				code, message = decoded.Code, decoded.Detail
			}
		} else if decoded, err := python_protocol.DecodeErrorResponse(frame); err == nil {
			code, message = decoded.Code, decoded.ErrMessage
		}
		_ = task.finish(s, "failed", fmt.Sprintf(`{"code":%q}`, code), message, nil)
		return true
	}
	return false
}

func (r *runningTask) finish(s *Supervisor, status, result, taskError string, checkpoint []byte) error {
	var finishErr error
	r.once.Do(func() {
		// A replacement run has taken ownership. Its checkpoint must not be
		// overwritten by this retired runtime's late terminal result.
		if r.retired.Load() {
			close(r.done)
			return
		}
		// A pre-execution cancellation may already have made this task terminal.
		// Never let a late runtime result overwrite that supervisor decision.
		if record, err := s.store.GetTaskRecord(r.id); err == nil && isTerminal(record.Status) {
			close(r.done)
			return
		}
		finishErr = s.finalize(r.id, status, result, taskError, checkpoint)
		close(r.done)
	})
	return finishErr
}

func (s *Supervisor) finalize(id, status, result, taskError string, checkpoint []byte) error {
	if len(checkpoint) > 0 && json.Valid(checkpoint) {
		_ = s.store.SaveTaskState(id, checkpoint)
	}
	if err := s.store.CompleteTask(id, status, result, taskError); err != nil {
		return err
	}
	// A grant that survived to a terminal task was never needed for an
	// invocation. Consume it so it cannot authorize a later task or retry.
	grants, err := s.store.GrantedApprovalFingerprints(id)
	if err == nil {
		for _, fingerprint := range grants {
			_ = s.store.ConsumeGrantedApproval(id, fingerprint)
			s.scrubCheckpointGrant(id, fingerprint)
		}
	}
	if text := s.finalAssistantText(id, result); strings.TrimSpace(text) != "" {
		s.emitEventWithPersist(id, "assistant.snapshot", map[string]any{"text": text, "partial": false, "status": status}, true)
	}
	payload := map[string]any{"status": status}
	if status == "failed" && taskError != "" {
		payload["error"] = taskError
	}
	s.emitEvent(id, "task_finished", payload)
	return nil
}

func (s *Supervisor) finalAssistantText(taskID, result string) string {
	s.activeMu.Lock()
	task := s.active[taskID]
	s.activeMu.Unlock()
	if task != nil {
		task.assistantMu.Lock()
		text := task.assistantText.String()
		task.assistantMu.Unlock()
		if strings.TrimSpace(text) != "" {
			return text
		}
	}
	var payload map[string]any
	if err := json.Unmarshal([]byte(result), &payload); err == nil {
		if mo, _ := payload["model_output"].(string); strings.TrimSpace(mo) != "" {
			return mo
		}
	}
	return ""
}

func isTerminal(status string) bool {
	switch status {
	case "succeeded", "failed", "cancelled":
		return true
	default:
		return false
	}
}

func (s *Supervisor) recoverInterruptedTasks() error {
	records, err := s.store.ListTasksByStatus("queued", "starting", "running", "waiting_approval", "cancelling")
	if err != nil {
		return err
	}
	for _, record := range records {
		task, err := s.store.GetTask(record.ID)
		if err != nil {
			continue
		}
		input := task["input"]
		switch record.Status {
		case "queued":
			changed, err := s.store.TransitionTask(record.ID, "starting", "queued")
			if err != nil {
				s.emitEvent(record.ID, "recovery_skipped", map[string]any{"reason": "recovery_transition_failed"})
				_ = s.finalize(record.ID, "failed", `{"code":"recovery_transition_failed"}`, "Queued task could not be claimed for recovery", nil)
				continue
			}
			if !changed {
				s.emitEvent(record.ID, "recovery_skipped", map[string]any{"reason": "recovery_transition_not_won"})
				continue
			}
			s.emitEvent(record.ID, "recovery_queued", map[string]any{"status": "starting"})
			// Queued tasks can be interrupted before their first checkpoint.
			// Restore from the durable task record so the workspace survives.
			s.restoreTaskContext(record.ID, nil)
			s.enqueue(record.ID, input, nil, false)
		case "starting", "running":
			checkpoint, ok := s.store.GetLatestTaskState(record.ID)
			if !ok {
				s.emitEvent(record.ID, "recovery_skipped", map[string]any{"reason": "checkpoint_unavailable"})
				_ = s.finalize(record.ID, "failed", `{"code":"ambiguous_recovery"}`,
					"interrupted task had no checkpoint after restart", nil)
				continue
			}
			var checkpointState map[string]any
			if err := json.Unmarshal(checkpoint, &checkpointState); err == nil {
				if status, _ := checkpointState["execution_status"].(string); status == "waiting_for_approval" {
					s.emitEvent(record.ID, "recovery_approval_preserved", map[string]any{"status": "waiting_approval"})
					_ = s.store.UpdateTaskStatus(record.ID, "waiting_approval")
					s.restoreTaskContext(record.ID, checkpoint)
					continue
				}
			}
			decision, err := s.reconcileRecovery(record.ID, checkpoint)
			if err != nil {
				decision = recoveryDecision{Action: "uncertain", Reason: "reconciliation_failed"}
			}
			s.emitEvent(record.ID, "recovery_reconciled", map[string]any{
				"action": decision.Action, "reason": decision.Reason, "evidence": decision.Evidence,
			})
			if decision.resumable() {
				if decision.Action == "confirmed" {
					if err := s.store.SaveTaskState(record.ID, decision.Checkpoint); err != nil {
						s.emitEvent(record.ID, "recovery_skipped", map[string]any{"reason": "checkpoint_write_failed"})
						_ = s.finalize(record.ID, "failed", `{"code":"recovery_checkpoint_failed"}`, "Recovered checkpoint could not be persisted", nil)
						continue
					}
					checkpoint = decision.Checkpoint
				}
				changed, err := s.store.TransitionTask(record.ID, "starting", "queued", "starting", "running")
				if err != nil {
					s.emitEvent(record.ID, "recovery_skipped", map[string]any{"reason": "recovery_transition_failed"})
					_ = s.finalize(record.ID, "failed", `{"code":"recovery_transition_failed"}`, "Recovered task could not be requeued", nil)
					continue
				}
				if !changed {
					s.emitEvent(record.ID, "recovery_skipped", map[string]any{"reason": "recovery_transition_not_won", "decision": decision.Action})
					continue
				}
				s.emitEvent(record.ID, "recovery_resumed", map[string]any{
					"reason": decision.Reason, "checkpoint": true, "evidence": decision.Evidence,
				})
				s.restoreTaskContext(record.ID, checkpoint)
				s.enqueue(record.ID, input, checkpoint, true)
				continue
			}
			code, message := "ambiguous_recovery", "interrupted task was not resumed because an in-flight operation may have side effects"
			if decision.Action == "exhausted" {
				code, message = "recovery_attempt_limit", "automatic recovery attempt limit reached after restart"
			}
			s.emitEvent(record.ID, "recovery_skipped", map[string]any{"reason": decision.Reason})
			_ = s.finalize(record.ID, "failed", fmt.Sprintf(`{"code":%q}`, code), message, nil)
		case "cancelling":
			s.emitEvent(record.ID, "recovery_skipped", map[string]any{"reason": "unconfirmed_cancellation"})
			_ = s.finalize(record.ID, "failed", `{"code":"cancellation_unconfirmed"}`,
				"cancellation outcome could not be confirmed after restart", nil)
		case "waiting_approval":
			checkpoint, _ := s.store.GetLatestTaskState(record.ID)
			s.restoreTaskContext(record.ID, checkpoint)
			s.emitEvent(record.ID, "recovery_skipped", map[string]any{"reason": "approval_required"})
		}
	}
	return nil
}

func safeToResume(checkpoint []byte) bool {
	var state struct {
		State              string          `json:"state"`
		CurrentStep        string          `json:"current_step"`
		LastToolSideEffect json.RawMessage `json:"last_tool_side_effect"`
		SelectedTool       json.RawMessage `json:"selected_tool"`
		PendingOperation   json.RawMessage `json:"pending_operation"`
		Cancelled          bool            `json:"cancelled"`
	}
	if err := json.Unmarshal(checkpoint, &state); err != nil || state.Cancelled {
		return false
	}
	if hasJSONValue(state.LastToolSideEffect) || hasJSONValue(state.SelectedTool) || hasJSONValue(state.PendingOperation) {
		return false
	}
	switch {
	case state.CurrentStep == "",
		state.CurrentStep == "initialization",
		state.CurrentStep == "normalizing",
		state.CurrentStep == "planning",
		strings.HasPrefix(state.CurrentStep, "executing:"),
		strings.HasPrefix(state.CurrentStep, "recovered:"),
		state.CurrentStep == "understanding_objective",
		state.CurrentStep == "selecting_next_step",
		state.CurrentStep == "evaluating",
		state.CurrentStep == "recovering",
		state.CurrentStep == "verifying_completion",
		state.CurrentStep == "verified",
		state.CurrentStep == "queued",
		state.CurrentStep == "starting",
		state.CurrentStep == "running",
		state.CurrentStep == "completed",
		state.CurrentStep == "succeeded":
		return true
	default:
		return false
	}
}

func hasJSONValue(raw json.RawMessage) bool {
	value := strings.TrimSpace(string(raw))
	return value != "" && value != "null" && value != "{}" && value != "[]"
}

// RequestShutdown stops supervisor-owned work with bounded cleanup.
func (s *Supervisor) RequestShutdown() error {
	if s == nil {
		return nil
	}
	if s.cancel != nil {
		s.cancel()
	}
	done := make(chan struct{})
	go func() {
		s.wg.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(s.shutdownTimeout):
		return errors.New("supervisor shutdown timed out waiting for tasks")
	}
	return nil
}

// Close releases supervisor-owned persistence resources.
func (s *Supervisor) Close() error {
	if s == nil || s.store == nil {
		return nil
	}
	return s.store.Close()
}

// HealthCheck performs a basic health check of the default supervision store.
func HealthCheck() error {
	store, err := persistence.NewStore(persistence.DBPath())
	if err != nil {
		return err
	}
	defer store.Close()
	return store.HealthCheck()
}

// Version returns the current supervisor version.
func Version() string { return "0.1.0" }

// Stop marks the supervisor unavailable and cancels supervisor-owned work.
func (s *Supervisor) Stop() {
	if s == nil {
		return
	}
	s.started.Store(false)
	if err := s.RequestShutdown(); err != nil {
		fmt.Fprintln(os.Stderr, "CRANE supervisor shutdown warning:", persistence.RedactMCPValue(err.Error()))
	}
}

type boundedBuffer struct {
	mu    sync.Mutex
	buf   bytes.Buffer
	limit int
}

func (b *boundedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	remaining := b.limit - b.buf.Len()
	if remaining <= 0 {
		return len(p), nil
	}
	if len(p) > remaining {
		p = p[:remaining]
	}
	_, _ = b.buf.Write(p)
	return len(p), nil
}

func (b *boundedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}
