// ── DistillCollector API 客户端（开发走 Vite 代理，生产由后端同源承载）──
import type {
  AttemptBrief,
  CommitInput,
  ExportFiltersInput,
  ExportJob,
  ExportPreview,
  Health,
  ImportBatch,
  ImportPreview,
  JudgeSettings,
  JudgeSettingsInput,
  ProgressEvent,
  Project,
  ProjectCreateInput,
  ProjectPatchInput,
  ProjectWithStats,
  ProviderPreset,
  QgenJob,
  QgenPlan,
  QgenPlanInput,
  RecoveryInfo,
  RecordsPage,
  RecordDetail,
  ReviewMark,
  ReviewStats,
  SystemInfo,
  TeacherSettings,
  TeacherSettingsInput,
  TokenUsageSummary,
} from "./types";

export type SSEHandler = (type: string, data: ProgressEvent) => void;

// 一律相对路径：生产构建由后端同源承载（壳导航到 http://127.0.0.1:{port}/），
// 开发走 Vite 代理（对齐 Memora v0.17.5 决策，避免端口硬编码）。
const API_BASE = "/api";

// 本地 API token（设计书 §7.2）：桌面模式下由后端注入 index.html
// （window.__DISTILL_TOKEN__）；开发模式无注入 → 不带该头（后端豁免）。
declare global {
  interface Window {
    __DISTILL_TOKEN__?: string;
    __TAURI_INTERNALS__?: unknown;
  }
}

export function isTauri(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

function authHeaders(): Record<string, string> {
  const t = window.__DISTILL_TOKEN__;
  return t ? { Authorization: `Bearer ${t}` } : {};
}

// 请求默认超时：后端挂起时 UI 不能永远转圈（对齐 Memora v0.17.5）。
const REQ_TIMEOUT_MS = 30_000;

async function req<T>(
  path: string,
  options?: RequestInit,
  timeoutMs: number = REQ_TIMEOUT_MS,
): Promise<T> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  // 调用方传入已中止的 signal：立即抛 AbortError，不发请求（对齐 Memora F-L9）
  if (options?.signal?.aborted) {
    window.clearTimeout(timer);
    throw new DOMException("The operation was aborted.", "AbortError");
  }
  const onOuterAbort = () => controller.abort();
  options?.signal?.addEventListener("abort", onOuterAbort, { once: true });
  try {
    const res = await fetch(`${API_BASE}${path}`, {
      ...options,
      signal: controller.signal,
      headers: {
        "Content-Type": "application/json",
        ...authHeaders(),
        ...(options?.headers as Record<string, string> | undefined),
      },
    });
    if (!res.ok) {
      let msg = `请求失败（HTTP ${res.status}）`;
      try {
        const data = await res.json();
        if (data?.detail) msg = String(data.detail);
      } catch {
        /* 忽略解析失败 */
      }
      throw new Error(msg);
    }
    return res.json() as Promise<T>;
  } catch (e) {
    if (controller.signal.aborted && !options?.signal?.aborted) {
      throw new Error(
        `请求超时（超过 ${Math.round(timeoutMs / 1000)}s），后端可能无响应`,
      );
    }
    throw e;
  } finally {
    window.clearTimeout(timer);
    options?.signal?.removeEventListener("abort", onOuterAbort);
  }
}

// 文件下载（错误报告 / 导出产物 / 模板）：blob + Content-Disposition 文件名解析
async function download(path: string, fallbackName: string): Promise<void> {
  const res = await fetch(`${API_BASE}${path}`, { headers: { ...authHeaders() } });
  if (!res.ok) {
    let msg = `下载失败（HTTP ${res.status}）`;
    try {
      const data = await res.json();
      if (data?.detail) msg = String(data.detail);
    } catch {
      /* ignore */
    }
    throw new Error(msg);
  }
  const blob = await res.blob();
  const disposition = res.headers.get("Content-Disposition") || "";
  let filename = fallbackName;
  const star = disposition.match(/filename\*=UTF-8''([^;]+)/);
  if (star) {
    try {
      filename = decodeURIComponent(star[1]);
    } catch {
      /* 保持默认 */
    }
  } else {
    const m = disposition.match(/filename="?([^"]+)"?/);
    if (m) filename = m[1];
  }
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

