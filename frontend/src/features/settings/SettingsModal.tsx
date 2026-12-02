import React, { useEffect, useState } from "react";
import { KeyRound, X } from "lucide-react";
import { ModelConfig, ModelMode } from "../../shared/types/runtime";

const PROVIDER_PRESETS: Record<
  ModelMode,
  { label: string; baseUrl: string; defaultModel: string; models: string[] }
> = {
  deepseek: {
    label: "DeepSeek",
    baseUrl: "https://api.deepseek.com/v1",
    defaultModel: "deepseek-chat",
    models: ["deepseek-chat", "deepseek-reasoner"],
  },
  openai: {
    label: "OpenAI",
    baseUrl: "https://api.openai.com/v1",
    defaultModel: "gpt-4o",
    models: ["gpt-4o", "gpt-4o-mini", "gpt-4.1", "gpt-4.1-mini"],
  },
  qwen: {
    label: "Qwen (DashScope)",
    baseUrl: "https://dashscope.aliyuncs.com/compatible-mode/v1",
    defaultModel: "qwen-plus",
    models: ["qwen-plus", "qwen-max", "qwen-turbo"],
  },
  compatible: {
    label: "OpenAI 兼容网关",
    baseUrl: "https://api.deepseek.com/v1",
    defaultModel: "deepseek-chat",
    models: ["deepseek-chat", "gpt-4o", "qwen-plus"],
  },
};

interface SettingsModalProps {
  open: boolean;
  config: ModelConfig;
  onClose: () => void;
  onSave: (payload: {
    api_key?: string;
    base_url: string;
    model: string;
    mode: ModelMode;
  }) => Promise<void>;
}

