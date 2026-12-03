import { ActivityBlock, ApprovalTicket, ChatTurnItem } from "../../shared/types/runtime";

function shortId(prefix: string) {
  return `${prefix}_${Math.random().toString(16).slice(2, 10)}`;
}

export function writtenFileRef(value: unknown): ActivityBlock["writtenFile"] {
  if (!value || typeof value !== "object") return undefined;
  const {path, sha256} = value as Record<string, unknown>;
  if (typeof path === "string" && typeof sha256 === "string" && /^[a-f0-9]{64}$/.test(sha256)) {
    return {path, sha256};
  }
}

/**
 * Pure reducer applying a single SSE v1 event payload to the assistant turn item.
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
          ...(phase === "done" ? { phase: "done", ok: true } : {}),
        };
      } else {
        acts.push({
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
      data.phase === "started"
        ? "started"
        : data.phase === "paused"
        ? "paused"
        : data.ok === false
        ? "error"
        : "done";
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
      if (idx >= 0 && (phase !== "started" || Boolean(toolCallId))) {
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
      const paddedContent =
        phase === "started" && it.content && !it.content.endsWith("\n\n")
          ? it.content.trimEnd() + "\n\n"
          : it.content;
      return { ...it, content: paddedContent, activities: acts };
    });
  }

  if (event === "token") {
    const chunk = String(data.text || "");
    return items.map((it) => (it.id === asstId ? { ...it, content: it.content + chunk } : it));
  }

  if (event === "done" && typeof data.answer === "string") {
    const answer = data.answer;
    return items.map((it) =>
      it.id === asstId && (data.recovered || !it.content) ? { ...it, content: answer } : it
    );
  }

  if (event === "approval_required") {
    const interrupts = (data.interrupts as ApprovalTicket[]) || [];
    if (!interrupts.length) return items;
    return items.map((it) =>
      it.id === asstId ? { ...it, approval: interrupts[0], approvalStatus: "pending" } : it
    );
  }

  if (event === "cancelled") {
    return items.map((it) =>
      it.id === asstId
        ? { ...it, content: it.content ? `${it.content}\n\n*（已中止生成）*` : "已中止生成。" }
        : it
    );
  }

  if (event === "error") {
    const errMsg = `请求出错：${String(data.error || "unknown")}`;
    return items.map((it) =>
      it.id === asstId
        ? { ...it, content: it.content ? `${it.content}\n\n*（${errMsg}）*` : errMsg }
        : it
    );
  }

  return items;
}
