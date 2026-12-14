import { answerText, plannedTools, writtenFileRef, type SavedTurn } from "../../shared/assistantTurn";
import { ActivityBlock, ApprovalTicket, ChatTurnItem } from "../../shared/types/runtime";

function shortId(prefix: string) {
  return `${prefix}_${Math.random().toString(16).slice(2, 10)}`;
}

function unkeyedApprovalCard(cards: ActivityBlock[], name: string, step?: number) {
  const matches = cards.filter(card => !card.toolCallId && card.name === name &&
    card.kind === "tool" && (step === undefined || card.step === step) &&
    (card.phase === "paused" || card.phase === "unconfirmed" || card.phase === "started"));
  return matches.length === 1 ? matches[0] : undefined;
}

export function withPendingApproval(item: ChatTurnItem, ticket: ApprovalTicket): ChatTurnItem {
  const callId = ticket.summary?.tool_call_id;
  const cards = item.activities ?? [];
  const target = callId ? cards.find(card => card.toolCallId === callId)
    : unkeyedApprovalCard(cards, ticket.tool_name, item.steps?.[item.steps.length - 1]?.step);
  const activities = cards.map(card =>
    card === target && ["waiting", "started", "unconfirmed"].includes(card.phase)
      ? { ...card, phase: "paused" as const }
      : card
  );
  return { ...item, activities, approval: ticket, approvalStatus: "pending" };
}

/**
 * Pure reducer applying a single SSE event payload to the assistant turn item.
 */
