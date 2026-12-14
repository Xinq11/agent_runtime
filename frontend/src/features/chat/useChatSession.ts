import { useEffect, useRef, useState } from "react";
import {
  abortChatRun,
  cancelMessageFeedback,
  createDraftThread,
  deleteThread,
  downloadThreadFile,
  fetchAppMeta,
  fetchRuntimeState,
  fetchThreadMessages,
  fetchThreads,
  waitForRun,
  streamApprovalResumeSSE,
  streamChatSSE,
  StreamHttpError,
  submitMessageFeedback,
  uploadThreadFile,
  removeThreadFile,
} from "../../shared/api/client";
import {
  AppMeta,
  ApprovalTicket,
  ChatTurnItem,
  ModelConfig,
  RuntimeStateSnapshot,
  SendChatMessage,
  ThreadSummary,
} from "../../shared/types/runtime";
import { replyText } from "../../shared/assistantTurn";
import { restoreChatHistory } from "./chatHistory";
import { applyStreamEventToItem, withPendingApproval } from "./sseReducer";

function uid(prefix: string) {
  return `${prefix}_${Math.random().toString(16).slice(2, 10)}`;
}

const threadStorageKey = "agent-runtime.selected-thread";
const draftThreadStorageKey = "agent-runtime.draft-thread";

function rememberThread(threadId: string, draft = false) {
  try {
    sessionStorage.setItem(draft ? draftThreadStorageKey : threadStorageKey, threadId);
    sessionStorage.removeItem(draft ? threadStorageKey : draftThreadStorageKey);
  } catch {
    // Browsers can disable per-tab storage.
  }
}

