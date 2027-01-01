// ── Token 用量统计页（参照 Memora v0.14.0 TokensPage）──
// 记录每次模型调用的真实消耗（输入/输出/思考），覆盖全部场景：
// 教师收集、质量裁判、AI 出题（解析/分批生成）。
// 图表为手写 div 堆叠条/柱状图，零图表库依赖（与 Memora 同轻量路线）。
import { useQuery } from "@tanstack/react-query";
import { api } from "../api";
import { EmptyState, PageHeader, Spinner } from "../components";

const SCENE_LABELS: Record<string, string> = {
  collect: "教师收集",
  judge: "质量裁判",
  qgen_plan: "AI 出题·解析",
  qgen_batch: "AI 出题·生成",
  unknown: "其他",
};

const sceneLabel = (key: string): string => SCENE_LABELS[key] ?? key;

// 数字简写：<1万 原样，≥1万 显 K，≥100万 显 M
function fmt(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}K`;
  return n.toLocaleString("zh-CN");
}

function SummaryCard({
  label,
  value,
  accent,
  border,
}: {
  label: string;
  value: string;
  accent: string;
  border: string;
}) {
  return (
    <div
      className={`bg-slate-900/80 border border-slate-800 rounded-lg p-3 border-l-[3px] ${border}`}
    >
      <div className="text-[11px] text-slate-500">{label}</div>
      <div className={`text-lg font-bold mt-0.5 ${accent}`}>{value}</div>
    </div>
  );
}

function Legend() {
  return (
    <div className="flex items-center gap-4 mt-3 text-[11px] text-slate-500">
      <span className="flex items-center gap-1.5">
        <span className="w-2.5 h-2.5 rounded-sm bg-sky-500 inline-block" />
        输入
      </span>
      <span className="flex items-center gap-1.5">
        <span className="w-2.5 h-2.5 rounded-sm bg-emerald-500 inline-block" />
        输出
      </span>
      <span className="flex items-center gap-1.5">
        <span className="w-2.5 h-2.5 rounded-sm bg-violet-500 inline-block" />
        思考（输出的子集）
      </span>
    </div>
  );
}

export default function UsagePage({
  showToast,
}: {
  showToast: (kind: "ok" | "err", text: string) => void;
}) {
  const usageQuery = useQuery({
    queryKey: ["token-usage"],
    queryFn: () => api.tokenUsage(),
    retry: 1,
  });
  // 项目名映射（最近调用明细的「项目」列）
  const projectsQuery = useQuery({
    queryKey: ["projects"],
    queryFn: api.listProjects,
    retry: 1,
  });
  const projectName = (id: number | null): string => {
    if (id == null) return "—";
    return projectsQuery.data?.find((p) => p.id === id)?.name ?? `#${id}`;
  };

  const data = usageQuery.data;
  const loading = usageQuery.isLoading;
  const t = data?.totals;
  const scenes = data?.scenes ?? [];
  const daily = data?.daily ?? [];
  const recent = data?.recent ?? [];
  const maxScene = Math.max(1, ...scenes.map((s) => s.total_tokens));
  const maxDay = Math.max(1, ...daily.map((d) => d.total_tokens));
  const hasData = !!t && t.calls > 0;
  const dayStep = daily.length <= 10 ? 1 : daily.length <= 20 ? 2 : 5;

  const onErr = (e: Error) => {
    showToast("err", `用量统计加载失败：${e.message}`);
  };

  return (
    <div className="flex-1 flex flex-col overflow-hidden">
      <PageHeader
        title="📊 用量统计"
        desc="每次模型调用的真实消耗（输入 / 输出 / 思考），覆盖收集、裁判、AI 出题全部场景"
      >
        <button
          className="btn-ghost"
          onClick={() => usageQuery.refetch()}
          disabled={usageQuery.isFetching}
        >
          {usageQuery.isFetching ? "刷新中…" : "刷新"}
        </button>
      </PageHeader>

      <div className="flex-1 overflow-y-auto px-6 py-4">
        <div className="max-w-3xl mx-auto space-y-4">
          {loading ? (
            <div className="py-16">
              <Spinner label="加载用量统计…" />
            </div>
          ) : !hasData ? (
            <EmptyState
              icon="📊"
              title="暂无用量统计"
              desc="发起一次收集、导出评分或 AI 出题后，消耗会实时出现在这里。"
            />
          ) : (
            <>
              {/* ── 总览 ── */}
              <div className="grid grid-cols-2 md:grid-cols-5 gap-3">
                <SummaryCard
                  label="总 Tokens"
                  value={fmt(t.total_tokens)}
                  accent="text-amber-300"
                  border="border-l-amber-500"
                />
                <SummaryCard
                  label="输入"
                  value={fmt(t.prompt_tokens)}
                  accent="text-sky-300"
                  border="border-l-sky-500"
                />
                <SummaryCard
                  label="输出"
                  value={fmt(t.completion_tokens)}
                  accent="text-emerald-300"
                  border="border-l-emerald-500"
                />
                <SummaryCard
                  label="其中思考"
                  value={fmt(t.reasoning_tokens)}
                  accent="text-violet-300"
                  border="border-l-violet-500"
                />
                <SummaryCard
                  label="调用次数"
                  value={t.calls.toLocaleString("zh-CN")}
                  accent="text-slate-200"
                  border="border-l-slate-500"
                />
              </div>

              {/* ── 按场景分布 ── */}
              <div className="bg-slate-900/60 border border-slate-800 rounded-xl p-4">
                <div className="text-sm font-medium text-slate-200 mb-1">
                  按场景
                </div>
                <div className="text-[11px] text-slate-500 mb-3">
                  条长按消耗比例；色段展示输入/输出构成。
                </div>
                <div className="space-y-2.5">
                  {scenes.map((s) => {
                    const out = Math.max(0, s.completion_tokens - s.reasoning_tokens);
                    const width = Math.max(
                      1.5,
                      (s.total_tokens / maxScene) * 100,
                    );
                    const pct = (v: number) =>
                      s.total_tokens > 0 ? (v / s.total_tokens) * 100 : 0;
                    return (
                      <div key={s.scene} className="flex items-center gap-3">
                        <div
                          className="w-24 shrink-0 text-xs text-slate-400 truncate"
                          title={sceneLabel(s.scene)}
                        >
                          {sceneLabel(s.scene)}
                        </div>
                        <div className="flex-1 min-w-0">
                          <div
                            className="h-3 rounded-sm bg-slate-800/40 overflow-hidden"
                            title={`输入 ${s.prompt_tokens} · 输出 ${s.completion_tokens}（思考 ${s.reasoning_tokens}）· 合计 ${s.total_tokens} · ${s.calls} 次`}
                          >
                            <div
                              className="h-full flex"
                              style={{ width: `${width}%` }}
                            >
                              <div
                                className="bg-sky-500"
                                style={{ width: `${pct(s.prompt_tokens)}%` }}
                              />
                              <div
                                className="bg-emerald-500"
                                style={{ width: `${pct(out)}%` }}
                              />
                              <div
                                className="bg-violet-500"
                                style={{ width: `${pct(s.reasoning_tokens)}%` }}
                              />
                            </div>
                          </div>
                        </div>
                        <div className="w-28 shrink-0 text-right whitespace-nowrap">
                          <span className="text-xs font-medium text-slate-200">
                            {fmt(s.total_tokens)}
                          </span>
                          <span className="text-[10px] text-slate-500 ml-1">
                            {s.calls} 次
                          </span>
                        </div>
                      </div>
                    );
                  })}
                </div>
                <Legend />
              </div>

              {/* ── 按天趋势 ── */}
              <div className="bg-slate-900/60 border border-slate-800 rounded-xl p-4">
                <div className="text-sm font-medium text-slate-200 mb-1">
                  按天趋势
                </div>
                <div className="text-[11px] text-slate-500 mb-3">
                  近 30 天（无调用日不显示）；悬停柱条看当日明细。
                </div>
                <div className="flex items-end gap-[3px] h-36">
                  {daily.map((d) => {
                    const h = (v: number) => `${(v / maxDay) * 100}%`;
                    return (
                      <div
                        key={d.date}
                        className="flex-1 min-w-0 h-full flex flex-col justify-end bg-slate-800/20 rounded-t-sm"
                        title={`${d.date}：输入 ${d.prompt_tokens} · 输出 ${d.completion_tokens}（思考 ${d.reasoning_tokens}）· 合计 ${d.total_tokens} · ${d.calls} 次`}
                      >
                        <div
                          className="w-full bg-violet-500"
                          style={{ height: h(d.reasoning_tokens) }}
                        />
                        <div
                          className="w-full bg-emerald-500"
                          style={{ height: h(Math.max(0, d.completion_tokens - d.reasoning_tokens)) }}
                        />
                        <div
                          className="w-full bg-sky-500"
                          style={{ height: h(d.prompt_tokens) }}
                        />
                      </div>
                    );
                  })}
                </div>
                <div className="flex gap-[3px] mt-1.5">
                  {daily.map((d, i) => (
                    <div
                      key={d.date}
                      className="flex-1 min-w-0 text-center text-[9px] text-slate-600 overflow-hidden whitespace-nowrap"
                    >
                      {i % dayStep === 0 || i === daily.length - 1
                        ? d.date.slice(5)
                        : ""}
                    </div>
                  ))}
                </div>
              </div>

              {/* ── 最近调用明细 ── */}
              <div className="bg-slate-900/60 border border-slate-800 rounded-xl p-4">
                <div className="text-sm font-medium text-slate-200 mb-1">
                  最近调用
                </div>
                <div className="text-[11px] text-slate-500 mb-3">
                  最新 50 条记录（新→旧）。
                </div>
                <div className="overflow-x-auto">
                  <table className="w-full text-xs">
                    <thead>
                      <tr className="text-slate-500 text-left">
                        <th className="py-1.5 pr-3 font-medium whitespace-nowrap">
                          时间
                        </th>
                        <th className="py-1.5 pr-3 font-medium whitespace-nowrap">
                          场景
                        </th>
                        <th className="py-1.5 pr-3 font-medium whitespace-nowrap">
                          项目
                        </th>
                        <th className="py-1.5 pr-3 font-medium whitespace-nowrap">
                          模型
                        </th>
                        <th className="py-1.5 pr-3 font-medium text-right whitespace-nowrap">
                          输入
                        </th>
                        <th className="py-1.5 pr-3 font-medium text-right whitespace-nowrap">
                          输出
                        </th>
                        <th className="py-1.5 pr-3 font-medium text-right whitespace-nowrap">
                          思考
                        </th>
                        <th className="py-1.5 font-medium text-right whitespace-nowrap">
                          合计
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      {recent.map((r) => (
                        <tr
                          key={r.id}
                          className="border-t border-slate-800/70 text-slate-300"
                        >
                          <td className="py-1.5 pr-3 whitespace-nowrap text-slate-500">
                            {r.created_at
                              ? new Date(r.created_at).toLocaleString()
                              : ""}
                          </td>
                          <td className="py-1.5 pr-3 whitespace-nowrap">
                            {sceneLabel(r.scene)}
                          </td>
                          <td
                            className="py-1.5 pr-3 max-w-[110px] truncate text-slate-500"
                            title={projectName(r.project_id)}
                          >
                            {projectName(r.project_id)}
                          </td>
                          <td
                            className="py-1.5 pr-3 max-w-[140px] truncate text-slate-500"
                            title={r.model}
                          >
                            {r.model || "—"}
                          </td>
                          <td className="py-1.5 pr-3 text-right tabular-nums">
                            {fmt(r.prompt_tokens)}
                          </td>
                          <td className="py-1.5 pr-3 text-right tabular-nums">
                            {fmt(r.completion_tokens)}
                          </td>
                          <td className="py-1.5 pr-3 text-right tabular-nums text-violet-300">
                            {r.reasoning_tokens ? fmt(r.reasoning_tokens) : "—"}
                          </td>
                          <td className="py-1.5 text-right tabular-nums font-medium text-slate-100">
                            {fmt(r.total_tokens)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>

              <p className="text-[11px] text-slate-600 leading-relaxed px-1">
                用量统计仅保存在本机数据库（data.db），不含题目与回答内容；
                「思考」为模型服务返回的推理 token 部分（输出 tokens
                的子集），部分服务不返回该项。服务未上报 tokens 的调用仍计入
                次数；删除项目会一并清理其用量记录。
              </p>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
