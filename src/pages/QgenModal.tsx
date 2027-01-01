// ── AI 出题生成弹窗（题集来源扩展：自然语言 → 教师模型出题 → CSV → 自动入库）──
//
// 流程：需求输入 → 解析为可编辑计划（确认卡片）→ 后台分批生成（进度/取消）
// → 结果（自动入库提示 / CSV 下载）。原始需求随任务留痕，可追溯。

import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, streamQgenProgress } from "../api";
import type { ProgressEvent, QgenJob, QgenPlan, QgenTopic } from "../types";
import { Modal, Spinner } from "../components";

const EXAMPLES = [
  "生成 100 道高中数学解答题，难度易30% 中50% 难20%，覆盖函数、导数、概率",
  "出 50 道初中物理选择题，重点考力学，难度偏易",
  "生成 20 道小学三年级数学应用题，贴近日常生活场景",
];

type Stage = "input" | "plan" | "running" | "result";

// qgen 进度事件的数值字段（ProgressEvent 索引签名为 unknown，需显式类型）
interface QgenProgress {
  generated?: number;
  dup_dropped?: number;
  failed_batches?: number;
  done_batches?: number;
  total_batches?: number;
}

interface PlanDraft {
  total: number;
  subject: string;
  style: string;
  extra: string;
  topics: QgenTopic[];
  difficulty: { 易: number; 中: number; 难: number };
}

function planToDraft(p: QgenPlan): PlanDraft {
  return {
    total: p.total,
    subject: p.subject,
    style: p.style,
    extra: p.extra,
    topics: (p.topics ?? []).map((t) => ({ name: t.name, count: t.count })),
    difficulty: {
      易: p.difficulty?.易 ?? 30,
      中: p.difficulty?.中 ?? 50,
      难: p.difficulty?.难 ?? 20,
    },
  };
}

const inputCls = "input !py-1.5 text-xs";

