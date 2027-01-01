import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import type { ProviderPreset, TeacherSettings, TeacherSettingsInput } from "../types";
import { PageHeader, Spinner } from "../components";

function InfoRow({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-start justify-between gap-4 py-2 border-b border-slate-800/60 last:border-0">
      <span className="text-xs text-slate-500 shrink-0">{label}</span>
      <span className="text-xs text-slate-300 text-right break-all">{value}</span>
    </div>
  );
}

// ── 通用模型接入点配置卡（教师 / 裁判同构复用）──
// 参照 Memora 设置页：预设选定端点 →「拉取模型列表」→ 选模型 → 保存。
// 教师卡保存后的模型列表缓存供「新建项目」下拉框选择；全局 Key 收集时
// 跨项目复用（项目级 Key 优先）。裁判卡用于导出评分门禁（独立 Key 存储）。

interface ModelCardProps {
  showToast: (kind: "ok" | "err", text: string) => void;
  title: string;
  desc: string;
  queryKey: string;
  getSettings: () => Promise<TeacherSettings>;
  saveSettings: (input: TeacherSettingsInput) => Promise<TeacherSettings>;
  fetchModels: (input: {
    base_url?: string;
    api_key?: string | null;
  }) => Promise<string[]>;
  savedNoun: string; // 「教师模型」/「裁判模型」
  keyHint: string; // 已存 Key 的提示文案
}

