import { useEffect, useMemo, useState } from "react";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, streamCollectProgress } from "../api";
import type { ProgressEvent, RecordBrief } from "../types";
import type { WorkflowPageProps } from "../workflow";
import {
  ConfirmModal,
  EmptyState,
  Modal,
  PageHeader,
  Spinner,
  StatChip,
  StatusTag,
} from "../components";

const PAGE_SIZE = 50;

const STATUS_TABS: Array<{ key: string; label: string }> = [
  { key: "", label: "全部" },
  { key: "pending", label: "待收集" },
  { key: "running", label: "进行中" },
  { key: "completed", label: "已完成" },
  { key: "failed", label: "失败" },
];

// ── 教师配置摘要 + 编辑 ──

function TeacherConfigCard({
  project,
  onChanged,
}: {
  project: NonNullable<WorkflowPageProps["project"]>;
  onChanged: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [model, setModel] = useState(project.teacher_model);
  const [endpoint, setEndpoint] = useState(project.teacher_endpoint);
  const [apiKey, setApiKey] = useState("");
  const queryClient = useQueryClient();

  useEffect(() => {
    setModel(project.teacher_model);
    setEndpoint(project.teacher_endpoint);
    setApiKey("");
  }, [project.id, project.teacher_model, project.teacher_endpoint]);

  const saveMut = useMutation({
    mutationFn: () =>
      api.patchProject(project.id, {
        teacher_model: model,
        teacher_endpoint: endpoint,
        ...(apiKey ? { api_key: apiKey } : {}),
      }),
    onSuccess: () => {
      onChanged();
      queryClient.invalidateQueries({ queryKey: ["projects"] });
      setOpen(false);
    },
    onError: () => undefined,
  });

  const configured = !!project.teacher_model && !!project.teacher_endpoint;

  return (
    <div className="card !py-3">
      <div className="flex items-center gap-3 flex-wrap">
        <span className="text-xs text-slate-500">教师模型</span>
        <span className="text-sm text-slate-200 font-medium">
          {project.teacher_model || "未配置"}
        </span>
        <span className="text-xs text-slate-500 truncate max-w-64">
          {project.teacher_endpoint || ""}
        </span>
        <span
          className={`tag ${
            project.has_api_key
              ? "bg-emerald-900/60 text-emerald-300"
              : "bg-slate-800 text-slate-400"
          }`}
        >
          {project.has_api_key ? "🔑 已配置" : "无 Key"}
        </span>
        <button
          className="btn-ghost !py-1 text-xs ml-auto"
          onClick={() => setOpen(true)}
        >
          编辑配置
        </button>
      </div>
      {!configured && (
        <div className="text-xs text-amber-400 mt-2">
          收集前需配置教师模型与端点（OpenAI 兼容 /v1 或 Ollama /api/chat）。
        </div>
      )}
      {open && (
        <Modal
          title="教师模型配置"
          onClose={() => setOpen(false)}
          footer={
            <>
              <button className="btn-ghost" onClick={() => setOpen(false)}>
                取消
              </button>
              <button
                className="btn-primary"
                disabled={saveMut.isPending}
                onClick={() => saveMut.mutate()}
              >
                {saveMut.isPending ? "保存中…" : "保存"}
              </button>
            </>
          }
        >
          <div className="space-y-3">
            <div>
              <label className="label">模型名称</label>
              <input
                className="input"
                value={model}
                onChange={(e) => setModel(e.target.value)}
                placeholder="如 gpt-4o / qwen2.5-72b-instruct"
              />
            </div>
            <div>
              <label className="label">端点 Base URL</label>
              <input
                className="input"
                value={endpoint}
                onChange={(e) => setEndpoint(e.target.value)}
                placeholder="如 https://api.openai.com/v1 或 http://127.0.0.1:11434"
              />
              <p className="text-[11px] text-slate-500 mt-1">
                OpenAI 兼容服务（OpenAI / vLLM / Ollama OpenAI 层）；Ollama 原生
                /api/chat 亦可识别。
              </p>
            </div>
            <div>
              <label className="label">API Key（留空 = 不修改）</label>
              <input
                className="input"
                type="password"
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
                placeholder={project.has_api_key ? "••••••" : "sk-..."}
              />
            </div>
            {saveMut.isError && (
              <div className="text-xs text-rose-400">
                保存失败：{String((saveMut.error as Error)?.message)}
              </div>
            )}
          </div>
        </Modal>
      )}
    </div>
  );
}

// ── 记录详情 ──

function RecordDetailModal({
  recordId,
  onClose,
  onRetry,
}: {
  recordId: number;
  onClose: () => void;
  onRetry: (id: number) => void;
}) {
  const q = useQuery({
    queryKey: ["record-detail", recordId],
    queryFn: () => api.getRecord(recordId),
  });

  return (
    <Modal title={`记录 #${recordId}`} onClose={onClose} wide>
      {q.isLoading && <Spinner />}
      {q.data && (
        <div className="space-y-3">
          <div className="flex items-center gap-2">
            <StatusTag status={q.data.record.status} />
            <span className="text-[11px] text-slate-500">
              {q.data.record.prompt_chars} 字符 · 尝试 {q.data.record.attempt_count} 次
              {q.data.record.source_file
                ? ` · 来源 ${q.data.record.source_file}:${q.data.record.source_row ?? "?"}`
                : " · 手工录入"}
            </span>
            {q.data.record.status === "failed" && (
              <button
                className="btn-ghost !py-1 text-xs ml-auto"
                onClick={() => {
                  onRetry(recordId);
                  onClose();
                }}
              >
                ↻ 重试
              </button>
            )}
          </div>
          {q.data.record.error_message && (
            <div className="text-xs text-rose-300 bg-rose-950/50 border border-rose-900 rounded-lg px-3 py-2">
              {q.data.record.error_message}
            </div>
          )}
          <div>
            <div className="label">system prompt</div>
            <div className="text-xs text-slate-300 bg-slate-950/60 border border-slate-800 rounded-lg px-3 py-2 whitespace-pre-wrap max-h-32 overflow-y-auto">
              {q.data.record.system_prompt || "（无）"}
            </div>
          </div>
          <div>
            <div className="label">prompt</div>
            <div className="text-xs text-slate-200 bg-slate-950/60 border border-slate-800 rounded-lg px-3 py-2 whitespace-pre-wrap max-h-48 overflow-y-auto">
              {q.data.record.prompt_text}
            </div>
          </div>
          <div>
            <div className="label">教师响应</div>
            <div className="text-xs text-slate-200 bg-slate-950/60 border border-slate-800 rounded-lg px-3 py-2 whitespace-pre-wrap max-h-64 overflow-y-auto">
              {q.data.record.teacher_response || "（尚未收集）"}
            </div>
          </div>
          {q.data.attempts.length > 0 && (
            <div>
              <div className="label">尝试历史（最近 {q.data.attempts.length} 次）</div>
              <div className="space-y-1">
                {q.data.attempts.map((a) => (
                  <div
                    key={a.id}
                    className="flex items-center gap-2 text-[11px] bg-slate-950/40 border border-slate-800/60 rounded-lg px-2.5 py-1.5"
                  >
                    <StatusTag status={a.status} />
                    <span className="text-slate-500">{a.model}</span>
                    {a.latency_ms !== null && (
                      <span className="text-slate-500">{a.latency_ms}ms</span>
                    )}
                    {a.error && (
                      <span className="text-rose-400 truncate flex-1" title={a.error}>
                        {a.error}
                      </span>
                    )}
                    <span className="text-slate-600 ml-auto shrink-0">
                      {a.created_at ? new Date(a.created_at).toLocaleString() : ""}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </Modal>
  );
}

// ── 单条提示录入 ──

function ManualRecordModal({
  projectId,
  onClose,
  onCreated,
}: {
  projectId: number;
  onClose: () => void;
  onCreated: () => void;
}) {
  const [prompt, setPrompt] = useState("");
  const [systemPrompt, setSystemPrompt] = useState("");
  const mut = useMutation({
    mutationFn: () => api.createRecord(projectId, prompt, systemPrompt),
    onSuccess: () => {
      onCreated();
      onClose();
    },
    onError: () => undefined,
  });
  return (
    <Modal
      title="单条提示录入"
      onClose={onClose}
      footer={
        <>
          <button className="btn-ghost" onClick={onClose}>
            取消
          </button>
          <button
            className="btn-primary"
            disabled={!prompt.trim() || mut.isPending}
            onClick={() => mut.mutate()}
          >
            {mut.isPending ? "创建中…" : "创建（pending）"}
          </button>
        </>
      }
    >
      <div className="space-y-3">
        <div>
          <label className="label">prompt *</label>
          <textarea
            className="input resize-none"
            rows={5}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            placeholder="输入要收集教师响应的提示…"
            autoFocus
          />
        </div>
        <div>
          <label className="label">system prompt（可选）</label>
          <input
            className="input"
            value={systemPrompt}
            onChange={(e) => setSystemPrompt(e.target.value)}
          />
        </div>
        {mut.isError && (
          <div className="text-xs text-rose-400">
            {String((mut.error as Error)?.message)}
          </div>
        )}
      </div>
    </Modal>
  );
}

// ── 主页面 ──

export default function CollectPage({
  project,
  showToast,
  onGoProjects,
}: WorkflowPageProps) {
  const queryClient = useQueryClient();
  const [statusFilter, setStatusFilter] = useState("");
  const [search, setSearch] = useState("");
  const [searchInput, setSearchInput] = useState("");
  const [page, setPage] = useState(0);
  const [detailId, setDetailId] = useState<number | null>(null);
  const [manualOpen, setManualOpen] = useState(false);
  const [concurrency, setConcurrency] = useState("8");
  const [qps, setQps] = useState("");
  const [maxRetries, setMaxRetries] = useState("3");
  const [progress, setProgress] = useState<ProgressEvent | null>(null);
  const [stopping, setStopping] = useState(false);

  const projectId = project?.id ?? 0;

  const invalidateAll = () => {
    void queryClient.invalidateQueries({ queryKey: ["records", projectId] });
    void queryClient.invalidateQueries({ queryKey: ["collect-status", projectId] });
    void queryClient.invalidateQueries({ queryKey: ["projects"] });
  };

  const statusQuery = useQuery({
    queryKey: ["collect-status", projectId],
    queryFn: () => api.collectStatus(projectId),
    enabled: !!project,
    refetchInterval: (q) => (q.state.data?.active ? 2000 : 10_000),
  });

  const recoveryQuery = useQuery({
    queryKey: ["recovery"],
    queryFn: api.recoveryInfo,
    enabled: !!project,
  });

  const recordsQuery = useQuery({
    queryKey: ["records", projectId, statusFilter, search, page],
    queryFn: () =>
      api.listRecords(projectId, {
        status: statusFilter || undefined,
        q: search || undefined,
        limit: PAGE_SIZE,
        offset: page * PAGE_SIZE,
      }),
    enabled: !!project,
    placeholderData: keepPreviousData,
    refetchInterval: (q) => (statusQuery.data?.active ? 4000 : false),
  });

  const active = statusQuery.data?.active ?? false;

  // SSE 进度（收集进行中）+ 轮询兜底
  useEffect(() => {
    if (!active || !project) return;
    setProgress(null);
    const stream = streamCollectProgress(project.id, (type, data) => {
      if (type === "done" || type === "failed") {
        setProgress(data);
        invalidateAll();
        if (type === "done") {
          showToast(
            "ok",
            `收集结束：成功 ${data.success ?? 0} · 失败 ${data.failed ?? 0}${
              data.cancelled ? "（已停止）" : ""
            }`,
          );
        } else {
          showToast("err", String(data.message ?? "收集失败"));
        }
      } else {
        setProgress((p) => ({ ...p, ...data }));
      }
    });
    const timer = window.setInterval(invalidateAll, 3000);
    return () => {
      stream.close();
      window.clearInterval(timer);
    };
  }, [active, project?.id]);

  const startMut = useMutation({
    mutationFn: (onlyFailed: boolean) =>
      api.startCollect(projectId, {
        concurrency: concurrency ? Number(concurrency) : null,
        qps: qps ? Number(qps) : null,
        max_retries: maxRetries ? Number(maxRetries) : null,
        only_failed: onlyFailed,
      }),
    onSuccess: (r) => {
      showToast("ok", `已入队 ${r.queued} 条记录，收集开始`);
      invalidateAll();
    },
    onError: (e: Error) => showToast("err", e.message),
  });

  const stopMut = useMutation({
    mutationFn: () => api.stopCollect(projectId),
    onSuccess: () => {
      setStopping(true);
      showToast("ok", "已发送停止信号，当前条目完成后暂停");
      invalidateAll();
    },
    onError: (e: Error) => showToast("err", e.message),
  });

  const retryMut = useMutation({
    mutationFn: (recordId: number) => api.retryRecord(recordId),
    onSuccess: () => {
      showToast("ok", "已重新入队");
      invalidateAll();
    },
    onError: (e: Error) => showToast("err", e.message),
  });

  const byStatus = statusQuery.data?.by_status ?? {};
  const pendingCount = byStatus.pending ?? 0;
  const failedCount = byStatus.failed ?? 0;
  const interrupted =
    recoveryQuery.data?.projects?.[String(projectId)] ?? 0;

  const totalPages = useMemo(() => {
    const total = recordsQuery.data?.total ?? 0;
    return Math.max(1, Math.ceil(total / PAGE_SIZE));
  }, [recordsQuery.data?.total]);

  if (!project) {
    return (
      <EmptyState
        icon="⚡"
        title="尚未选择项目"
        desc="收集教师模型响应需要先创建或选择一个项目。"
        action={
          <button className="btn-primary" onClick={onGoProjects}>
            去创建项目
          </button>
        }
      />
    );
  }

  return (
    <div className="flex-1 flex flex-col overflow-hidden">
      <PageHeader
        title="教师模型收集"
        desc={`项目：${project.name} · 并发调度 / 指数退避重试 / SSE 进度（设计书 §8）`}
      >
        <button
          className="btn-ghost"
          onClick={() => setManualOpen(true)}
        >
          ＋ 单条提示
        </button>
        <button
          className="btn-ghost"
          disabled={failedCount === 0 || active}
          onClick={() => startMut.mutate(true)}
          title={failedCount === 0 ? "没有失败记录" : "仅重试失败记录"}
        >
          ↻ 重试失败（{failedCount}）
        </button>
        <button
          className="btn-primary"
          disabled={
            active ||
            pendingCount === 0 ||
            !project.teacher_model ||
            !project.teacher_endpoint
          }
          onClick={() => startMut.mutate(false)}
          title={
            pendingCount === 0
              ? "没有待收集记录"
              : !project.teacher_model || !project.teacher_endpoint
                ? "请先配置教师模型与端点"
                : ""
          }
        >
          {active ? "收集中…" : `▶ 开始收集（${pendingCount}）`}
        </button>
      </PageHeader>

      <div className="flex-1 overflow-y-auto px-6 py-4 space-y-4">
        <TeacherConfigCard project={project} onChanged={invalidateAll} />

        {/* 重启恢复提示（设计书 §8.2） */}
        {!active && interrupted > 0 && (
          <div className="card !py-3 border-amber-900/60 bg-amber-950/30 flex items-center gap-3">
            <span className="text-amber-300 text-sm">⚠</span>
            <span className="text-xs text-amber-200/90">
              上次退出时有 {interrupted} 条记录正在收集，已重置为「待收集」。
            </span>
            <button
              className="btn-ghost !py-1 text-xs ml-auto"
              onClick={() => startMut.mutate(false)}
            >
              继续收集
            </button>
          </div>
        )}

        {/* 收集进度 */}
        {(active || progress) && (
          <div className="card">
            <div className="flex items-center gap-3 flex-wrap mb-2">
              <span className="text-sm font-medium text-slate-200">
                {active ? "收集进行中" : "收集已结束"}
              </span>
              {active && (
                <button
                  className="btn-danger !py-1 text-xs"
                  disabled={stopping}
                  onClick={() => stopMut.mutate()}
                >
                  {stopping ? "停止中…" : "■ 停止"}
                </button>
              )}
              <div className="ml-auto flex items-center gap-1.5">
                <StatChip label="成功" value={progress?.success ?? byStatus.completed ?? 0} />
                <StatChip label="失败" value={progress?.failed ?? failedCount} />
                <StatChip label="待收集" value={pendingCount} />
              </div>
            </div>
            {active && progress && (
              <div>
                <div className="flex justify-between text-[11px] text-slate-400 mb-1">
                  <span>本轮进度</span>
                  <span>
                    {Number(progress.processed ?? 0).toLocaleString()} /{" "}
                    {Number(progress.total ?? 0).toLocaleString()}
                  </span>
                </div>
                <div className="h-1.5 bg-slate-800 rounded-full overflow-hidden">
                  <div
                    className="h-full bg-cyan-500 rounded-full transition-all"
                    style={{
                      width: `${Math.min(
                        100,
                        progress.total
                          ? (Number(progress.processed ?? 0) / Number(progress.total)) * 100
                          : 2,
                      )}%`,
                    }}
                  />
                </div>
              </div>
            )}
            {active && !progress && <Spinner label="连接进度流…" />}
          </div>
        )}

        {/* 收集参数 */}
        {!active && (
          <div className="card !py-3">
            <div className="flex items-end gap-3 flex-wrap">
              <div className="w-28">
                <label className="label">并发数</label>
                <input
                  className="input !py-1 text-xs"
                  type="number"
                  min={1}
                  max={64}
                  value={concurrency}
                  onChange={(e) => setConcurrency(e.target.value)}
                />
              </div>
              <div className="w-28">
                <label className="label">QPS 上限（0=不限）</label>
                <input
                  className="input !py-1 text-xs"
                  type="number"
                  min={0}
                  step={0.5}
                  value={qps}
                  onChange={(e) => setQps(e.target.value)}
                  placeholder="0"
                />
              </div>
              <div className="w-28">
                <label className="label">最大重试</label>
                <input
                  className="input !py-1 text-xs"
                  type="number"
                  min={0}
                  max={10}
                  value={maxRetries}
                  onChange={(e) => setMaxRetries(e.target.value)}
                />
              </div>
              <span className="text-[11px] text-slate-600 pb-2">
                失败按指数退避重试；每次尝试留存请求/响应（CollectionAttempt）。
              </span>
            </div>
          </div>
        )}

        {/* 筛选工具条 */}
        <div className="flex items-center gap-2 flex-wrap">
          <div className="flex items-center gap-1">
            {STATUS_TABS.map((t) => (
              <button
                key={t.key}
                onClick={() => {
                  setStatusFilter(t.key);
                  setPage(0);
                }}
                className={`px-2.5 py-1 rounded-lg text-xs cursor-pointer transition-colors ${
                  statusFilter === t.key
                    ? "bg-cyan-900/50 text-cyan-200"
                    : "text-slate-400 hover:bg-slate-800"
                }`}
              >
                {t.label}
                {t.key && byStatus[t.key] !== undefined ? ` ${byStatus[t.key]}` : ""}
              </button>
            ))}
          </div>
          <form
            className="flex items-center gap-1 ml-auto"
            onSubmit={(e) => {
              e.preventDefault();
              setSearch(searchInput.trim());
              setPage(0);
            }}
          >
            <input
              className="input !w-56 !py-1 text-xs"
              placeholder="搜索 prompt…"
              value={searchInput}
              onChange={(e) => setSearchInput(e.target.value)}
            />
            <button className="btn-ghost !py-1 text-xs" type="submit">
              搜索
            </button>
          </form>
        </div>

        {/* 记录表 */}
        <div className="card !p-0 overflow-hidden">
          {recordsQuery.isLoading && <Spinner />}
          {!recordsQuery.isLoading &&
            (recordsQuery.data?.records.length ?? 0) === 0 && (
              <div className="text-center text-xs text-slate-600 py-10">
                {pendingCount + (byStatus.completed ?? 0) + failedCount === 0
                  ? "还没有记录。先到「导入」页上传题集，或用右上角「单条提示」录入。"
                  : "没有符合筛选条件的记录。"}
              </div>
            )}
          {(recordsQuery.data?.records.length ?? 0) > 0 && (
            <table className="w-full text-xs">
              <thead>
                <tr className="text-left text-slate-500 border-b border-slate-800">
                  <th className="px-3 py-2 font-normal w-12">#</th>
                  <th className="px-3 py-2 font-normal">prompt / 响应</th>
                  <th className="px-3 py-2 font-normal w-20">状态</th>
                  <th className="px-3 py-2 font-normal w-16">尝试</th>
                  <th className="px-3 py-2 font-normal w-28">更新时间</th>
                  <th className="px-3 py-2 font-normal w-24" />
                </tr>
              </thead>
              <tbody>
                {(recordsQuery.data?.records ?? []).map((r: RecordBrief) => (
                  <tr
                    key={r.id}
                    className="border-b border-slate-800/50 hover:bg-slate-800/30 cursor-pointer"
                    onClick={() => setDetailId(r.id)}
                  >
                    <td className="px-3 py-2 text-slate-600">{r.id}</td>
                    <td className="px-3 py-2 max-w-0">
                      <div className="truncate text-slate-200">
                        {r.prompt_preview}
                        {r.prompt_chars > r.prompt_preview.length ? "…" : ""}
                      </div>
                      <div
                        className={`truncate ${
                          r.status === "completed"
                            ? "text-slate-500"
                            : r.status === "failed"
                              ? "text-rose-500"
                              : "text-slate-600"
                        }`}
                        title={r.error_message ?? undefined}
                      >
                        {r.status === "completed"
                          ? r.response_preview.slice(0, 80)
                          : r.error_message
                            ? `✗ ${r.error_message}`
                            : "—"}
                      </div>
                    </td>
                    <td className="px-3 py-2">
                      <StatusTag status={r.status} />
                    </td>
                    <td className="px-3 py-2 text-slate-500">{r.attempt_count}</td>
                    <td className="px-3 py-2 text-slate-600">
                      {r.updated_at ? new Date(r.updated_at).toLocaleString() : ""}
                    </td>
                    <td className="px-3 py-2 text-right">
                      {r.status === "failed" && (
                        <button
                          className="btn-ghost !py-0.5 text-[11px]"
                          onClick={(e) => {
                            e.stopPropagation();
                            retryMut.mutate(r.id);
                          }}
                        >
                          ↻ 重试
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>

        {/* 分页 */}
        {totalPages > 1 && (
          <div className="flex items-center justify-center gap-3 text-xs text-slate-400">
            <button
              className="btn-ghost !py-1"
              disabled={page === 0}
              onClick={() => setPage((p) => Math.max(0, p - 1))}
            >
              ← 上一页
            </button>
            <span>
              {page + 1} / {totalPages}（共 {recordsQuery.data?.total ?? 0} 条）
            </span>
            <button
              className="btn-ghost !py-1"
              disabled={page + 1 >= totalPages}
              onClick={() => setPage((p) => p + 1)}
            >
              下一页 →
            </button>
          </div>
        )}
      </div>

      {detailId !== null && (
        <RecordDetailModal
          recordId={detailId}
          onClose={() => setDetailId(null)}
          onRetry={(id) => retryMut.mutate(id)}
        />
      )}
      {manualOpen && (
        <ManualRecordModal
          projectId={projectId}
          onClose={() => setManualOpen(false)}
          onCreated={() => {
            showToast("ok", "记录已创建（pending）");
            invalidateAll();
          }}
        />
      )}
    </div>
  );
}