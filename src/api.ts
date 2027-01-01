// ── DistillCollector API 客户端（开发走 Vite 代理，生产由后端同源承载）──
import type {
  CommitInput,
  Health,
  ImportBatch,
  ImportPreview,
  ProgressEvent,
  Project,
  ProjectCreateInput,
  ProjectPatchInput,
  ProjectWithStats,
  SystemInfo,
} from "./types";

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

  download,
};

// ── SSE 进度流（设计书 §5.5/§6.2）──
// EventSource 无法带 Bearer 头，故用 fetch + ReadableStream 手动解析帧（对齐 Memora）。
export function streamImportProgress(
  batchId: number,
  onEvent: (type: string, data: ProgressEvent) => void,
): { close: () => void } {
  const controller = new AbortController();
  void (async () => {
    let res: Response;
    try {
      res = await fetch(`${API_BASE}/imports/${batchId}/progress`, {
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