function ModelSettingsCard({
  showToast,
  title,
  desc,
  queryKey,
  getSettings,
  saveSettings,
  fetchModels,
  savedNoun,
  keyHint,
}: ModelCardProps) {
  const queryClient = useQueryClient();
  const presetsQuery = useQuery({
    queryKey: ["providers"],
    queryFn: api.listProviders,
    retry: 1,
  });
  const settingsQuery = useQuery({
    queryKey: [queryKey],
    queryFn: getSettings,
    retry: 1,
  });

  const [provider, setProvider] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [keyEdited, setKeyEdited] = useState(false);
  const [model, setModel] = useState("");
  const [fetched, setFetched] = useState<string[] | null>(null);
  const [initialized, setInitialized] = useState(false);

  // 首次加载：用已保存配置初始化表单（只读回非敏感字段）
  useEffect(() => {
    const s = settingsQuery.data;
    if (s && !initialized) {
      setInitialized(true);
      setProvider(s.provider);
      setBaseUrl(s.base_url);
      setModel(s.model);
      setFetched(s.models.length > 0 ? s.models : null);
    }
  }, [settingsQuery.data, initialized]);

  const presets: ProviderPreset[] = presetsQuery.data ?? [];
  const saved = settingsQuery.data;
  const preset = presets.find((p) => p.slug === provider);

  const onProviderChange = (slug: string) => {
    setProvider(slug);
    const p = presets.find((x) => x.slug === slug);
    if (p && p.base_url) setBaseUrl(p.base_url); // 预设自动填充端点
  };

  const fetchMut = useMutation({
    mutationFn: () =>
      fetchModels({
        base_url: baseUrl.trim() || undefined,
        api_key: keyEdited ? apiKey : null, // 未改动 → 后端回退已存 Key
      }),
    onSuccess: (models) => {
      setFetched(models);
      if (models.length === 0) {
        showToast("ok", "端点可达，但未返回任何模型（可先拉取/部署模型）");
      } else {
        showToast("ok", `已拉取 ${models.length} 个模型`);
        if (!model) setModel(models[0] ?? "");
      }
    },
    onError: (e: Error) => showToast("err", e.message),
  });

  const saveMut = useMutation({
    mutationFn: () =>
      saveSettings({
        provider,
        base_url: baseUrl.trim(),
        model: model.trim(),
        api_key: keyEdited ? apiKey : null,
        models: fetched ?? null,
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: [queryKey] });
      showToast("ok", `${savedNoun}配置已保存`);
    },
    onError: (e: Error) => showToast("err", e.message),
  });

  // 下拉选项：本次拉取 ∪ 已保存缓存 ∪ 当前值（去重）
  const modelOptions = Array.from(
    new Set([...(fetched ?? []), ...(saved?.models ?? []), model].filter(Boolean)),
  );

  return (
    <div className="card mb-4">
      <div className="text-sm font-medium text-slate-200 mb-1">{title}</div>
      <p className="text-[11px] text-slate-500 mb-3">{desc}</p>

      {settingsQuery.isLoading && <Spinner />}

      {saved && (
        <div className="space-y-3">
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="label">供应商预设</label>
              <select
                className="input"
                value={provider}
                onChange={(e) => onProviderChange(e.target.value)}
              >
                <option value="">未选择 / 自定义</option>
                {presets.map((p) => (
                  <option key={p.slug} value={p.slug}>
                    {p.name}
                  </option>
                ))}
              </select>
              {preset?.note && (
                <p className="text-[11px] text-slate-500 mt-1">{preset.note}</p>
              )}
            </div>
            <div>
              <label className="label">端点 Base URL</label>
              <input
                className="input"
                value={baseUrl}
                onChange={(e) => setBaseUrl(e.target.value)}
                placeholder="如：https://api.deepseek.com/v1"
              />
            </div>
          </div>

          <div>
            <label className="label">
              API Key（只写不读回）
              {preset && !preset.needs_key && (
                <span className="text-slate-500"> · 该供应商无需 Key</span>
              )}
            </label>
            <input
              className="input"
              type="password"
              value={apiKey}
              onChange={(e) => {
                setApiKey(e.target.value);
                setKeyEdited(true);
              }}
              placeholder={
                keyEdited
                  ? saved.has_api_key
                    ? "输入新 Key 覆盖已存值"
                    : "sk-..."
                  : saved.has_api_key
                    ? "••••••（已保存，留空不修改）"
                    : "sk-...（本地供应商可留空）"
              }
            />
            {saved.has_api_key && !keyEdited && (
              <p className="text-[11px] text-slate-500 mt-1">🔑 {keyHint}</p>
            )}
          </div>

          <div>
            <label className="label">模型</label>
            <div className="flex gap-2">
              <input
                className="input flex-1"
                value={model}
                onChange={(e) => setModel(e.target.value)}
                placeholder="如：deepseek-chat / qwen2.5-72b-instruct"
              />
              {modelOptions.length > 0 && (
                <select
                  className="input w-60 shrink-0"
                  value=""
                  onChange={(e) => {
                    if (e.target.value) setModel(e.target.value);
                  }}
                >
                  <option value="">从列表选择…</option>
                  {modelOptions.map((m) => (
                    <option key={m} value={m}>
                      {m}
                    </option>
                  ))}
                </select>
              )}
            </div>
            <div className="flex items-center gap-2 mt-2">
              <button
                className="btn-ghost !py-1 text-xs"
                onClick={() => fetchMut.mutate()}
                disabled={fetchMut.isPending || !baseUrl.trim()}
              >
                {fetchMut.isPending ? "拉取中…" : "⟳ 拉取模型列表"}
              </button>
              {fetchMut.isError && (
                <span className="text-[11px] text-rose-400">
                  {String((fetchMut.error as Error)?.message)}
                </span>
              )}
              {fetched && !fetchMut.isPending && (
                <span className="text-[11px] text-slate-500">
                  已拉取 {fetched.length} 个模型
                </span>
              )}
            </div>
          </div>

          <div className="flex items-center justify-between pt-1">
            <span className="text-[11px] text-slate-500">
              {saved.model
                ? `当前已保存：${savedNoun} ${saved.model}`
                : "尚未保存过配置"}
            </span>
            <button
              className="btn-primary !py-1 text-xs"
              onClick={() => saveMut.mutate()}
              disabled={saveMut.isPending || !baseUrl.trim()}
            >
              {saveMut.isPending ? "保存中…" : "保存配置"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

export default function SettingsPage({
  showToast,
}: {
  showToast: (kind: "ok" | "err", text: string) => void;
}) {
  const healthQuery = useQuery({
    queryKey: ["health"],
    queryFn: api.health,
    refetchInterval: 10_000,
    retry: 1,
  });
  const infoQuery = useQuery({
    queryKey: ["system-info"],
    queryFn: api.systemInfo,
    retry: 1,
  });

  const info = infoQuery.data;
  const health = healthQuery.data;

  return (
    <div className="flex-1 flex flex-col overflow-hidden">
      <PageHeader title="设置" desc="教师/裁判模型配置、运行状态与本地数据位置" />
      <div className="flex-1 overflow-y-auto px-6 py-4 max-w-2xl">
        <ModelSettingsCard
          showToast={showToast}
          title="教师模型配置（全局）"
          desc="选择供应商预设并拉取模型列表；保存后「新建项目」可直接下拉选择模型，全局 Key 默认被各项目复用（项目级 Key 优先）。"
          queryKey="teacher-settings"
          getSettings={api.getTeacherSettings}
          saveSettings={api.saveTeacherSettings}
          fetchModels={api.fetchTeacherModels}
          savedNoun="教师模型"
          keyHint="全局 Key 已存储（系统密钥库优先）；收集时项目未配 Key 即复用。"
        />

        <ModelSettingsCard
          showToast={showToast}
          title="裁判模型配置（全局 · 可选）"
          desc="用于导出质量评分门禁（LLM 裁判给教师响应打分）。建议与教师模型不同源——自评分偏宽；只有单模型时可留空，导出时直接用项目教师模型评分。Key 与教师独立存储。"
          queryKey="judge-settings"
          getSettings={api.getJudgeSettings}
          saveSettings={api.saveJudgeSettings}
          fetchModels={api.fetchJudgeModels}
          savedNoun="裁判模型"
          keyHint="裁判 Key 已单独存储（与教师 Key 互不影响）。"
        />

        <div className="card mb-4">
          <div className="text-sm font-medium text-slate-200 mb-2">
            运行状态
          </div>
          {healthQuery.isLoading && <Spinner />}
          {health && (
            <>
              <InfoRow
                label="后端服务"
                value={`${health.status} · v${health.version} · PID ${health.pid}`}
              />
              <InfoRow
                label="本地 API"
                value="127.0.0.1（仅回环，Bearer token 鉴权）"
              />
            </>
          )}
          {!health && healthQuery.isError && (
            <div className="text-xs text-rose-400">
              后端未就绪：{String((healthQuery.error as Error)?.message)}
            </div>
          )}
        </div>

        <div className="card mb-4">
          <div className="text-sm font-medium text-slate-200 mb-2">
            本地数据（设计书 §13）
          </div>
          {infoQuery.isLoading && <Spinner />}
          {info && (
            <>
              <InfoRow label="数据目录" value={info.data_dir} />
              <InfoRow label="上传留存" value={info.uploads_dir} />
              <InfoRow label="导出目录" value={info.exports_dir} />
              <InfoRow
                label="单文件上限"
                value={`${info.limits.max_file_mb} MB / ${info.limits.max_rows.toLocaleString()} 行`}
              />
              <InfoRow
                label="单条 prompt 上限"
                value={`${info.limits.max_prompt_chars.toLocaleString()} 字符`}
              />
              <InfoRow
                label="运行模式"
                value={info.desktop_mode ? "桌面（鉴权开启）" : "开发（鉴权豁免）"}
              />
            </>
          )}
        </div>

        <div className="card">
          <div className="text-sm font-medium text-slate-200 mb-2">关于</div>
          <p className="text-xs text-slate-500 leading-relaxed">
            DistillCollector / 蒸馏采集器：本地优先的桌面应用，批量收集教师模型响应，
            留存数据可导出为蒸馏/微调可用的标准 messages JSONL。
            除教师模型 API 外，所有功能离线可用；API Key 优先存入系统密钥库。
          </p>
          <button
            className="btn-ghost !py-1 text-xs mt-3"
            onClick={() => {
              showToast("ok", "数据仅存储在本机，未配置任何云端同步");
            }}
          >
            隐私说明
          </button>
        </div>
      </div>
    </div>
  );
}