export default function QgenModal({
  projectId,
  onClose,
  showToast,
  onAutoImported,
}: {
  projectId: number;
  onClose: () => void;
  showToast: (kind: "ok" | "err", text: string) => void;
  onAutoImported?: (batchId: number) => void; // 自动入库完成 → 选中该批次
}) {
  const queryClient = useQueryClient();
  const [stage, setStage] = useState<Stage>("input");
  const [requestText, setRequestText] = useState("");
  const [draft, setDraft] = useState<PlanDraft | null>(null);
  const [job, setJob] = useState<QgenJob | null>(null);
  const [prog, setProg] = useState<QgenProgress | null>(null);
  const [autoImport, setAutoImport] = useState(true);
  const invalidatedFor = useRef<number | null>(null);

  // 自动入库完成 → 刷新批次列表与项目统计（每任务一次）+ 选中新批次
  useEffect(() => {
    if (
      job?.status === "completed" &&
      job.batch_id &&
      invalidatedFor.current !== job.id
    ) {
      invalidatedFor.current = job.id;
      void queryClient.invalidateQueries({ queryKey: ["imports"] });
      void queryClient.invalidateQueries({ queryKey: ["import-preview"] });
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      onAutoImported?.(job.batch_id);
    }
  }, [job?.status, job?.batch_id, job?.id, queryClient, onAutoImported]);

  // 打开时：若有运行中的任务 → 恢复进度视图
  useEffect(() => {
    let alive = true;
    api
      .listQgen(projectId)
      .then((jobs) => {
        if (!alive) return;
        const running = jobs.find((j) => j.status === "running");
        if (running) {
          setJob(running);
          setStage("running");
        }
      })
      .catch(() => undefined);
    return () => {
      alive = false;
    };
  }, [projectId]);

  // 任务运行中：SSE 进度 + 2s 轮询兜底（对齐导入页模式）
  useEffect(() => {
    if (!job || job.status !== "running") return;
    const stream = streamQgenProgress(projectId, job.id, (type, data) => {
      if (type === "snapshot") {
        const j = (data as unknown as { job?: QgenJob }).job;
        if (j) setJob(j);
      } else if (type === "progress") {
        setProg((p) => ({ ...(p ?? {}), ...(data as Partial<QgenProgress>) }));
      } else if (type === "done" || type === "failed") {
        api
          .getQgen(job.id)
          .then((j) => {
            setJob(j);
            setStage("result");
          })
          .catch(() => undefined);
      }
    });
    const timer = window.setInterval(() => {
      api
        .getQgen(job.id)
        .then((j) => {
          setJob(j);
          if (j.status !== "running") {
            setStage("result");
            window.clearInterval(timer);
          }
        })
        .catch(() => undefined);
    }, 2000);
    return () => {
      stream.close();
      window.clearInterval(timer);
    };
  }, [job?.id, job?.status, projectId]); // eslint-disable-line react-hooks/exhaustive-deps

  const parseMut = useMutation({
    mutationFn: () => api.parseQgenPlan(projectId, requestText),
    onSuccess: (plan) => {
      setDraft(planToDraft(plan));
      setStage("plan");
    },
    onError: (e: Error) => showToast("err", e.message),
  });

  const startMut = useMutation({
    mutationFn: () => {
      if (!draft) throw new Error("计划缺失");
      return api.createQgen(projectId, {
        request_text: requestText,
        plan: draft,
        auto_import: autoImport,
        concurrency: 2,
      });
    },
    onSuccess: (j) => {
      setJob(j);
      setProg(null);
      setStage("running");
      showToast("ok", `出题任务已启动：计划 ${j.total_planned} 题`);
    },
    onError: (e: Error) => showToast("err", e.message),
  });

  const cancelMut = useMutation({
    mutationFn: () => api.cancelQgen(job!.id),
    onSuccess: () => showToast("ok", "已请求取消（已完成部分保留）"),
    onError: (e: Error) => showToast("err", e.message),
  });

  const resetAll = () => {
    setStage("input");
    setJob(null);
    setProg(null);
    setDraft(null);
  };

  const estimatedCalls = draft ? Math.max(1, Math.ceil(draft.total / 20)) : 0;
  const topicSum = useMemo(
    () => (draft ? draft.topics.reduce((a, t) => a + (t.count || 0), 0) : 0),
    [draft],
  );

  // ── 渲染 ──

  let body: React.ReactNode = null;
  let footer: React.ReactNode = null;
  let title = "🪄 AI 出题生成";

  if (stage === "input") {
    body = (
      <div className="space-y-3">
        <p className="text-xs text-slate-400 leading-relaxed">
          用一句话描述你想要的题集，教师模型会解析成出题计划（可编辑确认），
          然后分批生成并保存为 CSV——生成结果可直接自动入库，走完整的收集/复核/导出流程。
        </p>
        <textarea
          className="input text-xs min-h-24 leading-relaxed"
          placeholder={EXAMPLES[0]}
          value={requestText}
          onChange={(e) => setRequestText(e.target.value)}
        />
        <div className="flex flex-wrap gap-1.5">
          {EXAMPLES.map((ex, i) => (
            <button
              key={i}
              className="btn-ghost !py-1 !text-[11px]"
              onClick={() => setRequestText(ex)}
            >
              例{i + 1}
            </button>
          ))}
        </div>
        <p className="text-[11px] text-slate-500">
          提示：写清「数量 + 学科 + 题型 + 难度比例 + 知识点」效果最好；
          需求解析使用项目当前配置的教师模型。
        </p>
      </div>
    );
    footer = (
      <>
        <button className="btn-ghost" onClick={onClose}>
          取消
        </button>
        <button
          className="btn-primary"
          disabled={parseMut.isPending || requestText.trim().length < 2}
          onClick={() => parseMut.mutate()}
        >
          {parseMut.isPending ? "解析中…" : "解析需求 →"}
        </button>
      </>
    );
    if (parseMut.isPending) {
      body = (
        <div className="py-8">
          <Spinner label="教师模型正在解析出题需求…" />
        </div>
      );
    }
  } else if (stage === "plan" && draft) {
    body = (
      <div className="space-y-3">
        <div className="text-[11px] text-slate-500 bg-slate-950/60 border border-slate-800 rounded-lg px-3 py-2">
          原始需求：{requestText || "（手动配置）"}
        </div>
        <div className="grid grid-cols-2 gap-3">
          <div>
            <label className="label">总题数（上限 5000）</label>
            <input
              className={inputCls}
              type="number"
              min={1}
              max={5000}
              value={draft.total}
              onChange={(e) =>
                setDraft({ ...draft, total: Math.max(0, Number(e.target.value) || 0) })
              }
            />
          </div>
          <div>
            <label className="label">学科</label>
            <input
              className={inputCls}
              value={draft.subject}
              onChange={(e) => setDraft({ ...draft, subject: e.target.value })}
            />
          </div>
          <div>
            <label className="label">题型风格（可空）</label>
            <input
              className={inputCls}
              placeholder="如：解答题 / 填空题"
              value={draft.style}
              onChange={(e) => setDraft({ ...draft, style: e.target.value })}
            />
          </div>
          <div>
            <label className="label">难度权重（易/中/难，相对比例）</label>
            <div className="flex gap-1.5">
              {(["易", "中", "难"] as const).map((k) => (
                <input
                  key={k}
                  className={inputCls}
                  type="number"
                  min={0}
                  value={draft.difficulty[k]}
                  onChange={(e) =>
                    setDraft({
                      ...draft,
                      difficulty: {
                        ...draft.difficulty,
                        [k]: Math.max(0, Number(e.target.value) || 0),
                      },
                    })
                  }
                  title={k}
                />
              ))}
            </div>
          </div>
        </div>

        <div>
          <div className="flex items-center justify-between mb-1">
            <label className="label !mb-0">
              知识点分配{" "}
              <span className={topicSum === draft.total ? "text-slate-500" : "text-amber-400"}>
                （合计 {topicSum} / {draft.total}）
              </span>
            </label>
            <button
              className="btn-ghost !py-0.5 !text-[11px]"
              onClick={() =>
                setDraft({
                  ...draft,
                  topics: [...draft.topics, { name: "", count: 0 }],
                })
              }
            >
              + 添加
            </button>
          </div>
          <div className="space-y-1.5 max-h-40 overflow-y-auto pr-1">
            {draft.topics.length === 0 && (
              <div className="text-[11px] text-slate-500">
                未指定知识点 → 生成时按「综合」处理
              </div>
            )}
            {draft.topics.map((t, i) => (
              <div key={i} className="flex gap-1.5 items-center">
                <input
                  className={`${inputCls} flex-1`}
                  placeholder="知识点名"
                  value={t.name}
                  onChange={(e) => {
                    const topics = [...draft.topics];
                    topics[i] = { ...t, name: e.target.value };
                    setDraft({ ...draft, topics });
                  }}
                />
                <input
                  className={`${inputCls} !w-20`}
                  type="number"
                  min={0}
                  value={t.count}
                  onChange={(e) => {
                    const topics = [...draft.topics];
                    topics[i] = { ...t, count: Math.max(0, Number(e.target.value) || 0) };
                    setDraft({ ...draft, topics });
                  }}
                />
                <button
                  className="btn-ghost !py-1 !text-[11px] !text-rose-400"
                  onClick={() =>
                    setDraft({
                      ...draft,
                      topics: draft.topics.filter((_, j) => j !== i),
                    })
                  }
                >
                  删
                </button>
              </div>
            ))}
          </div>
        </div>

        <div>
          <label className="label">补充要求（可空）</label>
          <input
            className={inputCls}
            placeholder="如：题目须含完整已知条件、贴近生活场景"
            value={draft.extra}
            onChange={(e) => setDraft({ ...draft, extra: e.target.value })}
          />
        </div>

        <div className="flex items-center gap-4 pt-1">
          <label className="flex items-center gap-1.5 text-xs text-slate-300 cursor-pointer">
            <input
              type="checkbox"
              checked={autoImport}
              onChange={(e) => setAutoImport(e.target.checked)}
            />
            生成后自动入库（跳过手动映射）
          </label>
          <span className="text-[11px] text-slate-500">
            预计调用教师模型 ≈ {estimatedCalls} 次（每批 20 题）
          </span>
        </div>
      </div>
    );
    title = "🪄 AI 出题 — 确认出题计划";
    footer = (
      <>
        <button className="btn-ghost" onClick={() => setStage("input")}>
          ← 重新描述
        </button>
        <button
          className="btn-primary"
          disabled={startMut.isPending || draft.total < 1}
          onClick={() => startMut.mutate()}
        >
          {startMut.isPending ? "启动中…" : `开始生成 ${draft.total} 题`}
        </button>
      </>
    );
  } else if (stage === "running" && job) {
    const total = job.total_planned || 1;
    const gen = prog?.generated ?? job.generated;
    const pct = Math.min(100, Math.round((gen / total) * 100));
    body = (
      <div className="space-y-3">
        <div className="text-xs text-slate-300">
          教师模型 <span className="text-cyan-300">{job.model}</span> 正在出题…
          （学科：{(job.plan as QgenPlan).subject || "综合"}）
        </div>
        <div>
          <div className="flex justify-between text-[11px] text-slate-400 mb-1">
            <span>
              已生成 {job.generated} / {job.total_planned} 题
              {prog?.total_batches
                ? `（批次 ${prog.done_batches ?? 0}/${prog.total_batches}）`
                : ""}
            </span>
            <span>{pct}%</span>
          </div>
          <div className="h-1.5 bg-slate-800 rounded-full overflow-hidden">
            <div
              className="h-full bg-cyan-500 rounded-full transition-all"
              style={{ width: `${pct}%` }}
            />
          </div>
        </div>
        <div className="flex gap-3 text-[11px] text-slate-500">
          <span>重复剔除：{prog?.dup_dropped ?? job.dup_dropped}</span>
          {(prog?.failed_batches ?? job.failed_batches) > 0 && (
            <span className="text-amber-400">
              失败批次：{prog?.failed_batches ?? job.failed_batches}
            </span>
          )}
          {autoImport && <span>完成后自动入库</span>}
        </div>
        <p className="text-[11px] text-slate-500">
          题目逐批写入 CSV——取消或中断会保留已完成部分。
        </p>
      </div>
    );
    title = "🪄 AI 出题 — 生成中";
    footer = (
      <>
        {job.status === "running" && (
          <button
            className="btn-danger"
            disabled={cancelMut.isPending}
            onClick={() => cancelMut.mutate()}
          >
            {cancelMut.isPending ? "取消中…" : "取消"}
          </button>
        )}
        <button className="btn-ghost" onClick={onClose}>
          后台运行（关闭）
        </button>
      </>
    );
  } else if (job) {
    // result：completed / cancelled / failed
    const plan = job.plan as QgenPlan;
    body = (
      <div className="space-y-3">
        {job.status === "completed" && (
          <div className="text-sm text-emerald-300">
            ✅ 生成完成：{job.generated} 题
            {job.dup_dropped > 0 && `（重复剔除 ${job.dup_dropped}）`}
            {job.failed_batches > 0 && (
              <span className="text-amber-400">
                ，{job.failed_batches} 个批次失败（已跳过）
              </span>
            )}
          </div>
        )}
        {job.status === "cancelled" && (
          <div className="text-sm text-amber-300">
            ⏹ 已取消：保留已生成的 {job.generated} 题
          </div>
        )}
        {job.status === "failed" && (
          <div className="text-sm text-rose-300">❌ 生成失败</div>
        )}
        {job.error && (
          <div className="text-[11px] text-amber-400/90 bg-amber-950/30 border border-amber-900/50 rounded-lg px-3 py-2">
            {job.error}
          </div>
        )}
        {job.status === "completed" && job.batch_id && (
          <div className="text-xs text-slate-300 bg-slate-950/60 border border-slate-800 rounded-lg px-3 py-2">
            📥 已自动入库（批次 #{job.batch_id}）——关闭本窗口即可在上方批次列表
            查看/复核；题目带 difficulty/topic 标签，导出时可按标签筛选。
          </div>
        )}
        {job.status === "completed" && !job.batch_id && !job.error && (
          <div className="text-xs text-slate-400">
            未自动入库：可下载 CSV 后走「上传导入」，或重新生成时勾选自动入库。
          </div>
        )}
        <div className="text-[11px] text-slate-500">
          学科：{plan?.subject || "综合"} · 计划 {job.total_planned} 题 ·
          模型 {job.model}
          {job.request_text && ` · 需求「${job.request_text.slice(0, 40)}」`}
        </div>
      </div>
    );
    title =
      job.status === "completed"
        ? "🪄 AI 出题 — 完成"
        : job.status === "cancelled"
          ? "🪄 AI 出题 — 已取消"
          : "🪄 AI 出题 — 失败";
    footer = (
      <>
        {job.has_csv && (
          <button
            className="btn-ghost"
            onClick={() =>
              api
                .downloadQgenCsv(job.id)
                .catch((e: Error) => showToast("err", e.message))
            }
          >
            ⬇ 下载 CSV
          </button>
        )}
        <button className="btn-ghost" onClick={resetAll}>
          再出一批
        </button>
        <button className="btn-primary" onClick={onClose}>
          关闭
        </button>
      </>
    );
  }

  return (
    <Modal
      title={title}
      onClose={() => {
        if (stage === "running" && job?.status === "running") {
          showToast("ok", "任务后台运行中，可在导入页重新打开查看进度");
        }
        onClose();
      }}
      footer={footer}
      wide
    >
      {body}
    </Modal>
  );
}