export const api = {
  // 健康与系统信息
  health: () => fetch("/health").then((r) => r.json() as Promise<Health>),
  systemInfo: () => req<SystemInfo>("/system/info"),

  // 设置 — 全局教师模型配置（参照 Memora 设置页：供应商预设 + 拉取模型）
  listProviders: () =>
    req<{ providers: ProviderPreset[] }>("/settings/providers").then(
      (r) => r.providers,
    ),
  getTeacherSettings: () =>
    req<{ settings: TeacherSettings }>("/settings/teacher").then(
      (r) => r.settings,
    ),
  saveTeacherSettings: (input: TeacherSettingsInput) =>
    req<{ settings: TeacherSettings }>("/settings/teacher", {
      method: "PUT",
      body: JSON.stringify(input),
    }).then((r) => r.settings),
  // 拉取模型列表：后端回退已存配置/Key；超时给足（远端服务可能慢）
  fetchTeacherModels: (input: { base_url?: string; api_key?: string | null }) =>
    req<{ models: string[] }>("/settings/teacher/fetch-models", {
      method: "POST",
      body: JSON.stringify(input),
    }, 30_000).then((r) => r.models),

  // 设置 — 全局裁判模型配置（导出评分门禁；与教师同构、独立存储）
  getJudgeSettings: () =>
    req<{ settings: JudgeSettings }>("/settings/judge").then(
      (r) => r.settings,
    ),
  saveJudgeSettings: (input: JudgeSettingsInput) =>
    req<{ settings: JudgeSettings }>("/settings/judge", {
      method: "PUT",
      body: JSON.stringify(input),
    }).then((r) => r.settings),
  fetchJudgeModels: (input: { base_url?: string; api_key?: string | null }) =>
    req<{ models: string[] }>("/settings/judge/fetch-models", {
      method: "POST",
      body: JSON.stringify(input),
    }, 30_000).then((r) => r.models),

  // 项目（设计书 §6.1）
  listProjects: () =>
    req<{ projects: ProjectWithStats[] }>("/projects").then((r) => r.projects),
  getProject: (id: number) =>
    req<{ project: Project; stats: Record<string, number> }>(`/projects/${id}`),
  createProject: (input: ProjectCreateInput) =>
    req<{ project: Project }>("/projects", {
      method: "POST",
      body: JSON.stringify(input),
    }).then((r) => r.project),
  patchProject: (id: number, patch: ProjectPatchInput) =>
    req<{ project: Project }>(`/projects/${id}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }).then((r) => r.project),
  deleteProject: (id: number) =>
    req<{ ok: boolean; deleted: Record<string, number> }>(`/projects/${id}`, {
      method: "DELETE",
    }),

  // 题集导入（设计书 §6.2）
  createImport: (projectId: number, filename: string, content: ArrayBuffer) =>
    req<ImportBatch>(
      `/projects/${projectId}/imports?filename=${encodeURIComponent(filename)}`,
      { method: "POST", body: content, headers: { "Content-Type": "application/octet-stream" } },
      120_000,
    ),
  listImports: (projectId: number) =>
    req<{ batches: ImportBatch[] }>(`/projects/${projectId}/imports`).then(
      (r) => r.batches,
    ),
  getImportBatch: (batchId: number) =>
    req<{ batch: ImportBatch }>(`/imports/${batchId}`).then((r) => r.batch),
  getImportPreview: (batchId: number) =>
    req<ImportPreview>(`/imports/${batchId}/preview`),
  commitImport: (batchId: number, body: CommitInput) =>
    req<{ batch_id: number; status: string }>(`/imports/${batchId}/commit`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  rollbackImport: (batchId: number, force: boolean) =>
    req<{ ok: boolean; batch_id: number; deleted_records: number }>(
      `/imports/${batchId}/rollback`,
      { method: "POST", body: JSON.stringify({ force }) },
    ),
  errorReportUrl: (batchId: number) => `/imports/${batchId}/errors`,
  templateDownload: (fmt: string) => api.download(`/templates/${fmt}`, `template.${fmt}`),

  // 教师模型收集（设计书 §6.3/§8）
  collectStatus: (projectId: number) =>
    req<{ active: boolean; by_status: Record<string, number> }>(
      `/projects/${projectId}/collect/status`,
    ),
  startCollect: (
    projectId: number,
    opts: {
      concurrency?: number | null;
      qps?: number | null;
      max_retries?: number | null;
      timeout_s?: number | null;
      only_failed?: boolean;
    },
  ) =>
    req<{ project_id: number; queued: number }>(`/projects/${projectId}/collect`, {
      method: "POST",
      body: JSON.stringify(opts),
    }),
  stopCollect: (projectId: number) =>
    req<{ ok: boolean; stopping: boolean }>(
      `/projects/${projectId}/collect/stop`,
      { method: "POST" },
    ),
  retryFailed: (projectId: number) =>
    req<{ project_id: number; queued: number }>(
      `/projects/${projectId}/collect/retry-failed`,
      { method: "POST" },
    ),
  listRecords: (
    projectId: number,
    params: {
      status?: string;
      q?: string;
      review?: string;
      limit?: number;
      offset?: number;
    },
  ) => {
    const sp = new URLSearchParams();
    if (params.status) sp.set("status", params.status);
    if (params.q) sp.set("q", params.q);
    if (params.review) sp.set("review", params.review);
    sp.set("limit", String(params.limit ?? 50));
    sp.set("offset", String(params.offset ?? 0));
    return req<RecordsPage>(`/projects/${projectId}/records?${sp.toString()}`);
  },
  getRecord: (recordId: number) =>
    req<{ record: RecordDetail; attempts: AttemptBrief[] }>(
      `/records/${recordId}`,
    ),
  createRecord: (projectId: number, prompt: string, systemPrompt?: string) =>
    req<{ record: RecordDetail }>(`/projects/${projectId}/records`, {
      method: "POST",
      body: JSON.stringify({ prompt, system_prompt: systemPrompt || null }),
    }),
  retryRecord: (recordId: number) =>
    req<{ record_id: number; queued: number }>(`/records/${recordId}/retry`, {
      method: "POST",
    }),
  recoveryInfo: () => req<RecoveryInfo>("/collection/recovery"),

  // 复核抽检标记（设计书 §9.4）
  reviewStats: (projectId: number) =>
    req<ReviewStats>(`/projects/${projectId}/review-stats`),
  setReview: (recordId: number, approved: boolean | null) =>
    req<{ record_id: number; review: ReviewMark | null }>(
      `/records/${recordId}/review`,
      { method: "PATCH", body: JSON.stringify({ approved }) },
    ),

  // 导出（设计书 §6.3/§9）
  previewExport: (projectId: number, filters: ExportFiltersInput) =>
    req<ExportPreview>(`/projects/${projectId}/exports/preview`, {
      method: "POST",
      body: JSON.stringify(filters),
      headers: { "Content-Type": "application/json" },
    }),
  createExport: (projectId: number, filters: ExportFiltersInput) =>
    req<ExportJob>(`/projects/${projectId}/exports`, {
      method: "POST",
      body: JSON.stringify(filters),
      headers: { "Content-Type": "application/json" },
    }),
  listExports: (projectId: number) =>
    req<{ exports: ExportJob[] }>(`/projects/${projectId}/exports`).then(
      (r) => r.exports,
    ),
  getExport: (jobId: number) => req<ExportJob>(`/exports/${jobId}`),
  exportFileUrl: (jobId: number, name: string) =>
    `/exports/${jobId}/files/${encodeURIComponent(name)}`,
  downloadExportFile: (jobId: number, name: string) =>
    download(`/exports/${jobId}/files/${encodeURIComponent(name)}`, name),
  // 读取产物文本（manifest 预览用；不走浏览器下载）
  getExportFileText: async (jobId: number, name: string): Promise<string> => {
    const res = await fetch(
      `${API_BASE}/exports/${jobId}/files/${encodeURIComponent(name)}`,
      { headers: { ...authHeaders() } },
    );
    if (!res.ok) throw new Error(`读取文件失败（HTTP ${res.status}）`);
    return res.text();
  },

  // AI 出题生成（题集来源扩展：自然语言 → 教师模型出题 → CSV → 自动入库）
  parseQgenPlan: (projectId: number, requestText: string) =>
    req<{ plan: QgenPlan }>(`/projects/${projectId}/qgen/parse`, {
      method: "POST",
      body: JSON.stringify({ request_text: requestText }),
      headers: { "Content-Type": "application/json" },
    }, 90_000).then((r) => r.plan), // 单次 LLM 调用：给足 90s
  createQgen: (
    projectId: number,
    body: {
      request_text: string;
      plan: QgenPlanInput;
      auto_import: boolean;
      concurrency?: number;
    },
  ) =>
    req<QgenJob>(`/projects/${projectId}/qgen`, {
      method: "POST",
      body: JSON.stringify(body),
      headers: { "Content-Type": "application/json" },
    }),
  listQgen: (projectId: number) =>
    req<{ jobs: QgenJob[] }>(`/projects/${projectId}/qgen`).then((r) => r.jobs),
  getQgen: (jobId: number) => req<QgenJob>(`/qgen/${jobId}`),
  cancelQgen: (jobId: number) =>
    req<{ ok: boolean; job_id: number; status: string }>(`/qgen/${jobId}/cancel`, {
      method: "POST",
    }),
  downloadQgenCsv: (jobId: number) =>
    api.download(`/qgen/${jobId}/files/questions.csv`, `questions_job${jobId}.csv`),

  // Token 用量统计（参照 Memora v0.14.0：总计/按场景/按天/最近明细）
  tokenUsage: (days = 30) =>
    req<TokenUsageSummary>(`/usage?days=${days}`),

  download,
};

export const streamImportProgress = (batchId: number, onEvent: SSEHandler) =>
  streamSSE(`/imports/${batchId}/progress`, onEvent);

export const streamCollectProgress = (projectId: number, onEvent: SSEHandler) =>
  streamSSE(`/projects/${projectId}/collect/progress`, onEvent);

export const streamExportProgress = (
  projectId: number,
  jobId: number,
  onEvent: SSEHandler,
) => streamSSE(`/projects/${projectId}/exports/${jobId}/progress`, onEvent);

export const streamQgenProgress = (
  projectId: number,
  jobId: number,
  onEvent: SSEHandler,
) => streamSSE(`/projects/${projectId}/qgen/${jobId}/progress`, onEvent);

// ── SSE 进度流（设计书 §5.5/§6.2/§8）──
// EventSource 无法带 Bearer 头，故用 fetch + ReadableStream 手动解析帧（对齐 Memora）。
export function streamSSE(
  path: string,
  onEvent: (type: string, data: ProgressEvent) => void,
): { close: () => void } {
  const controller = new AbortController();
  void (async () => {
    let res: Response;
    try {
      res = await fetch(`${API_BASE}${path}`, {
        headers: { ...authHeaders() },
        signal: controller.signal,
      });
    } catch (e) {
      if (!controller.signal.aborted) onEvent("error", { type: "error", message: String(e) });
      return;
    }
    if (!res.ok || !res.body) {
      if (!controller.signal.aborted)
        onEvent("error", { type: "error", message: `进度流连接失败（HTTP ${res.status}）` });
      return;
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let idx: number;
        while ((idx = buf.indexOf("\n\n")) >= 0) {
          const frame = buf.slice(0, idx);
          buf = buf.slice(idx + 2);
          let eventType = "message";
          const dataLines: string[] = [];
          for (const line of frame.split("\n")) {
            if (line.startsWith("event:")) eventType = line.slice(6).trim();
            else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
          }
          if (dataLines.length === 0) continue; // 心跳（: ping）
          try {
            const data = JSON.parse(dataLines.join("\n")) as ProgressEvent;
            onEvent(eventType, data);
          } catch {
            /* 忽略坏帧 */
          }
        }
      }
    } catch {
      /* 流中断：调用方靠轮询兜底 */
    }
  })();
  return { close: () => controller.abort() };
}