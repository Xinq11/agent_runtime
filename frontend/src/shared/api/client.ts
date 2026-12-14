import { restoreAssistantTurn } from "../assistantTurn";
import {
  AppMeta,
  ApprovalTicket,
  RuntimeStateSnapshot,
  ThreadSummary,
  WorkspaceFileSummary,
} from "../types/runtime";

const API_BASE = "/api/v1";
const JSON_HEADERS: Record<string, string> = { "Content-Type": "application/json" };

export async function fetchAppMeta(): Promise<AppMeta> {
  const res = await fetch(`${API_BASE}/meta`, { headers: JSON_HEADERS });
  if (!res.ok) throw new Error("无法获取应用元信息");
  return res.json();
}

export async function fetchThreads(): Promise<ThreadSummary[]> {
  const res = await fetch(`${API_BASE}/threads`, { headers: JSON_HEADERS });
  if (!res.ok) return [];
  const data = await res.json();
  return data.threads || [];
}

export async function deleteThread(threadId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/threads/${encodeURIComponent(threadId)}`, {
    method: "DELETE",
    headers: JSON_HEADERS,
  });
  if (!res.ok && res.status !== 404) {
    const err = await res.text();
    throw new Error(err || "删除对话失败");
  }
}

export async function fetchThreadMessages(
  threadId: string,
  signal?: AbortSignal
): Promise<Array<Record<string, unknown>>> {
  const res = await fetch(`${API_BASE}/threads/${encodeURIComponent(threadId)}/messages`, {
    headers: JSON_HEADERS,
    signal,
  });
  await requireOk(res);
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
    headers: JSON_HEADERS,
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
      headers: JSON_HEADERS,
    }
  );
  if (!res.ok) {
    const err = await res.text();
    throw new Error(err || "取消反馈失败");
  }
  return res.json();
}

export async function createDraftThread(threadId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/threads`, {
    method: "POST", headers: JSON_HEADERS, body: JSON.stringify({thread_id: threadId}),
  });
  await requireOk(res);
}

