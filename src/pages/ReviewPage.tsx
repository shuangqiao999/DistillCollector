import { useState } from "react";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import type { RecordBrief } from "../types";
import type { WorkflowPageProps } from "../workflow";
import { EmptyState, Modal, PageHeader, Spinner, StatChip } from "../components";

const PAGE_SIZE = 50;

const REVIEW_TABS: Array<{ key: string; label: string }> = [
  { key: "", label: "全部" },
  { key: "unreviewed", label: "未抽检" },
  { key: "approved", label: "已通过" },
  { key: "rejected", label: "已驳回" },
];

function ReviewTag({ review }: { review: RecordBrief["review"] }) {
  if (!review) return <span className="tag bg-slate-800 text-slate-400">未抽检</span>;
  return review.approved ? (
    <span className="tag bg-emerald-900/60 text-emerald-300">✓ 通过</span>
  ) : (
    <span className="tag bg-rose-900/60 text-rose-300">✗ 驳回</span>
  );
}

// ── 记录详情 + 抽检操作 ──

function ReviewDetailModal({
  recordId,
  onClose,
  onMarked,
}: {
  recordId: number;
  onClose: () => void;
  onMarked: () => void;
}) {
  const queryClient = useQueryClient();
  const q = useQuery({
    queryKey: ["record-detail", recordId],
    queryFn: () => api.getRecord(recordId),
  });

  const markMut = useMutation({
    mutationFn: (approved: boolean | null) => api.setReview(recordId, approved),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["record-detail", recordId] });
      onMarked();
    },
  });

  const rec = q.data?.record;

  return (
    <Modal
      title={`复核记录 #${recordId}`}
      onClose={onClose}
      wide
      footer={
        <>
          {rec?.review && (
            <button
              className="btn-ghost"
              disabled={markMut.isPending}
              onClick={() => markMut.mutate(null)}
            >
              清除标记
            </button>
          )}
          <button
            className="btn-danger"
            disabled={markMut.isPending || rec?.review?.approved === false}
            onClick={() => markMut.mutate(false)}
          >
            ✗ 驳回
          </button>
          <button
            className="btn-primary"
            disabled={markMut.isPending || rec?.review?.approved === true}
            onClick={() => markMut.mutate(true)}
          >
            ✓ 通过
          </button>
        </>
      }
    >
      {q.isLoading && <Spinner />}
      {rec && (
        <div className="space-y-3">
          <div className="flex items-center gap-2">
            <ReviewTag review={rec.review} />
            <span className="text-[11px] text-slate-500">
              {rec.prompt_chars} 字符 · 响应 {rec.response_chars} 字符
              {rec.source_file ? ` · 来源 ${rec.source_file}:${rec.source_row ?? "?"}` : ""}
            </span>
          </div>
          {rec.system_prompt && (
            <div>
              <div className="label">system prompt</div>
              <div className="text-xs text-slate-300 bg-slate-950/60 border border-slate-800 rounded-lg px-3 py-2 whitespace-pre-wrap max-h-28 overflow-y-auto">
                {rec.system_prompt}
              </div>
            </div>
          )}
          <div>
            <div className="label">prompt</div>
            <div className="text-xs text-slate-200 bg-slate-950/60 border border-slate-800 rounded-lg px-3 py-2 whitespace-pre-wrap max-h-48 overflow-y-auto">
              {rec.prompt_text}
            </div>
          </div>
          <div>
            <div className="label">教师响应</div>
            <div className="text-xs text-slate-200 bg-slate-950/60 border border-slate-800 rounded-lg px-3 py-2 whitespace-pre-wrap max-h-64 overflow-y-auto">
              {rec.teacher_response || "（空）"}
            </div>
          </div>
          {markMut.isError && (
            <div className="text-xs text-rose-400">
              标记失败：{String((markMut.error as Error)?.message)}
            </div>
          )}
        </div>
      )}
    </Modal>
  );
}

// ── 主页面 ──

