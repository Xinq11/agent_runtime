import {
  AppMeta,
  ApprovalTicket,
  ModelConfig,
  ModelMode,
  RuntimeStateSnapshot,
  ThreadSummary,
  WorkspaceFileSummary,
} from "../types/runtime";

const API_BASE = "/api/v1";

function identityHeaders(): Record<string, string> {
  return {};
}

function defaultHeaders(): Record<string, string> {
  return {
    "Content-Type": "application/json",
    ...identityHeaders(),
  };
}

export async function fetchModelConfig(): Promise<ModelConfig> {
  const res = await fetch(`${API_BASE}/config/model`, { headers: identityHeaders() });
  if (!res.ok) throw new Error("无法获取模型配置");
  return res.json();
}

export async function fetchAppMeta(): Promise<AppMeta> {
  const res = await fetch(`${API_BASE}/meta`, { headers: defaultHeaders() });
  if (!res.ok) throw new Error("无法获取应用元信息");
  return res.json();
}

export async function updateModelConfig(payload: {
  api_key?: string;
  base_url?: string;
  model?: string;
  mode?: ModelMode;
}): Promise<ModelConfig> {
  const res = await fetch(`${API_BASE}/config/model`, {
    method: "POST",
    headers: defaultHeaders(),
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    let msg = "更新模型配置失败";
    try {
      const data = await res.json();
      if (data?.detail) msg = String(data.detail);
    } catch {
      const text = await res.text().catch(() => "");
      if (text) msg = text;
    }
    throw new Error(msg);
  }
  return res.json();
}

export async function fetchThreads(): Promise<ThreadSummary[]> {
  const res = await fetch(`${API_BASE}/threads`, { headers: defaultHeaders() });
  if (!res.ok) return [];
  const data = await res.json();
  return data.threads || [];
}

export async function deleteThread(threadId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/threads/${encodeURIComponent(threadId)}`, {
    method: "DELETE",
    headers: defaultHeaders(),
  });
  if (!res.ok && res.status !== 404) {
    const err = await res.text();
    throw new Error(err || "删除对话失败");
  }
}

export async function fetchThreadMessages(
  threadId: string
): Promise<Array<Record<string, unknown>>> {
  const res = await fetch(`${API_BASE}/threads/${encodeURIComponent(threadId)}/messages`, {
    headers: defaultHeaders(),
  });
  if (!res.ok) return [];
  const data = await res.json();
  return data.messages || [];
}

export async function submitMessageFeedback(
  threadId: string,
  payload: {
    trace_id: string;
    rating: "up" | "down";
    reason?: string;
    msg_id?: number;
    answer_excerpt?: string;
  }
): Promise<{ ok: boolean; feedback: Record<string, unknown> }> {
  const res = await fetch(`${API_BASE}/threads/${encodeURIComponent(threadId)}/feedback`, {
    method: "POST",
    headers: defaultHeaders(),
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const err = await res.text();
    throw new Error(err || "提交反馈失败");
  }
  return res.json();
}

export async function cancelMessageFeedback(
  threadId: string,
  traceId: string
): Promise<{ ok: boolean; deleted: boolean }> {
  const res = await fetch(
    `${API_BASE}/threads/${encodeURIComponent(threadId)}/feedback/${encodeURIComponent(traceId)}`,
    {
      method: "DELETE",
      headers: defaultHeaders(),
    }
  );
  if (!res.ok) {
    const err = await res.text();
    throw new Error(err || "取消反馈失败");
  }
  return res.json();
}

export async function uploadThreadFile(
  threadId: string,
  file: File
): Promise<WorkspaceFileSummary> {
  const form = new FormData();
  form.append("file", file);
  const res = await fetch(`${API_BASE}/threads/${encodeURIComponent(threadId)}/files`, {
    method: "POST",
    headers: identityHeaders(),
    body: form,
  });
  if (!res.ok) {
    let msg = "上传附件失败";
    try {
      const data = await res.json();
      if (data?.detail) msg = String(data.detail);
    } catch {
      const text = await res.text().catch(() => "");
      if (text) msg = text;
    }
    throw new Error(msg);
  }
  const data = await res.json();
  return data.file as WorkspaceFileSummary;
}

export async function downloadThreadFile(threadId: string, path: string): Promise<void> {
  const qs = new URLSearchParams({ path });
  const res = await fetch(
    `${API_BASE}/threads/${encodeURIComponent(threadId)}/files/download?${qs.toString()}`,
    { headers: identityHeaders() }
  );
  if (!res.ok) {
    let msg = "下载文件失败";
    try {
      const data = await res.json();
      if (data?.detail) msg = String(data.detail);
    } catch {
      // ignore
    }
    throw new Error(msg);
  }
  const blob = await res.blob();
  const url = window.URL.createObjectURL(blob);
  const a = document.createElement("a");
  const filename = path.split("/").pop() || "download";
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  window.setTimeout(() => window.URL.revokeObjectURL(url), 1000);
}

export async function fetchRuntimeState(
  threadId: string,
  traceId?: string | null
): Promise<RuntimeStateSnapshot> {
  const qs = new URLSearchParams({ thread_id: threadId });
  if (traceId) qs.set("trace_id", traceId);
  const res = await fetch(`${API_BASE}/state?${qs.toString()}`, {
    headers: defaultHeaders(),
  });
  if (!res.ok) throw new Error("拉取运行状态失败");
  return res.json();
}

export async function abortChatRun(payload: {
  runId?: string | null;
  threadId?: string | null;
}): Promise<{ ok: boolean; run: Record<string, unknown> }> {
  const res = await fetch(`${API_BASE}/chat/abort`, {
    method: "POST",
    headers: defaultHeaders(),
    body: JSON.stringify({
      run_id: payload.runId || undefined,
      thread_id: payload.threadId || undefined,
    }),
  });
  if (!res.ok) {
    const err = await res.text();
    throw new Error(err || "中止请求失败");
  }
  return res.json();
}

export async function resumeApproval(payload: {
  reviewId: string;
  threadId: string;
  approved: boolean;
  reason?: string;
}): Promise<{
  status: string;
  final_answer: string;
  trace_id?: string;
  run_id?: string;
  interrupts?: ApprovalTicket[];
}> {
  const res = await fetch(`${API_BASE}/approvals/${encodeURIComponent(payload.reviewId)}/resume`, {
    method: "POST",
    headers: defaultHeaders(),
    body: JSON.stringify({
      thread_id: payload.threadId,
      approved: payload.approved,
      reason: payload.reason || (payload.approved ? "人工审核通过" : "人工审核拒绝"),
    }),
  });
  if (!res.ok) {
    const err = await res.text();
    throw new Error(err || "审批恢复失败");
  }
  return res.json();
}

type StreamListener = (event: string, data: Record<string, unknown>) => void;

class StreamHttpError extends Error {
  constructor(readonly status: number, detail: string) {
    super(detail || `请求失败 (${status})`);
  }
}

async function requireOk(res: Response) {
  if (!res.ok) throw new StreamHttpError(res.status, await res.text());
}

async function readFrames(res: Response, emit: StreamListener) {
  if (!res.body || !res.headers.get("content-type")?.includes("text/event-stream")) {
    throw new Error("服务返回了无法识别的事件流");
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) return;
      buffer += decoder.decode(value, { stream: true });
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop() || "";
      for (const frame of frames) {
        const lines = frame.split(/\r?\n/);
        const data = lines.filter(l => l.startsWith("data:")).map(l => l.slice(5)).join("\n");
        if (!data) continue;
        const msg = JSON.parse(data);
        const name = msg.type || lines.find(l => l.startsWith("event:"))?.slice(6).trim() || "message";
        emit(name, msg.payload ? { ...msg.payload, run_id: msg.run_id, seq: msg.seq } : msg);
      }
    }
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}

export async function streamApprovalResumeSSE(params: {
  reviewId: string;
  threadId: string;
  approved: boolean;
  reason?: string;
  onEvent: StreamListener;
}): Promise<void> {
  const res = await fetch(
    `${API_BASE}/approvals/${encodeURIComponent(params.reviewId)}/resume/sse`,
    {
      method: "POST",
      headers: defaultHeaders(),
      body: JSON.stringify({
        thread_id: params.threadId,
        approved: params.approved,
        reason: params.reason || (params.approved ? "人工审核通过" : "人工审核拒绝"),
      }),
    }
  );
  await requireOk(res);
  await readFrames(res, params.onEvent);
}

async function recoverFromHistory(runId: string, threadId: string, emit: StreamListener) {
  // Another worker (or a restarted server) may have no event buffer for this run.
  for (let poll = 0; poll < 120; poll++) {
    const res = await fetch(`${API_BASE}/runs/${encodeURIComponent(runId)}`, { headers: defaultHeaders() });
    await requireOk(res);
    const run = await res.json();
    emit("meta", run);
    if (run.status === "completed") {
      const messages = await fetchThreadMessages(threadId);
      const answer = messages.filter(m => m.role === "assistant" &&
        (m.metadata as Record<string, unknown> | undefined)?.trace_id === run.trace_id &&
        !(m.tool_calls as unknown[] | undefined)?.length).pop();
      if (!answer) throw new Error("未读取到该运行的最终消息");
      emit("done", { answer: answer.content, recovered: true });
      return;
    }
    if (run.status === "paused") {
      const state = await fetchRuntimeState(threadId, run.trace_id);
      const tickets = state.approvals.filter(a => a.run_id === runId && a.decision === "pending");
      if (tickets.length) {
        emit("approval_required", { interrupts: tickets });
        return;
      }
    } else if (run.status === "failed" || run.status === "cancelled") {
      emit(run.status === "failed" ? "error" : "cancelled", { error: run.error_detail || "执行失败" });
      return;
    }
    await new Promise(resolve => setTimeout(resolve, 1000));
  }
  throw new StreamHttpError(408, "等待原运行超时，可在会话历史查看结果");
}

export async function streamChatSSE(params: {
  threadId: string;
  message: string;
  onEvent: StreamListener;
}): Promise<void> {
  // getRandomValues also works on an internal HTTP origin.
  const requestId = Array.from(crypto.getRandomValues(new Uint8Array(16)),
    n => n.toString(16).padStart(2, "0")).join("");
  const body = JSON.stringify({ thread_id: params.threadId, message: params.message, request_id: requestId });
  let runId = "";
  let seq = 0;
  let terminal = false;
  let missingFrames = false;
  const emit: StreamListener = (type, data) => {
    if (typeof data.run_id === "string" && data.run_id) runId = data.run_id;
    if (typeof data.seq === "number") {
      if (data.seq <= seq) return;
      if (data.seq !== seq + 1) {
        missingFrames = true;
        throw new Error("事件缓冲已截断");
      }
      seq = data.seq;
    }
    params.onEvent(type, data);
    terminal = ["done", "approval_required", "cancelled", "error"].includes(type);
  };
  for (let attempt = 0; ; attempt++) {
    try {
      let res: Response | undefined;
      if (!runId) {
        res = await fetch(`${API_BASE}/chat/sse`, { method: "POST", headers: defaultHeaders(), body });
        await requireOk(res);
        if (res.headers.get("content-type")?.includes("application/json")) {
          const receipt = await res.json();
          if (!receipt.replayed || !receipt.run_id) throw new Error("缺少原运行回执");
          emit("meta", receipt);
          res = undefined;
        }
      }
      if (!res) {
        if (missingFrames) return await recoverFromHistory(runId, params.threadId, emit);
        res = await fetch(`${API_BASE}/runs/${encodeURIComponent(runId)}/events?after_seq=${seq}`,
          { headers: defaultHeaders() });
        if (res.status === 410) return await recoverFromHistory(runId, params.threadId, emit);
        await requireOk(res);
      }
      await readFrames(res, emit);
      if (!terminal) throw new Error("事件流提前结束");
      return;
    } catch (err) {
      if (terminal) return;
      if (attempt >= 3 || (err instanceof StreamHttpError && err.status < 500)) throw err;
      await new Promise(resolve => setTimeout(resolve, 150 * (attempt + 1)));
    }
  }
}
