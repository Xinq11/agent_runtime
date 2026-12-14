import type { ActivityBlock, ApprovalTicket, AssistantStep, ChatTurnItem } from "./types/runtime";

export function answerText(value: unknown): string {
  return typeof value === "string" && value.trim() ? value : "";
}

type ReplyPart = AssistantStep | ActivityBlock;

/** Preserve the same text key and position when a draft becomes a saved step. */
export function replyTimeline(item: ChatTurnItem): ReplyPart[] {
  const parts: ReplyPart[] = [];
  const cards = new Map<number, ActivityBlock[]>();
  for (const card of item.activities ?? []) {
    const step = card.step ?? 0;
    if (!cards.has(step)) cards.set(step, []);
    cards.get(step)!.push(card);
  }
  const steps = item.steps ?? [];
  parts.push(...(cards.get(0) ?? []));
  for (const step of steps) {
    if (step.text.trim()) parts.push(step);
    parts.push(...(cards.get(step.step) ?? []));
  }
  const text = answerText(item.content) || answerText(item.draft?.text);
  if (text) parts.push({step: item.draft?.step ?? (steps[steps.length - 1]?.step ?? 0) + 1, text});
  return parts;
}

export function replyText(item: ChatTurnItem): string {
  return replyTimeline(item).flatMap(part => "text" in part ? [part.text.trimEnd()] : []).join("\n\n");
}

export function waitingForModel(item: ChatTurnItem): boolean {
  if (item.content || item.draft?.text.trim() || item.error || item.approval?.decision === "pending") return false;
  const cards = item.activities ?? [];
  const last = item.steps?.[item.steps.length - 1];
  const batch = last ? cards.filter(card => card.step === last.step) : cards;
  return (!last || batch.length > 0) && batch.every(card =>
    card.phase === "done" || card.phase === "error" || card.phase === "skipped");
}

export function toolDisplay(rawName: unknown, isSubagent: boolean): Pick<ActivityBlock, "kind" | "name"> {
  const name = String(rawName || "tool");
  return isSubagent ? {kind: "subagent", name: name.replace(/^call_/, "")} : {kind: "tool", name};
}

/** A planned call may still be queued. Only a started event confirms execution. */
export function plannedTools(step: number, calls: unknown, subagentIds?: ReadonlySet<string>): Array<ActivityBlock & {toolCallId: string}> {
  if (!Array.isArray(calls)) return [];
  return calls.flatMap(call => {
    if (typeof call?.id !== "string" || !call.id) return [];
    return [{
      step, id: `tool_${step}_${call.id}`, toolCallId: call.id,
      ...toolDisplay(call.name, subagentIds ? subagentIds.has(call.id) : call.is_subagent === true),
      phase: "waiting", args: call.args,
    }];
  });
}

export function writtenFileRef(value: unknown): ActivityBlock["writtenFile"] {
  if (!value || typeof value !== "object") return undefined;
  const {path, sha256} = value as Record<string, unknown>;
  if (typeof path === "string" && typeof sha256 === "string" && /^[a-f0-9]{64}$/.test(sha256)) {
    return {path, sha256};
  }
}

/** Shared by a full thread load and recovery of a single interrupted run. */
export function restoreAssistantTurn(
  group: Record<string, unknown>[], ticket?: ApprovalTicket, runningTraceId?: string,
) {
  const activities: ActivityBlock[] = [];
  const steps: AssistantStep[] = [];
  let primaryMsg: Record<string, unknown> | undefined;
  let traceId: string | undefined;
  let feedbackRating: "up" | "down" | undefined;
  let feedbackReason: string | undefined;
  let content = "";
  const callId = ticket?.summary?.tool_call_id;

  for (const [index, am] of group.entries()) {
    if (am.role !== "assistant") continue;
    primaryMsg = am;
    const meta = am.metadata as {trace_id?: string; model_step?: number; subagent_calls?: unknown} | undefined;
    traceId = meta?.trace_id || traceId;
    const feedback = am.feedback as {rating?: string; reason?: string} | undefined;
    if (feedback?.rating === "up" || feedback?.rating === "down") {
      feedbackRating = feedback.rating;
      feedbackReason = feedback.reason;
    }
    const text = typeof am.content === "string" ? am.content : "";
    if (!Array.isArray(am.tool_calls) || !am.tool_calls.length) {
      content = answerText(text);
      continue;
    }
    const step = meta?.model_step ?? steps.length + 1;
    steps.push({step, text});
    // Match receipts within this assistant message only.
    const toolResultsById = new Map<string, Record<string, unknown>>();
    for (let i = index + 1; i < group.length && group[i].role === "tool"; i++) {
      toolResultsById.set(String(group[i].tool_call_id), group[i]);
    }
    const subagentIds = new Set<string>(Array.isArray(meta?.subagent_calls) ? meta.subagent_calls : []);
    const batch = plannedTools(step, am.tool_calls, subagentIds);
    const running = runningTraceId && (!traceId || traceId === runningTraceId);
    const paused = batch.some(card => card.toolCallId === callId && !toolResultsById.has(card.toolCallId));
    for (const card of batch) {
      const toolEntry = toolResultsById.get(card.toolCallId);
      if (!toolEntry) {
        if (running || paused) activities.push(card);
        continue;
      }
      const receipt = toolEntry.metadata as Record<string, unknown> | undefined;
      const rawResult = String(toolEntry.content || "");
      const isError = receipt?.ok === false || rawResult.startsWith("[cancelled]");
      activities.push({
        ...card,
        phase: receipt?.skipped ? "skipped" : isError ? "error" : "done",
        ok: !isError,
        detail: receipt?.cancelled && rawResult.startsWith("[cancelled]")
          ? rawResult.slice("[cancelled]".length).trim() : undefined,
        refId: typeof receipt?.ref_id === "string" ? receipt.ref_id : undefined,
        truncated: !!receipt?.truncated,
        writtenFile: writtenFileRef(receipt?.written_file),
        preview: rawResult ? rawResult.slice(0, 320) : undefined,
      });
    }
  }

  // A persisted result wins if the run resumed between reading state and messages.
  const target = activities.find(card => card.toolCallId === callId);
  if (target && target.phase !== "waiting") ticket = undefined;
  if (ticket) {
    const args = ticket.summary?.args;
    const params = args && typeof args === "object" ? args as Record<string, unknown> : undefined;
    if (target) {
      target.phase = "paused";
      target.args = params ?? target.args;
    } else {
      activities.push({
        step: steps[steps.length - 1]?.step, id: `paused_${ticket.review_id}`,
        toolCallId: typeof callId === "string" ? callId : undefined,
        kind: "tool", name: ticket.tool_name, phase: "paused", args: params,
      });
    }
  }
  if (!primaryMsg && !ticket) return;

  return {
    content, steps, activities, traceId,
    msgId: typeof primaryMsg?.msg_id === "number" ? primaryMsg.msg_id : undefined,
    approval: ticket,
    approvalStatus: ticket ? "pending" as const : undefined,
    feedbackRating, feedbackReason,
  };
}

export type SavedTurn = NonNullable<ReturnType<typeof restoreAssistantTurn>>;