export const SettingsModal: React.FC<SettingsModalProps> = ({
  open,
  config,
  onClose,
  onSave,
}) => {
  const [mode, setMode] = useState<ModelMode>(config.mode || "deepseek");
  const [apiKey, setApiKey] = useState("");
  const [baseUrl, setBaseUrl] = useState(
    config.base_url || PROVIDER_PRESETS.deepseek.baseUrl
  );
  const [model, setModel] = useState(config.model || "deepseek-chat");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (open) {
      const initialMode = (config.mode || "deepseek") as ModelMode;
      setMode(initialMode);
      setBaseUrl(
        config.base_url || PROVIDER_PRESETS[initialMode]?.baseUrl || "https://api.deepseek.com/v1"
      );
      setModel(config.model || PROVIDER_PRESETS[initialMode]?.defaultModel || "deepseek-chat");
      setApiKey("");
      setError("");
    }
  }, [open, config.mode, config.base_url, config.model]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  const handleModeChange = (nextMode: ModelMode) => {
    setMode(nextMode);
    const preset = PROVIDER_PRESETS[nextMode];
    if (preset) {
      setBaseUrl(preset.baseUrl);
      setModel(preset.defaultModel);
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const hostChanged = baseUrl.trim() !== config.base_url;
    if ((!config.has_api_key || hostChanged) && !apiKey.trim()) {
      setError("请填写对应的 API Key 后再保存");
      return;
    }
    if (!model.trim()) {
      setError("模型名称不能为空");
      return;
    }
    setSaving(true);
    setError("");
    try {
      await onSave({
        mode,
        base_url: baseUrl.trim(),
        model: model.trim(),
        ...(apiKey.trim() ? { api_key: apiKey.trim() } : {}),
      });
      setApiKey("");
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存失败");
    } finally {
      setSaving(false);
    }
  };

  const presetModels = PROVIDER_PRESETS[mode]?.models || [];

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4"
      style={{ background: "rgba(15, 14, 13, 0.55)" }}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        className="w-full max-w-md rounded-xl border p-5 shadow-xl"
        style={{ background: "var(--surface)", borderColor: "var(--border-strong)" }}
      >
        <div className="flex items-center justify-between mb-4">
          <div className="flex items-center gap-2">
            <KeyRound size={16} style={{ color: "var(--accent)" }} />
            <h2 className="text-[15px] font-semibold">模型服务与密钥热配置</h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭弹窗"
            className="p-1 rounded-md"
            style={{ color: "var(--ink-muted)" }}
          >
            <X size={16} />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="space-y-3.5 text-[13px]">
          <div
            className="flex items-center justify-between px-3 py-2 rounded-lg border text-[12px]"
            style={{
              background: config.has_api_key ? "var(--ok-soft)" : "var(--warn-soft)",
              borderColor: "var(--border)",
              color: config.has_api_key ? "var(--ok)" : "var(--warn)",
            }}
          >
            <span className="font-medium">
              {config.has_api_key ? `已接入 (${config.mode})` : "尚未配置模型 API Key"}
            </span>
            <span className="font-mono text-[11px]">{config.model}</span>
          </div>

          <div>
            <label className="block text-[12px] font-medium mb-1.5" style={{ color: "var(--ink-secondary)" }}>
              模型提供方
            </label>
            <div className="grid grid-cols-4 gap-1.5">
              {(Object.keys(PROVIDER_PRESETS) as ModelMode[]).map((m) => {
                const active = mode === m;
                return (
                  <button
                    key={m}
                    type="button"
                    onClick={() => handleModeChange(m)}
                    className="px-2 py-1.5 rounded-lg border text-[11.5px] font-medium truncate transition-colors"
                    style={{
                      background: active ? "var(--accent-soft)" : "var(--bg)",
                      borderColor: active ? "var(--accent)" : "var(--border-strong)",
                      color: active ? "var(--accent)" : "var(--ink-secondary)",
                    }}
                  >
                    {PROVIDER_PRESETS[m].label}
                  </button>
                );
              })}
            </div>
          </div>

          <div>
            <label className="block text-[12px] font-medium mb-1.5" style={{ color: "var(--ink-secondary)" }}>
              API Key {config.has_api_key && baseUrl.trim() === config.base_url ? "（后端已存在 Key，留空则沿用）" : ""}
            </label>
            <input
              type="password"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              placeholder="sk-..."
              className="w-full h-[38px] px-3 rounded-lg border font-mono text-[12.5px] outline-none"
              style={{
                background: "var(--bg)",
                borderColor: "var(--border-strong)",
                color: "var(--ink)",
              }}
            />
          </div>

          <div>
            <label className="block text-[12px] font-medium mb-1.5" style={{ color: "var(--ink-secondary)" }}>
              模型名称（可直接输入或点击快捷预设）
            </label>
            <input
              type="text"
              value={model}
              onChange={(e) => setModel(e.target.value)}
              placeholder="如 deepseek-chat / gpt-4o / qwen-plus"
              className="w-full h-[38px] px-3 rounded-lg border font-mono text-[12.5px] outline-none"
              style={{
                background: "var(--bg)",
                borderColor: "var(--border-strong)",
                color: "var(--ink)",
              }}
            />
            {presetModels.length > 0 && (
              <div className="flex flex-wrap gap-1.5 mt-1.5">
                {presetModels.map((pm) => (
                  <button
                    key={pm}
                    type="button"
                    onClick={() => setModel(pm)}
                    className="px-2 py-0.5 rounded border font-mono text-[11px]"
                    style={{
                      background: model === pm ? "var(--accent-soft)" : "var(--bg)",
                      borderColor: model === pm ? "var(--accent)" : "var(--border)",
                      color: model === pm ? "var(--accent)" : "var(--ink-muted)",
                    }}
                  >
                    {pm}
                  </button>
                ))}
              </div>
            )}
          </div>

          <div>
            <label className="block text-[12px] font-medium mb-1.5" style={{ color: "var(--ink-secondary)" }}>
              API Base URL
            </label>
            <input
              type="text"
              value={baseUrl}
              onChange={(e) => setBaseUrl(e.target.value)}
              className="w-full h-[38px] px-3 rounded-lg border font-mono text-[12.5px] outline-none"
              style={{
                background: "var(--bg)",
                borderColor: "var(--border-strong)",
                color: "var(--ink)",
              }}
            />
          </div>

          {error && (
            <div
              className="px-3 py-2 rounded-lg text-[12px]"
              style={{ background: "var(--danger-soft)", color: "var(--danger)" }}
            >
              {error}
            </div>
          )}

          <div className="flex justify-end gap-2 pt-2">
            <button
              type="button"
              onClick={onClose}
              className="interactive-btn px-3.5 py-2 rounded-lg border"
              style={{ borderColor: "var(--border-strong)", color: "var(--ink-secondary)" }}
            >
              取消
            </button>
            <button
              type="submit"
              disabled={saving}
              className="interactive-btn px-4 py-2 rounded-lg font-medium text-white"
              style={{ background: "var(--accent)" }}
            >
              {saving ? "保存中..." : "保存并热生效"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};
