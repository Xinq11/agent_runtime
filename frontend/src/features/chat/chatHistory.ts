import type { ActivityBlock, ApprovalTicket, ChatTurnItem, RuntimeStateSnapshot } from "../../shared/types/runtime";
import { writtenFileRef } from "./sseReducer";

export function restoreChatHistory(msgs: Array<Record<string, unknown>>, snap: RuntimeStateSnapshot): ChatTurnItem[] {
  const rebuilt: ChatTurnItem[] = [];
  let pendingGroup: Array<Record<string, unknown>> = [];

  const flushAssistantGroup = (group: Array<Record<string, unknown>>, ticket?: ApprovalTicket) => {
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
        const tcId = tc.id;
        if (typeof tcId !== "string" || !tcId) continue;
        const rawName = String(tc.name || "tool");
        const isSubagent = rawName.startsWith("call_");
        const normalizedName = isSubagent ? rawName.slice(5) : rawName;
        const toolEntry = toolResultsById.get(tcId);
        if (!toolEntry) continue;
        const meta = toolEntry.metadata as Record<string, unknown> | undefined;
        const rawResult = String(toolEntry.content || "");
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
          detail: meta?.cancelled && rawResult.startsWith("[cancelled]")
            ? rawResult.slice("[cancelled]".length).trim() : undefined,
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

    // A persisted result wins if the run resumed between reading state and messages.
    const callId = ticket?.summary.tool_call_id;
    if (ticket && activities.some(a => a.toolCallId === callId)) ticket = undefined;
    if (ticket) {
      activities.push({
        id: `paused_${ticket.review_id}`,
        toolCallId: typeof callId === "string" ? callId : undefined,
        kind: "tool",
        name: ticket.tool_name,
        phase: "paused",
        args: ticket.summary.args && typeof ticket.summary.args === "object"
          ? ticket.summary.args as Record<string, unknown> : undefined,
      });
    }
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
      traceId: traceId ?? (ticket ? snap.active_run?.trace_id : undefined),
      approval: ticket,
      approvalStatus: ticket ? "pending" : undefined,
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
  const run = snap.active_run;
  const pending = run?.status === "paused"
    ? snap.approvals.find(a => a.decision === "pending" && a.run_id === run.run_id)
    : undefined;
  flushAssistantGroup(pendingGroup, pending);
  return rebuilt;
}
