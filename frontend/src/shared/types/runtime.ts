export interface ModelConfig {
  mode: string;
  model: string;
  base_url: string;
  has_api_key: boolean;
}

export interface ThreadSummary {
  thread_id: string;
  title: string;
  created_at?: string;
  message_count?: number;
}

export interface ApprovalTicket {
  review_id: string;
  thread_id: string;
  actor_id: string;
  run_id?: string;
  op_key: string;
  tool_name: string;
  args_hash: string;
  summary?: Record<string, unknown>;
  expires_at: number;
  decision: "pending" | "approved" | "rejected";
  approver_id?: string | null;
  reason?: string;
  consumed_at?: number | null;
}

export interface ActivityBlock {
  step?: number;
  id: string;
  toolCallId?: string;
  kind: "subagent" | "tool";
  name: string;
  phase: "waiting" | "started" | "paused" | "skipped" | "unconfirmed" | "done" | "error";
  detail?: string;
  args?: Record<string, unknown>;
  ok?: boolean;
  truncated?: boolean;
  refId?: string;
  ossKey?: string;
  writtenFile?: { path: string; sha256: string };
  preview?: string;
}

export interface AssistantStep {
  step: number;
  text: string;
}

export interface ChatTurnItem {
  requestId?: string;
  id: string;
  role: "user" | "assistant" | "system";
  /** User text or the accepted final answer. Partial output is kept separately. */
  content: string;
  steps?: AssistantStep[];
  draft?: AssistantStep;
  error?: string;
  activities?: ActivityBlock[];
  approval?: ApprovalTicket;
  approvalStatus?: "pending" | "unknown" | "submitting";
  traceId?: string;
  msgId?: number;
  attachmentHashes?: Record<string, string>;
  feedbackRating?: "up" | "down";
  feedbackReason?: string;
  ts: number;
}

export interface SpanRecord {
  trace_id: string;
  span_id: string;
  parent_span_id?: string | null;
  service_name: string;
  operation_name: string;
  start_ms: number;
  duration_ms: number;
  status: string;
  attributes: Record<string, unknown>;
}

interface QuickPromptSpec {
  title: string;
  hint: string;
  prompt: string;
}

export interface AppMeta {
  model_config?: ModelConfig | null;
  app_name: string;
  subtitle: string;
  plugin_name: string;
  welcome_title: string;
  welcome_description: string;
  quick_prompts: QuickPromptSpec[];
  tools?: Array<{
    name: string;
    description: string;
    risk_level: string;
    is_subagent: boolean;
  }>;
}

export interface WorkspaceFileSummary {
  sha256: string;
  logical_path: string;
  version: number;
  size_bytes: number;
  content_type?: string;
  extracted_chars?: number;
  updated_by?: string;
  expires_at?: string | null;
  expired?: boolean;
}

export type SendChatMessage = (
  text: string, attachmentHashes?: Record<string, string>, onSettled?: (status: "saved" | "rejected") => void, requestId?: string
) => Promise<"attachment_expired" | "rejected" | void>;

interface ContextBudgetSnapshot {
  max_window_tokens: number;
  max_input_tokens: number;
  fixed_tokens: number;
  history_budget: number;
  compact_trigger_tokens: number;
  compact_trigger_ratio: number;
  summary_tokens: number;
  active_tokens: number;
  history_used_tokens: number;
  total_prompt_tokens_est: number;
}

export interface RuntimeStateSnapshot {
  thread_id?: string;
  trace_id: string | null;
  recent_traces: string[];
  spans: SpanRecord[];
  summary: {
    covered_up_to_msg_id: number;
    text: string;
  };
  context_budget?: ContextBudgetSnapshot;
  requested_run_id?: string | null;
  active_run?: {
    run_id: string;
    thread_id: string;
    trace_id: string;
    status: string;
  } | null;
  approvals: ApprovalTicket[];
  workspace_files?: WorkspaceFileSummary[];
  events: Array<Record<string, unknown>>;
}
