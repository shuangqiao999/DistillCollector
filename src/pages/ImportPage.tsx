import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, streamImportProgress } from "../api";
import type { ImportBatch, ProgressEvent } from "../types";
import type { WorkflowPageProps } from "../workflow";
import QgenModal from "./QgenModal";
import {
  ConfirmModal,
  EmptyState,
  PageHeader,
  Spinner,
  StatChip,
  StatusTag,
} from "../components";

// ── 小部件 ──

function SampleView({ data }: { data: Record<string, unknown> | string }) {
  if (typeof data === "string") {
    return <div className="text-slate-300 break-all">{data || "（空行）"}</div>;
  }
  return (
    <div className="space-y-0.5">
      {Object.entries(data).map(([k, v]) => (
        <div key={k} className="flex gap-2 text-[11px]">
          <span className="text-cyan-600 shrink-0 max-w-32 truncate" title={k}>
            {k}
          </span>
          <span className="text-slate-300 break-all">
            {v === null || v === undefined ? "" : String(v)}
          </span>
        </div>
      ))}
    </div>
  );
}

function ProgressBar({
  processed,
  total,
  label,
}: {
  processed: number;
  total: number;
  label: string;
}) {
  const pct = total > 0 ? Math.min(100, Math.round((processed / total) * 100)) : 0;
  return (
    <div>
      <div className="flex justify-between text-[11px] text-slate-400 mb-1">
        <span>{label}</span>
        <span>
          {processed.toLocaleString()}
          {total > 0 ? ` / ${total.toLocaleString()}（${pct}%）` : ""}
        </span>
      </div>
      <div className="h-1.5 bg-slate-800 rounded-full overflow-hidden">
        <div
          className={`h-full rounded-full transition-all ${
            total > 0 ? "bg-cyan-500" : "bg-cyan-700 animate-pulse"
          }`}
          style={{ width: total > 0 ? `${pct}%` : "30%" }}
        />
      </div>
    </div>
  );
}

// prompt 列自动建议：常见列名优先
function suggestPromptColumn(columns: string[]): string {
  const lower = columns.map((c) => c.toLowerCase());
  const exact = lower.indexOf("prompt");
  if (exact >= 0) return columns[exact];
  const hints = ["question", "query", "input", "instruction", "题目", "问题", "题干"];
  for (const h of hints) {
    const i = lower.findIndex((c) => c.includes(h));
    if (i >= 0) return columns[i];
  }
  return columns[0] ?? "";
}

// ── 批次详情（预览 + 映射 + 入库 + 结果）──