export function useChatSession() {
  const [threads, setThreads] = useState<ThreadSummary[]>([]);
  const [activeThreadId, setActiveThreadId] = useState<string>(() => {
    try {
      return sessionStorage.getItem(threadStorageKey) || sessionStorage.getItem(draftThreadStorageKey) || uid("th");
    } catch { return uid("th"); }
  });
  const activeThreadIdRef = useRef(activeThreadId);
  activeThreadIdRef.current = activeThreadId;
  const streamAbortRef = useRef<AbortController | null>(null);

  const cancelClientStream = () => {
    if (streamAbortRef.current) {
      streamAbortRef.current.abort();
      streamAbortRef.current = null;
    }
  };

  const [isDraftThread, setIsDraftThread] = useState(true);
  const [composerFocusNonce, setComposerFocusNonce] = useState(0);
  const [items, setItems] = useState<ChatTurnItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [activeRunId, setActiveRunId] = useState<string | null>(null);
  const selectedTrace = useRef<string | null>(null);
  const snapshotRequest = useRef(0);
  const [stateSnap, setStateSnap] = useState<RuntimeStateSnapshot | null>(null);
  const [appMeta, setAppMeta] = useState<AppMeta | null>(null);
  const [modelConfig, setModelConfig] = useState<ModelConfig>({
    mode: "qwen",
    model: "",
    base_url: "",
    has_api_key: false,
  });

  const refreshCatalog = async () => {
    const [threads, meta] = await Promise.all([
      fetchThreads().catch(() => null),
      fetchAppMeta().catch(() => null),
    ]);
    if (threads) setThreads(threads);
    if (meta) setAppMeta(meta);
    if (meta?.model_config) setModelConfig(meta.model_config);
  };

  const loadSnapshot = async (tid: string, trace: string | null, signal?: AbortSignal) => {
    const request = ++snapshotRequest.current;
    const snap = await fetchRuntimeState(tid, trace, undefined, signal);
    if (!signal?.aborted && request === snapshotRequest.current &&
        tid === activeThreadIdRef.current && trace === selectedTrace.current) {
      setStateSnap(snap);
    }
    return snap;
  };

  const refreshSnapshot = (tid: string) => loadSnapshot(tid, selectedTrace.current).catch(() => null);

  const selectTrace = (trace: string) => {
    if (selectedTrace.current === trace) return;
    selectedTrace.current = trace;
    return refreshSnapshot(activeThreadIdRef.current);
  };

  const refreshAll = async (tid: string) => {
    const [snap] = await Promise.all([refreshSnapshot(tid), refreshCatalog()]);
    return snap;
  };

  const selectThread = async (threadId: string): Promise<void> => {
    cancelClientStream();
    const ctrl = new AbortController();
    streamAbortRef.current = ctrl;
    activeThreadIdRef.current = threadId;
    rememberThread(threadId);
    setActiveThreadId(threadId);
    setIsDraftThread(false);
    setLoading(true);
    setActiveRunId(null);
    selectedTrace.current = null;
    setStateSnap(null);
    setItems([]);
    try {
      while (!ctrl.signal.aborted) {
        // Read state first so messages include any decision already reflected in it.
        const snap = await loadSnapshot(threadId, selectedTrace.current, ctrl.signal);
        const msgs = await fetchThreadMessages(threadId, ctrl.signal);
        if (ctrl.signal.aborted) return;
        const rebuilt = restoreChatHistory(msgs, snap);
        setItems(rebuilt);
        const run = snap.active_run;
        setActiveRunId(run?.run_id ?? null);
        if (run?.status !== "running") break;
        await waitForRun(run.run_id, ctrl.signal);
      }
    } catch (error) {
      if (!ctrl.signal.aborted) {
        setItems(prev => [...prev, {id: uid("notice"), role: "assistant",
          content: "", error: error instanceof Error ? error.message : "加载会话失败", ts: Date.now()}]);
      }
    } finally {
      if (!ctrl.signal.aborted) setLoading(false);
    }
  };

  useEffect(() => {
    void refreshCatalog();
    let previous: string | null = null;
    try { previous = sessionStorage.getItem(threadStorageKey); } catch { /* storage disabled */ }
    if (previous) void selectThread(previous);
    else rememberThread(activeThreadIdRef.current, true);
    return cancelClientStream;
  }, []);

  const newThread = () => {
    cancelClientStream();
    const nextId = uid("th");
    rememberThread(nextId, true);
    activeThreadIdRef.current = nextId;
    setActiveThreadId(nextId);
    setIsDraftThread(true);
    setLoading(false);
    setActiveRunId(null);
    setItems([]);
    selectedTrace.current = null;
    setStateSnap(null);
    setComposerFocusNonce((n) => n + 1);
  };

  const removeThread = async (threadId: string) => {
    if (activeThreadIdRef.current === threadId) {
      cancelClientStream();
    }
    await deleteThread(threadId);
    try {
      sessionStorage.removeItem(`ar:attachment-draft:${threadId}`);
      sessionStorage.removeItem(`ar:attachment-draft:${threadId}:files`);
      sessionStorage.removeItem(`ar:attachment-draft:${threadId}:pending`);
    } catch { /* Storage is optional. */ }
    setThreads((prev) => prev.filter((t) => t.thread_id !== threadId));
    if (activeThreadIdRef.current === threadId) newThread();
  };

  const sendMessage: SendChatMessage = async (text, attachmentHashes, onSettled, requestId) => {
    const targetThreadId = activeThreadId;
    const wasDraft = isDraftThread;
    rememberThread(targetThreadId);
    setIsDraftThread(false);

    if (wasDraft) {
      const optimisticTitle = text.trim().replace(/\s+/g, " ").slice(0, 36) || "新对话";
      setThreads((prev) =>
        prev.some((t) => t.thread_id === targetThreadId)
          ? prev
          : [
              {
                thread_id: targetThreadId,
                title: optimisticTitle,
                created_at: new Date().toISOString(),
                message_count: 1,
              },
              ...prev,
            ]
      );
    }

    const asstId = uid("a");
    const userId = uid("u");
    setItems((prev) => [
      ...prev,
      { id: userId, role: "user", content: text, attachmentHashes, ts: Date.now() },
      { id: asstId, role: "assistant", content: "", activities: [], ts: Date.now() },
    ]);
    setLoading(true);
    cancelClientStream();
    const ctrl = new AbortController();
    streamAbortRef.current = ctrl;
    let turnTraceId: string | null = null;
    let pausedOnApproval = false;
    let attachmentRejected = false;
    let saved = false;
    let rejected = false;

    try {
      await streamChatSSE({
        threadId: targetThreadId,
        requestId,
        message: text,
        attachmentHashes,
        signal: ctrl.signal,
        onEvent: (event, data) => {
          if (ctrl.signal.aborted || activeThreadIdRef.current !== targetThreadId) return;
          if (!saved && (["message_saved", "done", "approval_required"].includes(event) ||
                         (event === "meta" && data.message_saved === true))) {
            saved = true;
            onSettled?.("saved");
          }
          if (event === "meta") {
            if (typeof data.run_id === "string" && data.run_id) setActiveRunId(data.run_id);
            if (typeof data.trace_id === "string" && data.trace_id !== turnTraceId) {
              turnTraceId = data.trace_id;
              selectTrace(data.trace_id);
            }
          }
          if (event === "error" && data.error_code === "attachment_version_unavailable") attachmentRejected = true;
          if (!saved && (event === "error" || event === "cancelled")) {
            rejected = true;
            onSettled?.("rejected");
          }
          if (event === "approval_required") {
            pausedOnApproval = true;
          }
          setItems((prev) => applyStreamEventToItem(prev, asstId, event, data));
        },
      });
    } catch (err) {
      if (!ctrl.signal.aborted && activeThreadIdRef.current === targetThreadId) {
        rejected = !saved;
        setItems(prev => applyStreamEventToItem(prev, asstId, "connection_error", {
          error: err instanceof Error ? err.message : String(err),
        }));
      }
    } finally {
      if (!ctrl.signal.aborted && activeThreadIdRef.current === targetThreadId) {
        if (!saved) setItems(prev => prev.filter(item => item.id !== userId));
        setLoading(false);
        if (!pausedOnApproval) setActiveRunId(null);
        await refreshAll(targetThreadId);
      } else {
        const ths = await fetchThreads().catch(() => null);
        if (ths) setThreads(ths);
      }
    }
    if (attachmentRejected) return "attachment_expired";
    if (rejected) return "rejected";
  };

  const abortRun = async (runId?: string) => {
    try {
      await abortChatRun({ runId: runId || activeRunId, threadId: activeThreadId });
      if (runId && activeThreadIdRef.current === activeThreadId) await selectThread(activeThreadId);
    } catch {
      // ignore if already finished
    }
  };

  const decideApproval = async (
    itemId: string,
    ticket: ApprovalTicket,
    approved: boolean,
    reason?: string
  ) => {
    cancelClientStream();
    const ctrl = new AbortController();
    streamAbortRef.current = ctrl;
    setItems((prev) =>
      prev.map((it) => (it.id === itemId ? { ...it, error: undefined, approvalStatus: "submitting" } : it))
    );
    setLoading(true);
    if (ticket.run_id) setActiveRunId(ticket.run_id);
    let nextInterrupted = false;
    let resumedTraceId: string | null = null;
    let decisionConfirmed = false;
    const submittedReason = reason || (approved ? "人工审核通过" : "人工审核拒绝");

    try {
      await streamApprovalResumeSSE({
        reviewId: ticket.review_id,
        runId: ticket.run_id,
        threadId: ticket.thread_id,
        approved,
        reason,
        signal: ctrl.signal,
        onEvent: (event, data) => {
          if (ctrl.signal.aborted || activeThreadIdRef.current !== ticket.thread_id) return;
          if (typeof data.trace_id === "string" && data.trace_id && data.trace_id !== resumedTraceId) {
            resumedTraceId = data.trace_id;
            selectTrace(data.trace_id);
          }
          if (!decisionConfirmed && !["error", "cancelled", "approval_required"].includes(event) && data.status !== "paused") {
            decisionConfirmed = true;
            setItems((prev) =>
              prev.map((it) =>
                it.id === itemId && it.approval?.review_id === ticket.review_id
                  ? {
                      ...it,
                      approval: {
                        ...it.approval,
                        decision: approved ? "approved" : "rejected",
                        reason: submittedReason,
                      },
                      approvalStatus: undefined,
                    }
                  : it
              )
            );
          }
          if (event === "approval_required") {
            nextInterrupted = true;
          }
          setItems((prev) => applyStreamEventToItem(prev, itemId, event, data));
        },
      });
    } catch (err) {
      if (ctrl.signal.aborted || activeThreadIdRef.current !== ticket.thread_id) return;
      if (err instanceof StreamHttpError && err.status === 410) {
        // The server cancelled the run and recorded the expired tool calls.
        await selectThread(ticket.thread_id);
        return;
      }
      setItems(prev => applyStreamEventToItem(prev, itemId, "connection_error", {
        error: err instanceof Error ? err.message : "审批恢复失败",
      }));
    }
    if (ctrl.signal.aborted) return;
    const snap = await refreshAll(ticket.thread_id);
    if (ctrl.signal.aborted || activeThreadIdRef.current !== ticket.thread_id) return;
    if (!nextInterrupted) {
      const receipt = snap?.approvals.find(a => a.review_id === ticket.review_id);
      setItems(prev => prev.map(it => {
        if (it.id !== itemId) return it;
        if (receipt?.decision === "pending") return withPendingApproval(it, receipt);
        return { ...it, approval: receipt ?? ticket, approvalStatus: receipt ? undefined : "unknown" };
      }));
    }
    setLoading(false);
    setActiveRunId(snap?.active_run?.run_id ?? (nextInterrupted ? ticket.run_id ?? null : null));
  };

  const setFeedback = async (
    itemId: string,
    rating: "up" | "down",
    opts?: { reason?: string; keepActive?: boolean }
  ): Promise<"up" | "down" | null> => {
    const target = items.find((it) => it.id === itemId);
    if (!target || !target.traceId) return null;
    const tid = activeThreadIdRef.current;
    const shouldSave = Boolean(opts?.keepActive) || target.feedbackRating !== rating;
    if (shouldSave) {
      const reason =
        rating === "down"
          ? opts?.reason !== undefined
            ? opts.reason
            : target.feedbackReason || ""
          : "";
      await submitMessageFeedback(tid, {
        trace_id: target.traceId,
        rating,
        reason,
        msg_id: target.msgId,
        answer_excerpt: replyText(target).slice(0, 400),
      });
      setItems((prev) =>
        prev.map((it) =>
          it.id === itemId
            ? { ...it, feedbackRating: rating, feedbackReason: reason.trim() }
            : it
        )
      );
      return rating;
    }
    await cancelMessageFeedback(tid, target.traceId);
    setItems((prev) =>
      prev.map((it) =>
        it.id === itemId ? { ...it, feedbackRating: undefined, feedbackReason: "" } : it
      )
    );
    return null;
  };

  const uploadAttachment = async (file: File, firstInBatch: boolean) => {
    // A multi-file selection keeps the callback from its original composer.
    const tid = activeThreadId;
    if (isDraftThread && firstInBatch) await createDraftThread(tid);
    const uploaded = await uploadThreadFile(tid, file);
    if (activeThreadIdRef.current === tid) {
      rememberThread(tid);
      setIsDraftThread(false);
      await refreshAll(tid);
    }
    return uploaded;
  };

  const downloadFile = async (path: string, sha256?: string) => {
    await downloadThreadFile(activeThreadIdRef.current, path, sha256);
  };

  const activeThreadTitle = isDraftThread
    ? "新对话"
    : threads.find((t) => t.thread_id === activeThreadId)?.title || "新对话";

  return {
    threads,
    activeThreadId,
    activeThreadTitle,
    isDraftThread,
    composerFocusNonce,
    items,
    loading,
    stateSnap,
    modelConfig,
    appMeta,
    selectTrace,
    refreshInspector: () => isDraftThread ? Promise.resolve(null) : refreshSnapshot(activeThreadId),
    selectThread,
    newThread,
    removeThread,
    sendMessage,
    abortRun,
    decideApproval,
    setFeedback,
    uploadAttachment,
    removeAttachment: (path: string, sha256: string) => removeThreadFile(activeThreadId, path, sha256),
    downloadFile,
  };
}
