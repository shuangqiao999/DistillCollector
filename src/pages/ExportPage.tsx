import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, streamExportProgress } from "../api";
import type {
  ExportFiltersInput,
  ExportJob,
  ExportPreview,
  GateStats,
  ProgressEvent,
} from "../types";
import type { WorkflowPageProps } from "../workflow";
import {
  EmptyState,
  Modal,
  PageHeader,
  Spinner,
  StatChip,
  StatusTag,
} from "../components";

// ── manifest 查看 ──

function ManifestModal({
  jobId,
  onClose,
}: {
  jobId: number;
  onClose: () => void;
}) {
  const [text, setText] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    api
      .getExportFileText(jobId, "manifest.json")
      .then((t) => alive && setText(t))
      .catch((e: Error) => alive && setErr(e.message));
    return () => {
      alive = false;
    };
  }, [jobId]);

  let parsed: Record<string, unknown> | null = null;
  try {
    parsed = text ? (JSON.parse(text) as Record<string, unknown>) : null;
  } catch {
    parsed = null;
  }

  return (
    <Modal title={`manifest.json（任务 #${jobId}）`} onClose={onClose} wide>
      {err && <div className="text-xs text-rose-400">{err}</div>}
      {!err && text === null && <Spinner />}
      {parsed && (
        <div className="space-y-3 text-xs">
          <div className="grid grid-cols-2 gap-2">
            {(
              [
                ["项目", parsed.project_name],
                ["教师模型", parsed.teacher_model],
                ["创建时间", parsed.created_at],
                ["总行数", parsed.total_rows],
              ] as Array<[string, unknown]>
            ).map(([k, v]) => (
              <div key={k} className="bg-slate-950/60 border border-slate-800 rounded-lg px-3 py-2">
                <div className="text-slate-500">{k}</div>
                <div className="text-slate-200 truncate">{String(v ?? "—")}</div>
              </div>
            ))}
          </div>
          {Array.isArray(parsed.files) && (
            <div>
              <div className="label">文件（sha256）</div>
              <div className="space-y-1">
                {(parsed.files as Array<Record<string, unknown>>).map((f) => (
                  <div
                    key={String(f.name)}
                    className="bg-slate-950/40 border border-slate-800/60 rounded-lg px-2.5 py-1.5 flex items-center gap-2"
                  >
                    <span className="text-slate-200">{String(f.name)}</span>
                    <span className="text-slate-500">{String(f.rows)} 行</span>
                    <span className="text-slate-600 truncate font-mono text-[10px] ml-auto" title={String(f.sha256)}>
                      {String(f.sha256).slice(0, 16)}…
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}
          {!!parsed.gates && (
            <div>
              <div className="label">门禁统计</div>
              <pre className="text-[11px] text-slate-300 bg-slate-950/60 border border-slate-800 rounded-lg px-3 py-2 overflow-x-auto">
                {JSON.stringify(parsed.gates, null, 2)}
              </pre>
            </div>
          )}
          {(parsed.scoring as Record<string, unknown> | undefined)?.enabled ===
            true && (
            <div>
              <div className="label">LLM 裁判评分</div>
              <pre className="text-[11px] text-slate-300 bg-slate-950/60 border border-slate-800 rounded-lg px-3 py-2 overflow-x-auto">
                {JSON.stringify(parsed.scoring, null, 2)}
              </pre>
            </div>
          )}
          {((parsed.split as Record<string, unknown> | undefined)?.enabled === true) && (
            <div>
              <div className="label">数据集划分</div>
              <pre className="text-[11px] text-slate-300 bg-slate-950/60 border border-slate-800 rounded-lg px-3 py-2 overflow-x-auto">
                {JSON.stringify(parsed.split, null, 2)}
              </pre>
            </div>
          )}
        </div>
      )}
    </Modal>
  );
}

// ── 门禁预览卡片 ──

function GatePreview({
  gates,
  split,
  scoring,
}: {
  gates: GateStats;
  split: Record<string, number>;
  scoring?: ExportPreview["scoring"];
}) {
  const piiTotal = Object.values(gates.pii.policy_hits).reduce((a, b) => a + b, 0);
  return (
    <div className="card">
      <div className="text-sm font-medium text-slate-200 mb-2">门禁预览（dry-run）</div>
      <div className="flex items-center gap-1.5 flex-wrap mb-2">
        <StatChip label="符合" value={gates.eligible} />
        <StatChip label="格式剔除" value={gates.format_dropped} />
        <StatChip label="过短" value={gates.too_short} />
        <StatChip label="驳回剔除" value={gates.rejected_excluded} />
        <StatChip label="未抽检剔除" value={gates.unreviewed_excluded} />
        <StatChip label="标签剔除" value={gates.tag_dropped} />
        <StatChip label="PII 命中" value={piiTotal} />
        <StatChip label="PII 剔除" value={gates.pii.dropped} />
        <StatChip label="去重剔除" value={gates.dedup_removed} />
        <StatChip label="最终导出" value={gates.final} className="!border-cyan-800 !text-cyan-300" />
      </div>
      {scoring?.enabled && (
        <div className="text-[11px] text-amber-300/90 mb-2">
          ⚖ 评分门禁已启用：阈值 {scoring.score_min} 分，
          {scoring.candidates} 条候选将调用裁判 {scoring.judge_model}
          {scoring.self_judging && "（自评分）"}
          （预览不实际调用；实际调用量取决于评分缓存命中）。
        </div>
      )}
      {gates.final === 0 ? (
        <div className="text-xs text-amber-400">
          当前筛选下没有可导出的记录——请放宽条件（如包含未抽检、降低最小响应长度）。
        </div>
      ) : (
        split && Object.keys(split).length > 0 && (
          <div className="text-[11px] text-slate-500">
            预计划分：
            {Object.entries(split)
              .map(([k, v]) => ` ${k}=${v}`)
              .join(" ·")}
          </div>
        )
      )}
    </div>
  );
}

// ── 主页面 ──

export default function ExportPage({
  project,
  showToast,
  onGoProjects,
}: WorkflowPageProps) {
  const queryClient = useQueryClient();
  const [filters, setFilters] = useState<ExportFiltersInput>({
    min_response_chars: 0,
    include_unreviewed: true,
    exclude_rejected: true,
    dedup_responses: true,
    pii_policy: "mask",
    val_ratio: 0,
    test_ratio: 0,
    seed: 42,
    score_min: null, // 评分门禁默认关闭
    judge_source: "auto", // 自动：有全局裁判用裁判，否则教师自评
    judge_concurrency: 3,
  });
  const [tag, setTag] = useState("");
  const [preview, setPreview] = useState<ExportPreview | null>(null);
  const [activeJob, setActiveJob] = useState<ExportJob | null>(null);
  const [progress, setProgress] = useState<ProgressEvent | null>(null);
  const [manifestJobId, setManifestJobId] = useState<number | null>(null);
  // 全局裁判配置（judge_source=global 时展示已配置模型；未配置给出引导）
  const judgeSettingsQuery = useQuery({
    queryKey: ["judge-settings"],
    queryFn: api.getJudgeSettings,
    retry: 1,
  });

  const projectId = project?.id ?? 0;

  const exportsQuery = useQuery({
    queryKey: ["exports", projectId],
    queryFn: () => api.listExports(projectId),
    enabled: !!project,
    refetchInterval: (q) =>
      (q.state.data ?? []).some((j) => j.status === "running") ? 1500 : false,
  });

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ["exports", projectId] });
    void queryClient.invalidateQueries({ queryKey: ["projects"] });
  };

  // 活动任务进度流（SSE + 轮询兜底）
  useEffect(() => {
    if (!activeJob || activeJob.status !== "running" || !project) return;
    setProgress(null);
    const stream = streamExportProgress(project.id, activeJob.id, (type, data) => {
      if (type === "done" || type === "failed") {
        setProgress(data);
        invalidate();
        if (type === "done") {
          showToast("ok", `导出完成：${data.rows ?? 0} 行`);
        } else {
          showToast("err", String(data.message ?? "导出失败"));
        }
        setActiveJob(null);
      } else {
        setProgress((p) => ({ ...p, ...data }));
      }
    });
    const timer = window.setInterval(invalidate, 3000);
    return () => {
      stream.close();
      window.clearInterval(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeJob?.id, project?.id]);

  const previewMut = useMutation({
    mutationFn: () => api.previewExport(projectId, { ...filters, ...(tag ? { tag } : {}) }),
    onSuccess: (r) => setPreview(r),
    onError: (e: Error) => showToast("err", e.message),
  });

  const exportMut = useMutation({
    mutationFn: () => api.createExport(projectId, { ...filters, ...(tag ? { tag } : {}) }),
    onSuccess: (job) => {
      showToast("ok", `导出任务 #${job.id} 已创建`);
      setActiveJob(job);
      invalidate();
    },
    onError: (e: Error) => showToast("err", e.message),
  });

  const jobs = exportsQuery.data ?? [];
  const runningJob = jobs.find((j) => j.status === "running");

  // SSE 断线兜底：任务已在列表中出现且不再是 running（轮询感知）但本地
  // activeJob 仍是 running 时，同步清除进度卡——避免停留在「导出进行中」
  // 假象。列表尚未包含新任务（jobs 未刷新）时不清除。
  useEffect(() => {
    if (activeJob && activeJob.status === "running") {
      const mine = jobs.find((j) => j.id === activeJob.id);
      if (mine && mine.status !== "running") {
        setActiveJob(null);
        setProgress(null);
      }
    }
  }, [jobs, activeJob]);

  const set = <K extends keyof ExportFiltersInput>(key: K, value: ExportFiltersInput[K]) =>
    setFilters((f) => ({ ...f, [key]: value }));

  if (!project) {
    return (
      <EmptyState
        icon="📤"
        title="尚未选择项目"
        desc="导出蒸馏数据集需要先创建或选择一个项目。"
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
        title="导出"
        desc={`项目：${project.name} · 质量门禁 → messages JSONL + manifest（设计书 §9）`}
      />

      <div className="flex-1 overflow-y-auto px-6 py-4 space-y-4">
        {/* 导出筛选 */}
        <div className="card">
          <div className="text-sm font-medium text-slate-200 mb-3">导出筛选</div>
          <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
            <div>
              <label className="label">最小响应长度</label>
              <input
                className="input !py-1 text-xs"
                type="number"
                min={0}
                value={filters.min_response_chars ?? 0}
                onChange={(e) => set("min_response_chars", Number(e.target.value) || 0)}
              />
            </div>
            <div>
              <label className="label">PII 脱敏</label>
              <select
                className="input !py-1 text-xs"
                value={filters.pii_policy}
                onChange={(e) => set("pii_policy", e.target.value as ExportFiltersInput["pii_policy"])}
              >
                <option value="mask">mask（替换占位符）</option>
                <option value="drop">drop（整条剔除）</option>
                <option value="off">off（不过滤）</option>
              </select>
            </div>
            <div>
              <label className="label">metadata 标签（key=value）</label>
              <input
                className="input !py-1 text-xs"
                placeholder="如 subject=math"
                value={tag}
                onChange={(e) => setTag(e.target.value)}
              />
            </div>
            <div className="grid grid-cols-3 gap-2">
              <div>
                <label className="label">val 比例</label>
                <input
                  className="input !py-1 text-xs"
                  type="number"
                  min={0}
                  max={0.9}
                  step={0.05}
                  value={filters.val_ratio ?? 0}
                  onChange={(e) => set("val_ratio", Number(e.target.value) || 0)}
                />
              </div>
              <div>
                <label className="label">test 比例</label>
                <input
                  className="input !py-1 text-xs"
                  type="number"
                  min={0}
                  max={0.9}
                  step={0.05}
                  value={filters.test_ratio ?? 0}
                  onChange={(e) => set("test_ratio", Number(e.target.value) || 0)}
                />
              </div>
              <div>
                <label className="label">seed</label>
                <input
                  className="input !py-1 text-xs"
                  type="number"
                  value={filters.seed ?? 42}
                  onChange={(e) => set("seed", Number(e.target.value) || 0)}
                />
              </div>
            </div>
          </div>
          <div className="flex items-center gap-4 mt-3 flex-wrap">
            {(
              [
                ["include_unreviewed", "包含未抽检"],
                ["exclude_rejected", "剔除已驳回"],
                ["dedup_responses", "响应去重"],
              ] as Array<[keyof ExportFiltersInput, string]>
            ).map(([key, label]) => (
              <label key={key} className="flex items-center gap-1.5 text-xs text-slate-300 cursor-pointer">
                <input
                  type="checkbox"
                  checked={filters[key] !== false}
                  onChange={(e) => set(key, e.target.checked as ExportFiltersInput[typeof key])}
                />
                {label}
              </label>
            ))}
            <div className="ml-auto flex items-center gap-2">
              <button
                className="btn-ghost"
                disabled={previewMut.isPending}
                onClick={() => previewMut.mutate()}
              >
                {previewMut.isPending ? "预览中…" : "预览门禁"}
              </button>
              <button
                className="btn-primary"
                disabled={exportMut.isPending || !!runningJob}
                onClick={() => exportMut.mutate()}
                title={runningJob ? "已有导出任务在运行" : ""}
              >
                {exportMut.isPending ? "创建中…" : runningJob ? "导出进行中…" : "📤 开始导出"}
              </button>
            </div>
          </div>
          {(previewMut.isError || exportMut.isError) && (
            <div className="text-xs text-rose-400 mt-2">
              {String(((previewMut.error || exportMut.error) as Error)?.message)}
            </div>
          )}
        </div>

        {/* LLM 裁判评分门禁（大规模数据的自动质检层；人工只抽检边界样本） */}
        <div className="card">
          <div className="flex items-center gap-3 mb-2">
            <label className="flex items-center gap-1.5 text-sm font-medium text-slate-200 cursor-pointer">
              <input
                type="checkbox"
                checked={filters.score_min != null}
                onChange={(e) =>
                  set("score_min", e.target.checked ? 7 : null)
                }
              />
              ⚖ LLM 裁判评分门禁
            </label>
            <span className="text-[11px] text-slate-500">
              裁判模型按 0-10 给教师响应打分，低于阈值自动剔除
            </span>
          </div>

          {filters.score_min != null && (
            <div className="space-y-3">
              <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                <div>
                  <label className="label">评分阈值（低于剔除）</label>
                  <input
                    className="input !py-1 text-xs"
                    type="number"
                    min={0}
                    max={10}
                    step={0.5}
                    value={filters.score_min}
                    onChange={(e) =>
                      set("score_min", Math.min(10, Math.max(0, Number(e.target.value) || 0)))
                    }
                  />
                </div>
                <div>
                  <label className="label">裁判来源</label>
                  <select
                    className="input !py-1 text-xs"
                    value={filters.judge_source}
                    onChange={(e) =>
                      set("judge_source", e.target.value as ExportFiltersInput["judge_source"])
                    }
                  >
                    <option value="auto">自动（推荐）</option>
                    <option value="teacher">项目教师模型（强制自评分）</option>
                    <option value="custom">自定义端点</option>
                  </select>
                </div>
                <div>
                  <label className="label">并发数（1-10）</label>
                  <input
                    className="input !py-1 text-xs"
                    type="number"
                    min={1}
                    max={10}
                    value={filters.judge_concurrency ?? 3}
                    onChange={(e) =>
                      set(
                        "judge_concurrency",
                        Math.min(10, Math.max(1, Number(e.target.value) || 3)),
                      )
                    }
                  />
                </div>
                {filters.judge_source === "auto" && (
                  <div>
                    <label className="label">自动解析结果</label>
                    <div className="text-xs text-slate-300 py-1 truncate">
                      {judgeSettingsQuery.data?.model ? (
                        <>
                          将使用全局裁判：{judgeSettingsQuery.data.model}
                          <span className="text-slate-500">
                            {" "}· {judgeSettingsQuery.data.base_url}
                          </span>
                        </>
                      ) : (
                        <span className="text-amber-400/90">
                          未配置全局裁判 → 使用项目教师模型（自评分）
                        </span>
                      )}
                    </div>
                  </div>
                )}
              </div>

              {filters.judge_source === "custom" && (
                <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                  <div>
                    <label className="label">裁判端点</label>
                    <input
                      className="input !py-1 text-xs"
                      placeholder="如：https://api.example.com/v1"
                      value={filters.judge_endpoint ?? ""}
                      onChange={(e) => set("judge_endpoint", e.target.value)}
                    />
                  </div>
                  <div>
                    <label className="label">裁判模型</label>
                    <input
                      className="input !py-1 text-xs"
                      placeholder="模型名"
                      value={filters.judge_model ?? ""}
                      onChange={(e) => set("judge_model", e.target.value)}
                    />
                  </div>
                  <div>
                    <label className="label">API Key（可选，只写不保存）</label>
                    <input
                      className="input !py-1 text-xs"
                      type="password"
                      placeholder="留空 = 项目/全局已存 Key"
                      value={filters.judge_api_key ?? ""}
                      onChange={(e) => set("judge_api_key", e.target.value)}
                    />
                  </div>
                </div>
              )}

              <p className="text-[11px] text-slate-500 leading-relaxed">
                {filters.judge_source === "auto" &&
                  "自动：已配置全局裁判则用裁判评分（运动员 ≠ 裁判）；未配置则回退项目教师模型自评——单模型本地用户零配置可用。"}
                {filters.judge_source === "teacher" &&
                  "强制自评分：模型倾向给自己生成的内容打高分（标准偏宽）——有条件时建议改用自动或自定义端点。"}
                {filters.judge_source === "custom" &&
                  "评分按裁判模型缓存：同一裁判对同一记录不重复调用；更换裁判模型会自动重评。"}
                裁判调用失败的记录保留不剔除（计入 manifest 告警），防止网络故障静默删数据。
              </p>
            </div>
          )}
        </div>

        {/* 门禁预览 */}
        {preview && (
          <GatePreview
            gates={preview.gates}
            split={preview.split}
            scoring={preview.scoring}
          />
        )}

        {/* 活动任务进度 */}
        {(activeJob || runningJob) && (
          <div className="card">
            <div className="flex items-center gap-3 mb-2">
              <span className="text-sm font-medium text-slate-200">导出进行中…</span>
              <Spinner label="" />
              {progress?.phase && (
                <span className="text-[11px] text-slate-500">
                  阶段：{String(progress.phase)}
                </span>
              )}
            </div>
            <div className="text-[11px] text-slate-500">
              门禁 → 裁判评分（如启用）→ 划分 → 写 JSONL → manifest，完成后自动刷新下方列表。
            </div>
          </div>
        )}

        {/* 导出任务列表 */}
        <div className="card !p-0 overflow-hidden">
          <div className="px-4 py-2.5 border-b border-slate-800 text-sm font-medium text-slate-200">
            导出历史（{jobs.length}）
          </div>
          {exportsQuery.isLoading && <Spinner />}
          {!exportsQuery.isLoading && jobs.length === 0 && (
            <div className="text-center text-xs text-slate-600 py-10">
              还没有导出记录。设置筛选条件后点「开始导出」。
            </div>
          )}
          {jobs.length > 0 && (
            <table className="w-full text-xs">
              <thead>
                <tr className="text-left text-slate-500 border-b border-slate-800">
                  <th className="px-3 py-2 font-normal w-12">#</th>
                  <th className="px-3 py-2 font-normal w-20">状态</th>
                  <th className="px-3 py-2 font-normal w-16">行数</th>
                  <th className="px-3 py-2 font-normal">产物</th>
                  <th className="px-3 py-2 font-normal w-40">创建时间</th>
                  <th className="px-3 py-2 font-normal w-24" />
                </tr>
              </thead>
              <tbody>
                {jobs.map((j) => (
                  <tr key={j.id} className="border-b border-slate-800/50 hover:bg-slate-800/30">
                    <td className="px-3 py-2 text-slate-600">{j.id}</td>
                    <td className="px-3 py-2">
                      <StatusTag status={j.status} />
                    </td>
                    <td className="px-3 py-2 text-slate-300">{j.row_count}</td>
                    <td className="px-3 py-2 max-w-0">
                      <div className="flex items-center gap-1.5 flex-wrap">
                        {j.status === "failed" && j.error && (
                          <span className="text-rose-400 truncate" title={j.error}>
                            ✗ {j.error}
                          </span>
                        )}
                        {j.status === "completed" &&
                          j.files.map((f) => (
                            <button
                              key={f}
                              className="btn-ghost !py-0.5 text-[11px]"
                              onClick={() =>
                                api
                                  .downloadExportFile(j.id, f)
                                  .catch((e: Error) => showToast("err", e.message))
                              }
                              title={`下载 ${f}`}
                            >
                              ⬇ {f}
                            </button>
                          ))}
                      </div>
                    </td>
                    <td className="px-3 py-2 text-slate-600">
                      {j.created_at ? new Date(j.created_at).toLocaleString() : ""}
                    </td>
                    <td className="px-3 py-2 text-right">
                      {j.manifest_path && (
                        <button
                          className="btn-ghost !py-0.5 text-[11px]"
                          onClick={() => setManifestJobId(j.id)}
                        >
                          manifest
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </div>

      {manifestJobId !== null && (
        <ManifestModal jobId={manifestJobId} onClose={() => setManifestJobId(null)} />
      )}
    </div>
  );
}