export default function ReviewPage({
  project,
  showToast,
  onGoProjects,
}: WorkflowPageProps) {
  const queryClient = useQueryClient();
  const [tab, setTab] = useState("");
  const [search, setSearch] = useState("");
  const [searchInput, setSearchInput] = useState("");
  const [page, setPage] = useState(0);
  const [detailId, setDetailId] = useState<number | null>(null);

  const projectId = project?.id ?? 0;

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ["review-records", projectId] });
    void queryClient.invalidateQueries({ queryKey: ["review-stats", projectId] });
  };

  const statsQuery = useQuery({
    queryKey: ["review-stats", projectId],
    queryFn: () => api.reviewStats(projectId),
    enabled: !!project,
  });

  const recordsQuery = useQuery({
    queryKey: ["review-records", projectId, tab, search, page],
    queryFn: () =>
      api.listRecords(projectId, {
        status: "completed",
        review: tab || undefined,
        q: search || undefined,
        limit: PAGE_SIZE,
        offset: page * PAGE_SIZE,
      }),
    enabled: !!project,
    placeholderData: keepPreviousData,
  });

  const markMut = useMutation({
    mutationFn: ({ id, approved }: { id: number; approved: boolean | null }) =>
      api.setReview(id, approved),
    onSuccess: (_r, vars) => {
      showToast("ok", vars.approved === null ? "已清除标记" : vars.approved ? "已标记通过" : "已标记驳回");
      invalidate();
    },
    onError: (e: Error) => showToast("err", e.message),
  });

  const stats = statsQuery.data;
  const totalPages = Math.max(
    1,
    Math.ceil((recordsQuery.data?.total ?? 0) / PAGE_SIZE),
  );

  if (!project) {
    return (
      <EmptyState
        icon="🔍"
        title="尚未选择项目"
        desc="复核收集结果需要先创建或选择一个项目。"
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
        title="数据复核"
        desc={`项目：${project.name} · 对已完成的收集结果人工抽检（设计书 §9.4）`}
      >
        {stats && (
          <div className="flex items-center gap-1.5">
            <StatChip label="未抽检" value={stats.unreviewed} />
            <StatChip label="通过" value={stats.approved} />
            <StatChip label="驳回" value={stats.rejected} />
          </div>
        )}
      </PageHeader>

      <div className="flex-1 overflow-y-auto px-6 py-4 space-y-3">
        <div className="flex items-center gap-2 flex-wrap">
          <div className="flex items-center gap-1">
            {REVIEW_TABS.map((t) => (
              <button
                key={t.key}
                onClick={() => {
                  setTab(t.key);
                  setPage(0);
                }}
                className={`px-2.5 py-1 rounded-lg text-xs cursor-pointer transition-colors ${
                  tab === t.key
                    ? "bg-cyan-900/50 text-cyan-200"
                    : "text-slate-400 hover:bg-slate-800"
                }`}
              >
                {t.label}
                {t.key && stats
                  ? ` ${t.key === "unreviewed" ? stats.unreviewed : t.key === "approved" ? stats.approved : stats.rejected}`
                  : ""}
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

        <div className="card !p-0 overflow-hidden">
          {recordsQuery.isLoading && <Spinner />}
          {!recordsQuery.isLoading &&
            (recordsQuery.data?.records.length ?? 0) === 0 && (
              <div className="text-center text-xs text-slate-600 py-10">
                {stats && stats.approved + stats.rejected + stats.unreviewed === 0
                  ? "还没有已完成收集的结果。先到「收集」页完成收集。"
                  : "没有符合筛选条件的记录。"}
              </div>
            )}
          {(recordsQuery.data?.records.length ?? 0) > 0 && (
            <table className="w-full text-xs">
              <thead>
                <tr className="text-left text-slate-500 border-b border-slate-800">
                  <th className="px-3 py-2 font-normal w-12">#</th>
                  <th className="px-3 py-2 font-normal">prompt</th>
                  <th className="px-3 py-2 font-normal">教师响应</th>
                  <th className="px-3 py-2 font-normal w-20">抽检</th>
                  <th className="px-3 py-2 font-normal w-36" />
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
                      <div className="truncate text-slate-200">{r.prompt_preview}</div>
                    </td>
                    <td className="px-3 py-2 max-w-0">
                      <div className="truncate text-slate-500">
                        {r.response_preview || "—"}
                      </div>
                    </td>
                    <td className="px-3 py-2">
                      <ReviewTag review={r.review} />
                    </td>
                    <td className="px-3 py-2">
                      <div
                        className="flex items-center gap-1 justify-end"
                        onClick={(e) => e.stopPropagation()}
                      >
                        <button
                          className={`btn-ghost !py-0.5 text-[11px] ${
                            r.review?.approved === true
                              ? "!text-emerald-300 !bg-emerald-900/30"
                              : ""
                          }`}
                          title="标记通过"
                          disabled={markMut.isPending}
                          onClick={() => markMut.mutate({ id: r.id, approved: true })}
                        >
                          ✓
                        </button>
                        <button
                          className={`btn-ghost !py-0.5 text-[11px] ${
                            r.review?.approved === false
                              ? "!text-rose-300 !bg-rose-900/30"
                              : ""
                          }`}
                          title="标记驳回"
                          disabled={markMut.isPending}
                          onClick={() => markMut.mutate({ id: r.id, approved: false })}
                        >
                          ✗
                        </button>
                        {r.review && (
                          <button
                            className="btn-ghost !py-0.5 text-[11px]"
                            title="清除标记"
                            disabled={markMut.isPending}
                            onClick={() => markMut.mutate({ id: r.id, approved: null })}
                          >
                            ↺
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>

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
        <ReviewDetailModal
          recordId={detailId}
          onClose={() => setDetailId(null)}
          onMarked={invalidate}
        />
      )}
    </div>
  );
}