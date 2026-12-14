import type { ApprovalTicket, ChatTurnItem, RuntimeStateSnapshot } from "../../shared/types/runtime";
import { restoreAssistantTurn } from "../../shared/assistantTurn";

export function restoreChatHistory(msgs: Array<Record<string, unknown>>, snap: RuntimeStateSnapshot): ChatTurnItem[] {
  const run = snap.active_run;
  const rebuilt: ChatTurnItem[] = [];
  let pendingGroup: Array<Record<string, unknown>> = [];

  const flushAssistantGroup = (group: Array<Record<string, unknown>>, ticket?: ApprovalTicket, runningTraceId?: string) => {
    const turn = restoreAssistantTurn(group, ticket, runningTraceId);
    if (!turn || !(turn.content || turn.activities.length || turn.steps.some(step => step.text.trim()))) return;
    rebuilt.push({
      ...turn,
      id: `hist_a_${turn.msgId ?? rebuilt.length}_${rebuilt.length}`,
      role: "assistant",
      traceId: turn.traceId ?? (turn.approval ? run?.trace_id : runningTraceId),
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
  const pending = run?.status === "paused"
    ? snap.approvals.find(a => a.decision === "pending" && a.run_id === run.run_id)
    : undefined;
  flushAssistantGroup(pendingGroup, pending, run?.status === "running" ? run.trace_id : undefined);
  if (run?.status === "running" && rebuilt[rebuilt.length - 1]?.traceId !== run.trace_id) {
    rebuilt.push({id: `waiting_${run.run_id}`, role: "assistant", traceId: run.trace_id,
      content: "", ts: Date.now()});
  }
  return rebuilt;
}
