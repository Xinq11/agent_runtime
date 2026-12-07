import React, { useState } from "react";
import { Check, HelpCircle, Send, ShieldAlert, X } from "lucide-react";
import { MarkdownContent } from "../../shared/components/MarkdownContent";
import { ApprovalTicket, ChatTurnItem } from "../../shared/types/runtime";

interface ApprovalCardProps {
  itemId: string;
  ticket: ApprovalTicket;
  status?: ChatTurnItem["approvalStatus"];
  onAbort?: () => void;
  onDecision: (itemId: string, ticket: ApprovalTicket, approved: boolean, reason?: string) => void;
}

export const ApprovalCard: React.FC<ApprovalCardProps> = ({
  itemId,
  ticket,
  status,
  onDecision,
  onAbort,
}) => {
  const [customReply, setCustomReply] = useState("");
  const summary = (ticket.summary || {}) as Record<string, unknown>;
  const isClarification = ticket.tool_name === "ask_user" || summary.kind === "clarification";
  const question = typeof summary.question === "string" ? summary.question : "";
  const rawOptions = Array.isArray(summary.options)
    ? summary.options.filter((v): v is string => typeof v === "string" && v.trim().length > 0)
    : [];
  // Strip redundant "Other / 自定义" options emitted by models since the card already provides an input box.
  const concreteOptions = rawOptions.filter(
    (opt) => !/^(其他|其它|自定义|other\b)/i.test(opt.trim()) && !/请直接(描述|输入|说明|填写)/.test(opt)
  );
  const options = concreteOptions.length > 0 ? concreteOptions : rawOptions;
  const submitting = status === "submitting";

  const submitCustom = () => {
    const trimmed = customReply.trim();
    if (!trimmed || submitting) return;
    onDecision(itemId, ticket, true, trimmed);
  };

  if (isClarification) {
    return (
      <div
        className="rounded-xl border p-4 space-y-3"
        style={{ background: "var(--accent-soft)", borderColor: "var(--accent-border)" }}
      >
        <div className="flex items-start justify-between gap-2">
          <div className="flex items-center gap-2 font-semibold text-[13.5px]">
            <HelpCircle size={16} style={{ color: "var(--accent)" }} />
            <span>需要你的确认</span>
          </div>
          <span
            className="font-mono text-[11px] px-2 py-0.5 rounded"
            style={{ background: "var(--surface)", color: "var(--ink-secondary)" }}
          >
            ask_user
          </span>
        </div>

        {question && (
          <div className="text-[13.5px] leading-relaxed" style={{ color: "var(--ink)" }}>
            <MarkdownContent content={question} />
          </div>
        )}

        {ticket.decision === "approved" ? (
          <div className="inline-flex items-center gap-1.5 text-[12.5px] font-semibold" style={{ color: "var(--ok)" }}>
            <Check size={14} />
            <span>已回复：{ticket.reason || "已确认"}</span>
          </div>
        ) : ticket.decision === "rejected" ? (
          <div className="inline-flex items-center gap-1.5 text-[12.5px] font-semibold" style={{ color: "var(--danger)" }}>
            <X size={14} />
            <span>已跳过澄清</span>
          </div>
        ) : status === "unknown" ? (
          <span className="text-[12.5px]" style={{ color: "var(--ink-secondary)" }}>
            回复结果待确认，请刷新会话
          </span>
        ) : (
          <div className="space-y-2.5">
            {options.length > 0 && (
              <div className="flex flex-wrap gap-2">
                {options.map((opt) => (
                  <button
                    key={opt}
                    type="button"
                    disabled={submitting}
                    onClick={() => onDecision(itemId, ticket, true, opt)}
                    className="interactive-btn px-3 py-1.5 rounded-lg border text-[12.5px] font-medium"
                    style={{
                      background: "var(--surface)",
                      borderColor: "var(--border-strong)",
                      color: "var(--ink)",
                    }}
                  >
                    {opt}
                  </button>
                ))}
              </div>
            )}

            <div className="flex items-center gap-2">
              <input
                type="text"
                value={customReply}
                disabled={submitting}
                onChange={(e) => setCustomReply(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.nativeEvent.isComposing) {
                    e.preventDefault();
                    submitCustom();
                  }
                }}
                placeholder={options.length > 0 ? "或输入自定义回复..." : "请输入你的回复..."}
                className="flex-1 min-w-0 px-3 py-1.5 rounded-lg border text-[12.5px] outline-none"
                style={{
                  background: "var(--surface)",
                  borderColor: "var(--border-strong)",
                  color: "var(--ink)",
                }}
              />
              <button
                type="button"
                disabled={submitting || !customReply.trim()}
                onClick={submitCustom}
                className="interactive-btn inline-flex items-center gap-1 px-3 py-1.5 rounded-lg text-[12.5px] font-medium text-white disabled:opacity-45"
                style={{ background: "var(--accent)" }}
              >
                <Send size={13} />
                {submitting ? "提交中..." : "发送"}
              </button>
              <button
                type="button"
                disabled={submitting}
                onClick={onAbort}
                className="text-[12px] px-2 py-1.5 rounded-lg"
                style={{ color: "var(--ink-muted)" }}
              >
                取消
              </button>
            </div>
          </div>
        )}
      </div>
    );
  }

  return (
    <div
      className="rounded-xl border p-4 space-y-3"
      style={{ background: "var(--warn-soft)", borderColor: "var(--warn)" }}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="flex items-center gap-2 font-semibold text-[13.5px]">
          <ShieldAlert size={16} style={{ color: "var(--warn)" }} />
          <span>高危写操作审批</span>
        </div>
        <span
          className="font-mono text-[11px] px-2 py-0.5 rounded"
          style={{ background: "var(--surface)", color: "var(--ink-secondary)" }}
        >
          {ticket.tool_name}
        </span>
      </div>

      <pre
        className="rounded-lg p-3 font-mono text-[11.8px] overflow-x-auto"
        style={{ background: "var(--code-bg)", color: "var(--code-ink)" }}
      >
        {JSON.stringify(ticket.summary, null, 2)}
      </pre>

      <div className="flex items-center justify-between gap-3 flex-wrap">
        <span className="font-mono text-[11px]" style={{ color: "var(--ink-muted)" }}>
          review_id: {ticket.review_id}
        </span>

        {ticket.decision === "approved" ? (
          <span className="inline-flex items-center gap-1 text-[12.5px] font-semibold" style={{ color: "var(--ok)" }}>
            <Check size={14} /> {ticket.consumed_at != null ? "已同意并消费审批票据" : "已同意，票据未消费"}
          </span>
        ) : ticket.decision === "rejected" ? (
          <span
            className="inline-flex items-center gap-1 text-[12.5px] font-semibold"
            style={{ color: "var(--danger)" }}
          >
            <X size={14} /> 已拒绝执行
          </span>
        ) : status === "unknown" ? (
          <span>审批结果待确认，请刷新会话</span>
        ) : (
          <div className="flex items-center gap-2">
            <button disabled={submitting} onClick={onAbort}>取消任务</button>
            <button
              disabled={submitting}
              onClick={() => onDecision(itemId, ticket, false)}
              className="interactive-btn inline-flex items-center gap-1 px-3 py-1.5 rounded-lg border text-[12.5px] font-medium"
              style={{ background: "var(--surface)", borderColor: "var(--border-strong)", color: "var(--danger)" }}
            >
              <X size={13} /> 拒绝
            </button>
            <button
              disabled={submitting}
              onClick={() => onDecision(itemId, ticket, true)}
              className="interactive-btn inline-flex items-center gap-1 px-3.5 py-1.5 rounded-lg text-[12.5px] font-medium text-white"
              style={{ background: "var(--ok)" }}
            >
              <Check size={13} />
              {submitting ? "恢复线程中..." : "同意并恢复执行"}
            </button>
          </div>
        )}
      </div>
    </div>
  );
};
