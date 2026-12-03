import { useCallback, useEffect, useRef, useState } from "react";
import {
  abortChatRun,
  cancelMessageFeedback,
  deleteThread,
  downloadThreadFile,
  fetchAppMeta,
  fetchRuntimeState,
  fetchThreadMessages,
  fetchThreads,
  recoverFromHistory,
  streamApprovalResumeSSE,
  streamChatSSE,
  submitMessageFeedback,
  uploadThreadFile,
  removeThreadFile,
} from "../../shared/api/client";
import {
  ActivityBlock,
  AppMeta,
  ApprovalTicket,
  ChatTurnItem,
  ModelConfig,
  RuntimeStateSnapshot,
  SendChatMessage,
  ThreadSummary,
} from "../../shared/types/runtime";
import { applyStreamEventToItem, writtenFileRef } from "./sseReducer";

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
  const [selectedTraceId, setSelectedTraceId] = useState<string | null>(null);
  const [stateSnap, setStateSnap] = useState<RuntimeStateSnapshot | null>(null);
  const [appMeta, setAppMeta] = useState<AppMeta | null>(null);
  const [modelConfig, setModelConfig] = useState<ModelConfig>({
    mode: "qwen",
    model: "",
    base_url: "",
    has_api_key: false,
  });

  const refreshAll = useCallback(
    async (tid = activeThreadId, trId = selectedTraceId, draft = isDraftThread) => {
    try {
      const [ths, meta] = await Promise.all([
        fetchThreads(),
        fetchAppMeta().catch(() => null),
      ]);
      if (meta?.model_config) setModelConfig(meta.model_config);
      setThreads(ths);
      if (meta) setAppMeta(meta);
      if (!draft) {
        const snap = await fetchRuntimeState(tid, trId);
        if (activeThreadIdRef.current === tid) setStateSnap(snap);
        return snap;
      } else {
        if (activeThreadIdRef.current === tid) setStateSnap(null);
        return null;
      }
    } catch {
      // Backend may still be booting
      return null;
    }
    },
    [activeThreadId, isDraftThread, selectedTraceId]
  );

  useEffect(() => {
    refreshAll();
  }, [refreshAll]);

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
    setSelectedTraceId(null);
    setStateSnap(null);
    setItems([]);
    try {
      const snap = await fetchRuntimeState(threadId, null, undefined, ctrl.signal);
      const msgs = await fetchThreadMessages(threadId);
      if (ctrl.signal.aborted) return;

      const rebuilt: ChatTurnItem[] = [];
      let pendingGroup: Array<Record<string, unknown>> = [];

      const flushAssistantGroup = (group: Array<Record<string, unknown>>) => {
        if (group.length === 0) return;
        const activities: ActivityBlock[] = [];
        const assistantMsgs = group.filter((m) => m.role === "assistant");
        // A tool call ID is scoped to its assistant message.
        for (const [index, am] of group.entries()) {
          if (am.role !== "assistant") continue;
          const toolResultsById = new Map<string, Record<string, unknown>>();
          for (let i = index + 1; i < group.length && group[i].role === "tool"; i++) {
            toolResultsById.set(String(group[i].tool_call_id), group[i]);
          }
          const calls = Array.isArray(am.tool_calls)
            ? (am.tool_calls as Array<Record<string, unknown>>)
            : [];
          for (const tc of calls) {
            const tcId = String(tc.id || uid("tc"));
            const rawName = String(tc.name || "tool");
            const isSubagent = rawName.startsWith("call_");
            const normalizedName = isSubagent ? rawName.slice(5) : rawName;
            const toolEntry = toolResultsById.get(tcId);
            const meta = toolEntry?.metadata as Record<string, unknown> | undefined;
            const rawResult = String(toolEntry?.content || "");
            const isError = meta?.ok === false || rawResult.startsWith("[cancelled]");
            activities.push({
              id: `hist_act_${tcId}`,
              toolCallId: tcId,
              kind: isSubagent ? "subagent" : "tool",
              name: normalizedName,
              phase: isError ? "error" : "done",
              args:
                tc.args && typeof tc.args === "object"
                  ? (tc.args as Record<string, unknown>)
                  : undefined,
              ok: !isError,
              writtenFile: writtenFileRef(meta?.written_file),
              preview: rawResult ? rawResult.slice(0, 320) : undefined,
            });
          }
        }

        const stepTexts = assistantMsgs
          .map((m) => String(m.content || "").trim())
          .filter(Boolean);
        const primaryMsg = assistantMsgs[assistantMsgs.length - 1];
        const content = stepTexts.join("\n\n");

        if (!content && activities.length === 0) return;

        let traceId: string | undefined;
        let feedbackRating: "up" | "down" | undefined;
        let feedbackReason: string | undefined;
        for (let i = assistantMsgs.length - 1; i >= 0; i -= 1) {
          const am = assistantMsgs[i];
          const meta =
            am.metadata && typeof am.metadata === "object"
              ? (am.metadata as Record<string, unknown>)
              : null;
          if (!traceId && meta && typeof meta.trace_id === "string" && meta.trace_id) {
            traceId = meta.trace_id;
          }
          const fb =
            am.feedback && typeof am.feedback === "object"
              ? (am.feedback as Record<string, unknown>)
              : null;
          if (!feedbackRating && fb && (fb.rating === "up" || fb.rating === "down")) {
            feedbackRating = fb.rating as "up" | "down";
            feedbackReason = typeof fb.reason === "string" ? fb.reason : undefined;
          }
        }

        const primaryId = primaryMsg?.msg_id ?? rebuilt.length;
        rebuilt.push({
          id: `hist_a_${primaryId}_${rebuilt.length}`,
          role: "assistant",
          content,
          activities: activities.length > 0 ? activities : undefined,
          msgId: typeof primaryMsg?.msg_id === "number" ? primaryMsg.msg_id : undefined,
          traceId,
          feedbackRating,
          feedbackReason,
          ts: Date.now() + rebuilt.length,
        });
      };

      for (const m of msgs) {
        if (m.role === "user") {
          flushAssistantGroup(pendingGroup);
          pendingGroup = [];
          rebuilt.push({
            id: `hist_u_${m.msg_id ?? rebuilt.length}`,
            role: "user",
            requestId: (m.metadata as {request_id?: string} | undefined)?.request_id,
            attachmentHashes: (m.metadata as {attachment_hashes?: Record<string, string>} | undefined)?.attachment_hashes,
            content: String(m.content || ""),
            msgId: typeof m.msg_id === "number" ? m.msg_id : undefined,
            ts: Date.now() + rebuilt.length,
          });
        } else if (m.role === "assistant" || m.role === "tool") {
          pendingGroup.push(m);
        }
      }
      flushAssistantGroup(pendingGroup);

      // Restore pending high-risk ApprovalCard if the thread is currently paused awaiting approval
      if (snap && snap.active_run?.status === "paused") {
        const pausedRunId = snap.active_run.run_id;
        const pendingTicket = snap.approvals.find(
          (a) => a.decision === "pending" && (!a.run_id || a.run_id === pausedRunId)
        );
        if (pendingTicket) {
          setActiveRunId(pausedRunId);
          const lastItem = rebuilt[rebuilt.length - 1];
          const pausedBlock: ActivityBlock = {
            id: `paused_${pendingTicket.review_id}`,
            kind: "tool",
            name: pendingTicket.tool_name,
            phase: "paused",
            args:
              pendingTicket.summary &&
              typeof pendingTicket.summary.args === "object" &&
              pendingTicket.summary.args !== null
                ? (pendingTicket.summary.args as Record<string, unknown>)
                : undefined,
          };
          if (lastItem && lastItem.role === "assistant") {
            const acts = [...(lastItem.activities || [])];
            if (!acts.some((a) => a.name === pendingTicket.tool_name && a.phase === "paused")) {
              acts.push(pausedBlock);
            }
            rebuilt[rebuilt.length - 1] = {
              ...lastItem,
              activities: acts,
              approval: pendingTicket,
              approvalStatus: "pending",
              traceId: lastItem.traceId || snap.active_run.trace_id,
            };
          } else {
            rebuilt.push({
              id: `hist_a_paused_${pendingTicket.review_id}`,
              role: "assistant",
              content: "",
              activities: [pausedBlock],
              approval: pendingTicket,
              approvalStatus: "pending",
              traceId: snap.active_run.trace_id,
              ts: Date.now() + rebuilt.length,
            });
          }
        }
      }

      setItems(rebuilt);
      setStateSnap(snap);
      if (snap.active_run?.status === "running") {
        setActiveRunId(snap.active_run.run_id);
        await recoverFromHistory(snap.active_run.run_id, threadId, () => {}, ctrl.signal);
        if (!ctrl.signal.aborted) await selectThread(threadId);
      }
    } catch (error) {
      if (!ctrl.signal.aborted) {
        setItems(prev => [...prev, {id: uid("notice"), role: "assistant",
          content: error instanceof Error ? error.message : "加载会话失败", ts: Date.now()}]);
      }
    } finally {
      if (!ctrl.signal.aborted) setLoading(false);
    }
  };

  useEffect(() => {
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
    setSelectedTraceId(null);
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

  const sendMessage: SendChatMessage = async (text, attachmentHashes, onSaved, requestId) => {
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
            onSaved?.();
          }
          if (event === "meta") {
            if (typeof data.run_id === "string" && data.run_id) setActiveRunId(data.run_id);
            if (typeof data.trace_id === "string") {
              turnTraceId = data.trace_id;
              setSelectedTraceId(data.trace_id);
            }
          }
          if (event === "error" && data.error_code === "attachment_version_unavailable") attachmentRejected = true;
          if (!saved && (event === "error" || event === "cancelled")) rejected = true;
          if (event === "approval_required") {
            pausedOnApproval = true;
          }
          setItems((prev) => applyStreamEventToItem(prev, asstId, event, data));
        },
      });
    } catch (err) {
      if (!ctrl.signal.aborted && activeThreadIdRef.current === targetThreadId) {
        const msg = `发送失败：${err instanceof Error ? err.message : String(err)}`;
        setItems((prev) => prev.map((it) => (it.id === asstId ? { ...it, content: msg } : it)));
      }
    } finally {
      if (!ctrl.signal.aborted && activeThreadIdRef.current === targetThreadId) {
        if (!saved) setItems(prev => prev.filter(item => item.id !== userId));
        setLoading(false);
        if (!pausedOnApproval) setActiveRunId(null);
        await refreshAll(targetThreadId, turnTraceId, false);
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

  const decideApproval = async (itemId: string, ticket: ApprovalTicket, approved: boolean) => {
    cancelClientStream();
    const ctrl = new AbortController();
    streamAbortRef.current = ctrl;
    setItems((prev) =>
      prev.map((it) => (it.id === itemId ? { ...it, approvalStatus: "submitting" } : it))
    );
    setLoading(true);
    if (ticket.run_id) setActiveRunId(ticket.run_id);
    let nextInterrupted = false;
    let failedEvent = false;
    let resumedTraceId: string | null = selectedTraceId;

    try {
      await streamApprovalResumeSSE({
        reviewId: ticket.review_id,
        runId: ticket.run_id,
        threadId: ticket.thread_id,
        approved,
        signal: ctrl.signal,
        onEvent: (event, data) => {
          if (ctrl.signal.aborted || activeThreadIdRef.current !== ticket.thread_id) return;
          if (typeof data.trace_id === "string" && data.trace_id) {
            resumedTraceId = data.trace_id;
            setSelectedTraceId(data.trace_id);
          }
          if (event === "approval_required") {
            nextInterrupted = true;
          } else if (event === "error") {
            failedEvent = true;
          }
          setItems((prev) => applyStreamEventToItem(prev, itemId, event, data));
        },
      });
      const latestSnap = await refreshAll(ticket.thread_id, resumedTraceId, false);
      if (!ctrl.signal.aborted && activeThreadIdRef.current === ticket.thread_id && !nextInterrupted) {
        const stillPendingOnServer = Boolean(
          failedEvent &&
            latestSnap?.active_run?.status === "paused" &&
            latestSnap.approvals.some(
              (a) => a.review_id === ticket.review_id && a.decision === "pending"
            )
        );
        setItems((prev) =>
          prev.map((it) =>
            it.id === itemId
              ? {
                  ...it,
                  approvalStatus: stillPendingOnServer
                    ? "pending"
                    : approved
                    ? "approved"
                    : "rejected",
                }
              : it
          )
        );
      }
    } catch (err) {
      if (!ctrl.signal.aborted && activeThreadIdRef.current === ticket.thread_id) {
        setItems((prev) =>
          prev.map((it) =>
            it.id === itemId
              ? {
                  ...it,
                  approvalStatus: "pending",
                  content: `审批恢复失败：${err instanceof Error ? err.message : String(err)}`,
                }
              : it
          )
        );
      }
    } finally {
      if (!ctrl.signal.aborted && activeThreadIdRef.current === ticket.thread_id) {
        setLoading(false);
        if (!nextInterrupted) setActiveRunId(null);
      }
    }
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
        answer_excerpt: target.content.slice(0, 400),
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

  const uploadAttachment = async (file: File) => {
    const tid = activeThreadIdRef.current;
    const uploaded = await uploadThreadFile(tid, file);
    if (activeThreadIdRef.current === tid) {
      rememberThread(tid);
      setIsDraftThread(false);
      await refreshAll(tid, selectedTraceId, false);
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
    selectedTraceId,
    stateSnap,
    modelConfig,
    appMeta,
    setSelectedTraceId,
    refreshAll,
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