function BatchDetail({
  batch,
  onInvalidated,
  showToast,
}: {
  batch: ImportBatch;
  onInvalidated: () => void;
  showToast: (kind: "ok" | "err", text: string) => void;
}) {
  const queryClient = useQueryClient();

  // 映射配置（批次切换时重置）
  const [promptCol, setPromptCol] = useState("");
  const [systemCol, setSystemCol] = useState("");
  const [metaCols, setMetaCols] = useState<string[]>([]);
  const [includeUnmapped, setIncludeUnmapped] = useState(false);
  const [dedupPolicy, setDedupPolicy] = useState<"skip" | "overwrite" | "mark">("skip");
  const [errorPolicy, setErrorPolicy] = useState<
    "record_and_continue" | "fail_fast"
  >("record_and_continue");
  const [maxChars, setMaxChars] = useState("");
  const [rollbackOpen, setRollbackOpen] = useState(false);
  const [rollbackForce, setRollbackForce] = useState(false);
  const suggested = useRef(false);

  const isPreview = batch.status === "preview";
  const previewQuery = useQuery({
    queryKey: ["import-preview", batch.id],
    queryFn: () => api.getImportPreview(batch.id),
    enabled: isPreview || batch.status === "committed" || batch.status === "failed",
    retry: 0,
  });

  // SSE 进度：parsing / 入库中 时打开；done/failed → 刷新
  const [progress, setProgress] = useState<ProgressEvent | null>(null);
  const [committing, setCommitting] = useState(false);
  const busy = batch.status === "parsing" || committing;

  useEffect(() => {
    suggested.current = false;
    setPromptCol("");
    setSystemCol("");
    setMetaCols([]);
    setIncludeUnmapped(false);
    setCommitting(false);
    setProgress(null);
  }, [batch.id]);

  useEffect(() => {
    if (!busy) return;
    const stream = streamImportProgress(batch.id, (type, data) => {
      if (type === "done" || type === "failed") {
        setProgress(data);
        setCommitting(false);
        onInvalidated();
        if (type === "done") {
          showToast(
            "ok",
            data.phase === "parse"
              ? `解析完成：共 ${data.total_rows ?? "?"} 行`
              : `入库完成：成功 ${data.success ?? 0} · 跳过 ${data.skipped ?? 0} · 失败 ${data.failed ?? 0}`,
          );
        } else {
          showToast("err", String(data.message ?? "任务失败"));
        }
      } else {
        setProgress((p) => ({ ...p, ...data }));
      }
    });
    // 兜底轮询：SSE 断线时仍能感知终态
    const timer = window.setInterval(onInvalidated, 2000);
    return () => {
      stream.close();
      window.clearInterval(timer);
    };
  }, [busy, batch.id, onInvalidated, showToast]);

  // 列探测完成后自动建议 prompt 列
  const columns = previewQuery.data?.columns ?? [];
  useEffect(() => {
    if (isPreview && columns.length > 0 && !suggested.current && !promptCol) {
      suggested.current = true;
      setPromptCol(suggestPromptColumn(columns));
    }
  }, [isPreview, columns, promptCol]);

  const commitMut = useMutation({
    mutationFn: () =>
      api.commitImport(batch.id, {
        mapping: {
          prompt: promptCol || undefined,
          system_prompt: systemCol || undefined,
          metadata: metaCols.length ? metaCols : undefined,
          include_unmapped: includeUnmapped,
        },
        dedup_policy: dedupPolicy,
        error_policy: errorPolicy,
        max_prompt_chars: maxChars ? Number(maxChars) : null,
      }),
    onSuccess: () => {
      setCommitting(true);
      showToast("ok", "已提交入库，进度实时更新");
    },
    onError: (e: Error) => showToast("err", e.message),
  });

  const rollbackMut = useMutation({
    mutationFn: () => api.rollbackImport(batch.id, rollbackForce),
    onSuccess: (r) => {
      showToast("ok", `批次已回滚，删除 ${r.deleted_records} 条记录`);
      setRollbackOpen(false);
      onInvalidated();
    },
    onError: (e: Error) => showToast("err", e.message),
  });

  const canRollback = ["committed", "failed", "preview"].includes(batch.status);

  return (
    <div className="flex-1 overflow-y-auto px-6 py-4 space-y-4">
      {/* 头部：文件名 + 状态 + 统计 */}
      <div className="card">
        <div className="flex items-center gap-3 flex-wrap">
          <span className="font-medium text-slate-100">
            {batch.source_filename}
          </span>
          <StatusTag status={batch.status} />
          <span className="text-[11px] text-slate-500">
            {batch.source_format.toUpperCase()}
            {batch.encoding ? ` · ${batch.encoding}` : ""} · #{batch.id}
          </span>
          <div className="ml-auto flex items-center gap-1.5">
            <StatChip label="总行" value={batch.total_rows} />
            <StatChip label="入库" value={batch.success_rows} />
            <StatChip label="跳过" value={batch.skipped_rows} />
            <StatChip label="失败" value={batch.failed_rows} />
          </div>
        </div>
        {batch.error && (
          <div className="mt-3 text-xs text-rose-300 bg-rose-950/50 border border-rose-900 rounded-lg px-3 py-2">
            {batch.error}
          </div>
        )}
        {busy && progress && (
          <div className="mt-3">
            <ProgressBar
              processed={Number(progress.processed ?? 0)}
              total={Number(progress.total ?? batch.total_rows ?? 0)}
              label={
                progress.phase === "commit" ? "入库中…" : "解析中…"
              }
            />
          </div>
        )}
        {batch.status === "parsing" && !progress && (
          <div className="mt-3">
            <Spinner label="正在解析文件…" />
          </div>
        )}
      </div>

      {/* 预览 */}
      {previewQuery.data && (isPreview || batch.status === "committed") && (
        <div className="card">
          <div className="text-sm font-medium text-slate-200 mb-2">
            预览（前 {previewQuery.data.samples.length} 条样例）
          </div>
          <div className="flex items-center gap-1.5 flex-wrap mb-3">
            <StatChip label="总行" value={previewQuery.data.total_rows} />
            <StatChip label="空行" value={previewQuery.data.empty_rows} />
            <StatChip label="坏行" value={previewQuery.data.bad_rows} />
            <StatChip label="整行重复" value={previewQuery.data.dup_rows} />
            <StatChip
              label="大小"
              value={`${(previewQuery.data.file_size / 1024).toFixed(1)} KB`}
            />
          </div>
          {previewQuery.data.columns.length > 0 && (
            <div className="text-[11px] text-slate-500 mb-2">
              列：{previewQuery.data.columns.join(" · ")}
            </div>
          )}
          <div className="grid gap-2 md:grid-cols-2">
            {previewQuery.data.samples.map((s, i) => (
              <div
                key={i}
                className="bg-slate-950/60 border border-slate-800 rounded-lg px-3 py-2 max-h-32 overflow-y-auto"
              >
                <div className="text-[10px] text-slate-600 mb-1">
                  行 {s.row}
                </div>
                <SampleView data={s.data} />
              </div>
            ))}
          </div>
        </div>
      )}

      {/* 映射配置 + 入库（仅 preview 态） */}
      {isPreview && (
        <div className="card">
          <div className="text-sm font-medium text-slate-200 mb-3">
            字段映射与策略（设计书 §5.3）
          </div>
          {batch.source_format === "txt" ? (
            <p className="text-xs text-slate-500">
              TXT 格式：每行即一条 prompt，无需映射。
            </p>
          ) : previewQuery.isLoading ? (
            <Spinner label="加载列信息…" />
          ) : (
            <div className="space-y-3">
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                <div>
                  <label className="label">prompt 列 *</label>
                  <select
                    className="input"
                    value={promptCol}
                    onChange={(e) => setPromptCol(e.target.value)}
                  >
                    <option value="">（请选择）</option>
                    {columns.map((c) => (
                      <option key={c} value={c}>
                        {c}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className="label">system prompt 列（可选）</label>
                  <select
                    className="input"
                    value={systemCol}
                    onChange={(e) => setSystemCol(e.target.value)}
                  >
                    <option value="">（不映射）</option>
                    {columns.map((c) => (
                      <option key={c} value={c}>
                        {c}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
              {columns.length > 0 && (
                <div>
                  <label className="label">metadata 列（多选，合并进 metadata_json）</label>
                  <div className="flex flex-wrap gap-2">
                    {columns.map((c) => (
                      <label
                        key={c}
                        className={`tag cursor-pointer border ${
                          metaCols.includes(c)
                            ? "bg-cyan-900/60 text-cyan-200 border-cyan-700"
                            : "bg-slate-800 text-slate-400 border-slate-700"
                        }`}
                      >
                        <input
                          type="checkbox"
                          className="hidden"
                          checked={metaCols.includes(c)}
                          onChange={(e) =>
                            setMetaCols((prev) =>
                              e.target.checked
                                ? [...prev, c]
                                : prev.filter((x) => x !== c),
                            )
                          }
                        />
                        {c}
                      </label>
                    ))}
                  </div>
                  <label className="flex items-center gap-2 mt-2 text-xs text-slate-400 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={includeUnmapped}
                      onChange={(e) => setIncludeUnmapped(e.target.checked)}
                    />
                    未映射列也一并写入 metadata
                  </label>
                </div>
              )}
              <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                <div>
                  <label className="label">重复处理（项目内 prompt 去重）</label>
                  <select
                    className="input"
                    value={dedupPolicy}
                    onChange={(e) =>
                      setDedupPolicy(e.target.value as typeof dedupPolicy)
                    }
                  >
                    <option value="skip">skip · 跳过重复</option>
                    <option value="overwrite">overwrite · 覆盖（无响应时）</option>
                    <option value="mark">mark · 保留并标记</option>
                  </select>
                </div>
                <div>
                  <label className="label">错误行策略</label>
                  <select
                    className="input"
                    value={errorPolicy}
                    onChange={(e) =>
                      setErrorPolicy(e.target.value as typeof errorPolicy)
                    }
                  >
                    <option value="record_and_continue">
                      record_and_continue · 记录并继续
                    </option>
                    <option value="fail_fast">fail_fast · 立即中止并回滚</option>
                  </select>
                </div>
                <div>
                  <label className="label">prompt 长度上限（留空 = 全局默认）</label>
                  <input
                    className="input"
                    type="number"
                    min={1}
                    value={maxChars}
                    onChange={(e) => setMaxChars(e.target.value)}
                    placeholder="32768"
                  />
                </div>
              </div>
              <div className="flex items-center gap-2 pt-1">
                <button
                  className="btn-primary"
                  disabled={!promptCol && batch.source_format !== "txt"}
                  onClick={() => commitMut.mutate()}
                >
                  {commitMut.isPending ? "提交中…" : "确认入库"}
                </button>
                <span className="text-[11px] text-slate-600">
                  入库为后台任务，可离开本页；进度经 SSE 实时推送。
                </span>
              </div>
            </div>
          )}
        </div>
      )}

      {/* 结果与操作 */}
      {(batch.status === "committed" || batch.status === "failed") && (
        <div className="card">
          <div className="text-sm font-medium text-slate-200 mb-2">
            入库结果
          </div>
          <div className="flex items-center gap-2 flex-wrap">
            {batch.has_error_report && (
              <button
                className="btn-ghost !py-1 text-xs"
                onClick={() =>
                  api
                    .download(
                      `/imports/${batch.id}/errors`,
                      `errors_b${batch.id}.csv`,
                    )
                    .catch((e: Error) => showToast("err", e.message))
                }
              >
                ⬇ 下载错误报告（CSV）
              </button>
            )}
            {canRollback && (
              <button
                className="btn-danger !py-1 text-xs"
                onClick={() => setRollbackOpen(true)}
              >
                回滚此批次
              </button>
            )}
          </div>
        </div>
      )}

      {rollbackOpen && (
        <ConfirmModal
          title="回滚导入批次"
          danger
          busy={rollbackMut.isPending}
          message={
            `确定回滚批次 #${batch.id}（${batch.source_filename}）？\n` +
            "默认仅删除该批次中「待收集（pending）」的记录；已收集/失败的记录保留。"
          }
          confirmLabel="回滚"
          onConfirm={() => rollbackMut.mutate()}
          onClose={() => setRollbackOpen(false)}
        />
      )}
    </div>
  );
}

// ── 主页面 ──

export default function ImportPage({
  project,
  showToast,
  onGoProjects,
}: WorkflowPageProps) {
  const queryClient = useQueryClient();
  const fileRef = useRef<HTMLInputElement>(null);
  const [selectedBatchId, setSelectedBatchId] = useState<number | null>(null);
  const [qgenOpen, setQgenOpen] = useState(false);

  const batchesQuery = useQuery({
    queryKey: ["imports", project?.id],
    queryFn: () => api.listImports(project!.id),
    enabled: !!project,
    refetchInterval: (q) =>
      (q.state.data ?? []).some(
        (b) => b.status === "parsing" || b.status === "preview",
      )
        ? 3000
        : false,
  });

  const batches = useMemo(() => batchesQuery.data ?? [], [batchesQuery.data]);
  const selected =
    batches.find((b) => b.id === selectedBatchId) ?? batches[0] ?? null;

  // useCallback 稳定引用：BatchDetail 的 SSE effect 依赖 onInvalidated，
  // 若每次渲染重建会导致解析/入库期间进度流反复断连重连。
  const invalidate = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ["imports"] });
    void queryClient.invalidateQueries({ queryKey: ["import-preview"] });
    void queryClient.invalidateQueries({ queryKey: ["projects"] });
  }, [queryClient]);

  // AI 出题自动入库完成 → 选中新批次（稳定引用，供 QgenModal effect 依赖）
  const handleAutoImported = useCallback((batchId: number) => {
    setSelectedBatchId(batchId);
  }, []);

  const uploadMut = useMutation({
    mutationFn: async (file: File) => {
      const buf = await file.arrayBuffer();
      return api.createImport(project!.id, file.name, buf);
    },
    onSuccess: (batch) => {
      setSelectedBatchId(batch.id);
      invalidate();
      showToast("ok", `已上传 ${batch.source_filename}，正在解析…`);
    },
    onError: (e: Error) => showToast("err", e.message),
  });

  if (!project) {
    return (
      <EmptyState
        icon="📥"
        title="尚未选择项目"
        desc="导入题集需要先创建或选择一个项目。"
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
        title="题集导入"
        desc={`项目：${project.name} · 上传 CSV / TXT / JSONL / JSON，或用 🪄 AI 出题生成（设计书 §5）`}
      >
        <div className="flex items-center gap-1">
          <span className="text-[11px] text-slate-500 mr-1">模板：</span>
          {(["csv", "txt", "jsonl"] as const).map((fmt) => (
            <button
              key={fmt}
              className="btn-ghost !py-1 text-xs"
              onClick={() =>
                api.templateDownload(fmt).catch((e: Error) => showToast("err", e.message))
              }
            >
              {fmt}
            </button>
          ))}
        </div>
        <input
          ref={fileRef}
          type="file"
          accept=".csv,.txt,.jsonl,.json"
          className="hidden"
          onChange={(e) => {
            const f = e.target.files?.[0];
            if (f) uploadMut.mutate(f);
            e.target.value = "";
          }}
        />
        <button
          className="btn-ghost"
          onClick={() => setQgenOpen(true)}
          title="用自然语言描述需求，教师模型生成题目并自动入库"
        >
          🪄 AI 出题
        </button>
        <button
          className="btn-primary"
          disabled={uploadMut.isPending}
          onClick={() => fileRef.current?.click()}
        >
          {uploadMut.isPending ? "上传中…" : "＋ 选择文件导入"}
        </button>
      </PageHeader>

      <div className="flex-1 flex overflow-hidden">
        {/* 左：批次列表 */}
        <div className="w-72 shrink-0 border-r border-slate-800 overflow-y-auto p-3 space-y-2">
          <div className="text-xs text-slate-500 px-1">导入批次</div>
          {batchesQuery.isLoading && <Spinner />}
          {!batchesQuery.isLoading && batches.length === 0 && (
            <div className="text-xs text-slate-600 px-1 py-4 leading-relaxed">
              暂无批次。
              <br />
              点击右上角「选择文件导入」上传题集（csv / txt / jsonl / json），
              <br />
              或「🪄 AI 出题」用一句话生成题集。
            </div>
          )}
          {batches.map((b) => (
            <button
              key={b.id}
              onClick={() => setSelectedBatchId(b.id)}
              className={`w-full text-left rounded-lg border px-3 py-2 cursor-pointer transition-colors ${
                selected?.id === b.id
                  ? "bg-cyan-950/40 border-cyan-800"
                  : "bg-slate-900/50 border-slate-800 hover:border-slate-700"
              }`}
            >
              <div className="flex items-center gap-2">
                <span className="text-xs text-slate-200 truncate flex-1">
                  {b.source_filename}
                </span>
                <StatusTag status={b.status} />
              </div>
              <div className="text-[10px] text-slate-500 mt-1">
                {b.total_rows.toLocaleString()} 行 · 入库 {b.success_rows} ·
                跳过 {b.skipped_rows} · 失败 {b.failed_rows}
              </div>
            </button>
          ))}
        </div>

        {/* 右：批次详情 */}
        {selected ? (
          <BatchDetail
            key={selected.id}
            batch={selected}
            onInvalidated={invalidate}
            showToast={showToast}
          />
        ) : (
          <EmptyState
            icon="📥"
            title="选择或上传一个批次"
            desc="上传题集文件后，在此预览样例、配置字段映射并确认入库。"
          />
        )}
      </div>

      {/* AI 出题生成弹窗（自然语言 → 教师模型出题 → 自动入库） */}
      {qgenOpen && (
        <QgenModal
          projectId={project.id}
          onClose={() => setQgenOpen(false)}
          showToast={showToast}
          onAutoImported={handleAutoImported}
        />
      )}
    </div>
  );
}