export function applyStreamEventToItem(
  items: ChatTurnItem[],
  asstId: string,
  event: string,
  data: Record<string, unknown>
): ChatTurnItem[] {
  if (event === "meta") {
    const traceId = typeof data.trace_id === "string" ? data.trace_id : undefined;
    if (!traceId) return items;
    return items.map((it) => (it.id === asstId ? { ...it, traceId } : it));
  }

  if (event === "subagent_status") {
    const role = String(data.role || "subagent");
    const toolCallId =
      typeof data.tool_call_id === "string" ? data.tool_call_id || undefined : undefined;
    const phase = data.phase === "done" ? "done" : "started";
    const detail =
      phase === "started"
        ? String(data.goal || "独立窗口调研中")
        : `完成 (${data.chars ?? 0} 字)`;
    return items.map((it) => {
      if (it.id !== asstId) return it;
      const acts = [...(it.activities || [])];
      const idx = acts.findIndex((a) =>
        toolCallId
          ? a.toolCallId === toolCallId
          : a.kind === "subagent" && a.name === role && a.phase === "started"
      );
      if (idx >= 0) {
        acts[idx] = {
          ...acts[idx],
          kind: "subagent",
          name: role,
          detail,
          phase, ok: phase === "done" ? true : undefined,
        };
      } else {
        acts.push({
          step: it.steps?.[it.steps.length - 1]?.step,
          id: toolCallId ? `sub_${toolCallId}` : shortId("sub"),
          toolCallId,
          kind: "subagent",
          name: role,
          phase,
          ok: true,
          detail,
        });
      }
      return { ...it, activities: acts };
    });
  }

  if (event === "tool_status") {
    const rawName = String(data.tool || "tool");
    const isSubagent = Boolean(data.is_subagent) || rawName.startsWith("call_");
    const name = isSubagent && rawName.startsWith("call_") ? rawName.slice(5) : rawName;
    const kind: ActivityBlock["kind"] = isSubagent ? "subagent" : "tool";
    const toolCallId =
      typeof data.tool_call_id === "string" ? data.tool_call_id || undefined : undefined;
    const phase: ActivityBlock["phase"] =
      data.phase === "started" || data.phase === "paused" || data.phase === "skipped"
        ? data.phase
        : data.status === "cancelled" ? "unconfirmed"
        : data.ok === false || data.status === "error" ? "error" : "done";
    return items.map((it) => {
      if (it.id !== asstId) return it;
      const acts = [...(it.activities || [])];
      const idx = acts.findIndex((a) =>
        toolCallId
          ? a.toolCallId === toolCallId
          : !a.toolCallId &&
            a.kind === kind &&
            a.name === name &&
            (a.phase === "started" || a.phase === "paused")
      );
      const block: ActivityBlock = {
        step: acts[idx]?.step ?? it.steps?.[it.steps.length - 1]?.step,
        id: shortId("act"),
        kind,
        toolCallId,
        name,
        phase,
        args: (data.args as Record<string, unknown>) || undefined,
        ok: typeof data.ok === "boolean" ? data.ok : undefined,
        truncated: Boolean(data.truncated),
        refId: data.ref_id ? String(data.ref_id) : undefined,
        writtenFile: writtenFileRef(data.written_file),
        ossKey: data.oss_key ? String(data.oss_key) : undefined,
        preview: data.preview ? String(data.preview) : undefined,
      };
      if (idx >= 0 && (phase !== "started" || toolCallId || acts[idx].phase === "paused")) {
        const prev = acts[idx];
        acts[idx] = {
          ...prev,
          ...block,
          id: prev.id,
          detail: block.detail ?? prev.detail,
          args: block.args ?? prev.args,
        };
      } else {
        acts.push(block);
      }
      return { ...it, activities: acts };
    });
  }

  if (event === "token" || event === "step_saved") {
    return items.map(it => {
      if (it.id !== asstId) return it;
      const lastStep = it.steps?.[it.steps.length - 1]?.step ?? 0;
      const step = Number(data.model_step ?? it.draft?.step ?? lastStep + 1);
      const text = String(data.text ?? "");
      if (step <= lastStep || (it.draft && step < it.draft.step)) return it;
      if (event === "token") {
        const previous = it.draft?.step === step ? it.draft.text : "";
        return { ...it, draft: {step, text: previous + text}, error: undefined };
      }
      const planned = plannedTools(step, data.tool_calls);
      return {
        ...it, steps: [...(it.steps ?? []), {step, text}], draft: undefined,
        activities: [...(it.activities ?? []), ...planned],
      };
    });
  }

  if (!["done", "approval_required", "cancelled", "error", "connection_error"].includes(event)) return items;
  const ticket = (data.interrupts as ApprovalTicket[] | undefined)?.[0];
  const turn = data.turn as SavedTurn | undefined;
  return items.map(it => {
    if (it.id !== asstId) return it;
    const next = turn ? mergeSavedTurn(it, turn) : it;
    if (event === "approval_required") {
      if (!ticket) return next;
      return withPendingApproval({ ...next, error: undefined }, ticket);
    }
    // A missing receipt cannot tell us whether a side effect was committed.
    const activities = next.activities?.map(card =>
      card.phase === "waiting" || card.phase === "started" || card.phase === "paused"
        ? { ...card, phase: "unconfirmed" as const, ok: undefined }
        : card
    );
    const approval = event !== "connection_error" && next.approval?.decision === "pending"
      ? undefined : next.approval;
    const settled: ChatTurnItem = {
      ...next, approval, activities,
      approvalStatus: approval?.decision === "pending" ? "unknown" : undefined,
    };
    if (event === "done") {
      return { ...settled, content: answerText(data.answer), draft: undefined, error: undefined };
    }
    const error = event === "cancelled" ? "已中止生成" : `请求出错：${String(data.error || "unknown")}`;
    return { ...settled, error };
  });
}

function mergeSavedTurn(it: ChatTurnItem, saved: SavedTurn): ChatTurnItem {
  const steps = new Map(it.steps?.map(s => [s.step, s]));
  for (const step of saved.steps) steps.set(step.step, step);
  const activities = new Map(it.activities?.map(a => [a.toolCallId || a.id, a]));
  for (const card of saved.activities) {
    const fallback = !card.toolCallId && card.phase === "paused"
      ? unkeyedApprovalCard(it.activities ?? [], card.name, card.step) : undefined;
    const key = card.toolCallId || fallback?.id || card.id;
    const live = activities.get(key);
    activities.set(key, live ? {...card, step: card.step ?? live.step, id: live.id, detail: card.detail ?? live.detail} : card);
  }
  const ordered = [...steps.values()].sort((a, b) => a.step - b.step);
  const lastStep = ordered[ordered.length - 1]?.step ?? 0;
  return {
    ...it,
    content: saved.content || it.content,
    msgId: saved.msgId ?? it.msgId,
    traceId: saved.traceId ?? it.traceId,
    steps: ordered,
    activities: [...activities.values()],
    draft: it.draft && it.draft.step > lastStep && !saved.content ? it.draft : undefined,
  };
}