export async function uploadThreadFile(
  threadId: string,
  file: File
): Promise<WorkspaceFileSummary> {
  const form = new FormData();
  form.append("file", file);
  const res = await fetch(`${API_BASE}/threads/${encodeURIComponent(threadId)}/files`, {
    method: "POST",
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

export async function downloadThreadFile(threadId: string, path: string, sha256?: string): Promise<void> {
  const qs = new URLSearchParams({ path });
  if (sha256) qs.set("sha256", sha256);
  const res = await fetch(
    `${API_BASE}/threads/${encodeURIComponent(threadId)}/files/download?${qs.toString()}`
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
  traceId?: string | null,
  requestId?: string,
  signal?: AbortSignal
): Promise<RuntimeStateSnapshot> {
  const qs = new URLSearchParams({ thread_id: threadId });
  if (traceId) qs.set("trace_id", traceId);
  if (requestId) qs.set("request_id", requestId);
  const res = await fetch(`${API_BASE}/state?${qs.toString()}`, {
    headers: JSON_HEADERS, signal,
  });
  await requireOk(res);
  return res.json();
}

export async function abortChatRun(payload: {
  runId?: string | null;
  threadId?: string | null;
}): Promise<{ ok: boolean; run: Record<string, unknown> }> {
  const res = await fetch(`${API_BASE}/chat/abort`, {
    method: "POST",
    headers: JSON_HEADERS,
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

type StreamListener = (event: string, data: Record<string, unknown>) => void;

export class StreamHttpError extends Error {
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
        const data = lines
          .filter((l) => l.startsWith("data:"))
          .map((l) => l.slice(5))
          .join("\n");
        if (!data) continue;
        const msg = JSON.parse(data);
        const name =
          msg.type || lines.find((l) => l.startsWith("event:"))?.slice(6).trim() || "message";
        emit(name, msg.payload ? { ...msg.payload, run_id: msg.run_id, seq: msg.seq } : msg);
      }
    }
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}

type RunStatus = {
  status: string;
  trace_id: string;
  message_saved: boolean;
  error_detail?: string;
  error_code?: string;
};

/** Stop polling once the caller has consumed a consistent terminal state. */
export async function waitForRun(
  runId: string, signal?: AbortSignal,
  onStatus: (run: RunStatus) => Promise<boolean> | boolean = run => run.status !== "running",
) {
  let failedPolls = 0;
  let missingTickets = 0;
  while (!signal?.aborted) {
    try {
      const res = await fetch(`${API_BASE}/runs/${encodeURIComponent(runId)}`, {
        headers: JSON_HEADERS, signal,
      });
      await requireOk(res);
      const run = await res.json();
      if (signal?.aborted) return;
      if (await onStatus(run)) return;
      if (run.status === "paused") {
        if (++missingTickets >= 3) throw new Error("运行已暂停，但未查到待处理的审批或澄清，请刷新会话");
      } else {
        missingTickets = 0;
      }
      failedPolls = 0;
    } catch (error) {
      if (signal?.aborted) return;
      const transient = error instanceof TypeError || (error instanceof StreamHttpError && error.status >= 500);
      if (!transient || ++failedPolls >= 10) throw error;
    }
    await new Promise(resolve => setTimeout(resolve, 1000));
  }
}

export async function recoverFromHistory(
  runId: string, threadId: string, emit: StreamListener, signal?: AbortSignal
) {
  await waitForRun(runId, signal, async run => {
    emit("meta", run);
    if (run.status === "running") return false;
    let ticket: ApprovalTicket | undefined;
    if (run.status === "paused") {
      const state = await fetchRuntimeState(threadId, run.trace_id, undefined, signal);
      ticket = state.approvals.find(a => a.run_id === runId && a.decision === "pending");
      if (!ticket) return false;
    }
    let messages: Record<string, unknown>[] = [];
    if (run.trace_id && (run.message_saved || run.status === "completed")) {
      try {
        const history = await fetchThreadMessages(threadId, signal);
        messages = history.filter(m => (m.metadata as {trace_id?: string})?.trace_id === run.trace_id);
      } catch (error) {
        // A missing history must not hide a pending ticket or terminal error.
        if (run.status === "completed" && !signal?.aborted) throw error;
      }
    }
    if (signal?.aborted) return true;
    const turn = restoreAssistantTurn(messages, ticket);
    if (ticket) {
      if (!turn?.approval) return false; // Already decided during the history read.
      emit("approval_required", { interrupts: [ticket], turn });
    } else if (run.status === "completed") {
      if (!turn) throw new Error("未读取到该运行的最终消息");
      emit("done", { answer: turn.content, turn });
    } else {
      emit(run.status === "cancelled" ? "cancelled" : "error", {
        turn, error: run.error_detail || "执行失败", error_code: run.error_code,
      });
    }
    return true;
  });
}

async function consumeSSE(params: {
  url: string;
  runId?: string;
  requestId?: string;
  body: string;
  threadId: string;
  onEvent: StreamListener;
  signal?: AbortSignal;
}): Promise<void> {
  let runId = params.runId || "";
  let terminal = false;
  const emit: StreamListener = (type, data) => {
    if (typeof data.run_id === "string" && data.run_id) runId = data.run_id;
    terminal = ["done", "approval_required", "cancelled", "error"].includes(type);
    params.onEvent(type, data);
  };
  try {
    const response = await fetch(params.url, {
      method: "POST", headers: JSON_HEADERS, body: params.body, signal: params.signal,
    });
    if (response.status === 409 && params.requestId && response.headers.has("Location")) {
      const state = await fetchRuntimeState(params.threadId, null, params.requestId, params.signal);
      if (state.requested_run_id) {
        return recoverFromHistory(state.requested_run_id, params.threadId, emit, params.signal);
      }
    }
    await requireOk(response);
    await readFrames(response, emit);
    if (terminal || params.signal?.aborted) return;
  } catch (error) {
    if (params.signal?.aborted || terminal) return;
    if (error instanceof StreamHttpError && error.status < 500) throw error;
  }
  if (!runId && params.requestId) {
    // The POST may already have committed on another worker when the first frame is lost.
    for (let attempt = 0; attempt < 8 && !runId; attempt++) {
      if (params.signal?.aborted) return;
      try {
        const state = await fetchRuntimeState(params.threadId, null, params.requestId, params.signal);
        runId = state.requested_run_id || "";
      } catch (error) {
        if (params.signal?.aborted) return;
        if (error instanceof StreamHttpError && error.status < 500 && error.status !== 404) throw error;
      }
      if (!runId && attempt < 7) await new Promise(resolve => setTimeout(resolve, 500));
    }
  }
  if (!runId) throw new Error("连接已断开，暂未查到本次请求的运行记录");
  await recoverFromHistory(runId, params.threadId, emit, params.signal);
}

export function newChatRequestId(): string {
  // getRandomValues also works on an internal HTTP origin.
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) => n.toString(16).padStart(2, "0")).join("");
}

export async function streamChatSSE(params: {
  threadId: string;
  requestId?: string;
  message: string;
  attachmentHashes?: Record<string, string>;
  onEvent: StreamListener;
  signal?: AbortSignal;
}): Promise<void> {
  const requestId = params.requestId ?? newChatRequestId();
  return consumeSSE({
    url: `${API_BASE}/chat/sse`,
    requestId,
    body: JSON.stringify({
      thread_id: params.threadId,
      message: params.message,
      attachment_hashes: params.attachmentHashes,
      request_id: requestId,
    }),
    threadId: params.threadId,
    onEvent: params.onEvent,
    signal: params.signal,
  });
}

export async function streamApprovalResumeSSE(params: {
  reviewId: string;
  runId?: string;
  threadId: string;
  approved: boolean;
  reason?: string;
  onEvent: StreamListener;
  signal?: AbortSignal;
}): Promise<void> {
  return consumeSSE({
    runId: params.runId,
    url: `${API_BASE}/approvals/${encodeURIComponent(params.reviewId)}/resume/sse`,
    body: JSON.stringify({
      thread_id: params.threadId,
      approved: params.approved,
      reason: params.reason || (params.approved ? "人工审核通过" : "人工审核拒绝"),
    }),
    threadId: params.threadId,
    onEvent: params.onEvent,
    signal: params.signal,
  });
}

export async function removeThreadFile(threadId: string, path: string, draftSha256: string): Promise<void> {
  const query = new URLSearchParams({ path, draft_sha256: draftSha256 });
  const res = await fetch(`${API_BASE}/threads/${encodeURIComponent(threadId)}/files?${query}`, {
    method: "DELETE",
  });
  if (!res.ok && res.status !== 404) throw new Error("删除附件失败");
}
