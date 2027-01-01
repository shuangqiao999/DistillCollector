import { useCallback, useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "./api";
import { useUIStore } from "./store";
import ProjectsPage from "./pages/ProjectsPage";
import ImportPage from "./pages/ImportPage";
import CollectPage from "./pages/CollectPage";
import ReviewPage from "./pages/ReviewPage";
import ExportPage from "./pages/ExportPage";
import SettingsPage from "./pages/SettingsPage";
import UsagePage from "./pages/UsagePage";
import { StatChip } from "./components";

type PageKey =
  | "projects"
  | "import"
  | "collect"
  | "review"
  | "export"
  | "usage"
  | "settings";

// 导航结构对齐 Memora App.tsx：可收缩侧边栏 + emoji 图标 + 徽标
const NAV: Array<{ key: PageKey; label: string; icon: string }> = [
  { key: "projects", label: "项目", icon: "📁" },
  { key: "import", label: "导入", icon: "📥" },
  { key: "collect", label: "收集", icon: "⚡" },
  { key: "review", label: "复核", icon: "🔍" },
  { key: "export", label: "导出", icon: "📤" },
  { key: "usage", label: "用量", icon: "📊" },
  { key: "settings", label: "设置", icon: "⚙️" },
];

const WORKFLOW_PAGES: PageKey[] = ["import", "collect", "review", "export"];

interface Toast {
  kind: "ok" | "err";
  text: string;
}

export default function App() {
  const [page, setPage] = useState<PageKey>("projects");
  const [navOpen, setNavOpen] = useState(true);
  const [toast, setToast] = useState<Toast | null>(null);
  const toastTimer = useRef<number | null>(null);

  const currentProjectId = useUIStore((s) => s.currentProjectId);
  const setCurrentProject = useUIStore((s) => s.setCurrentProject);

  // 项目列表：全局共享缓存（顶栏选择器与各页复用同一 queryKey）
  const projectsQuery = useQuery({
    queryKey: ["projects"],
    queryFn: api.listProjects,
    retry: 1,
    refetchInterval: 15_000,
  });

  const showToast = useCallback((kind: "ok" | "err", text: string) => {
    setToast({ kind, text });
    if (toastTimer.current) window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), 3200);
  }, []);

  // 未选择项目时自动选中第一个（减少空状态打断）
  const projects = projectsQuery.data ?? [];
  useEffect(() => {
    if (
      currentProjectId === null &&
      projects.length > 0 &&
      projects.some((p) => p.id === currentProjectId) === false
    ) {
      setCurrentProject(projects[0].id);
    }
  }, [currentProjectId, projects, setCurrentProject]);

  const currentProject =
    projects.find((p) => p.id === currentProjectId) ?? null;

  const isWorkflow = WORKFLOW_PAGES.includes(page);

  return (
    <div className="h-full flex">
      {/* ── 侧边导航（可收缩，对齐 Memora）── */}
      <aside
        className={`shrink-0 bg-slate-950/80 flex flex-col overflow-hidden transition-all duration-200 ${
          navOpen ? "w-16 md:w-44 border-r border-slate-800" : "w-0"
        }`}
      >
        <div className="w-16 md:w-44 h-full shrink-0 flex flex-col">
          <div className="px-3 md:px-4 py-4 border-b border-slate-800">
            <div className="hidden md:block">
              <div className="text-cyan-400 font-bold text-lg leading-tight">
                DistillCollector
              </div>
              <div className="text-[11px] text-slate-500 mt-0.5">
                蒸馏采集器 · 本地优先
              </div>
            </div>
            <div className="md:hidden text-cyan-400 font-bold text-xl text-center">
              D
            </div>
          </div>
          <nav className="flex-1 py-2 space-y-1 px-2 overflow-y-auto">
            {NAV.map((item) => {
              const active = page === item.key;
              return (
                <button
                  key={item.key}
                  onClick={() => {
                    setPage(item.key);
                    setNavOpen(false);
                  }}
                  className={`w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg text-sm transition-colors cursor-pointer ${
                    active
                      ? "bg-cyan-900/30 text-cyan-300"
                      : "text-slate-400 hover:bg-slate-800/60 hover:text-slate-200"
                  }`}
                >
                  <span className="text-base leading-none">{item.icon}</span>
                  <span className="hidden md:inline flex-1 text-left">
                    {item.label}
                  </span>
                </button>
              );
            })}
          </nav>
          <div className="px-2 pb-1">
            <button
              onClick={() => setNavOpen(false)}
              title="收起导航"
              className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg text-sm text-slate-500 hover:bg-slate-800/60 hover:text-slate-300 cursor-pointer transition-colors"
            >
              <span className="text-base leading-none">«</span>
              <span className="hidden md:inline">收起导航</span>
            </button>
          </div>
          <div className="p-3 text-[10px] leading-relaxed text-slate-600 hidden md:block">
            数据仅存储在本机
            <br />
            导出即可用于 SFT / 蒸馏
          </div>
        </div>
      </aside>

      {/* ── 主区域 ── */}
      <main
        className="flex-1 min-w-0 flex flex-col overflow-hidden"
        onClick={navOpen ? () => setNavOpen(false) : undefined}
      >
        {/* 工作流页顶栏：当前项目选择 + 状态统计 */}
        {isWorkflow && (
          <div className="shrink-0 flex items-center gap-3 px-6 py-2.5 border-b border-slate-800 bg-slate-900/40">
            <span className="text-xs text-slate-500 shrink-0">当前项目</span>
            {projects.length === 0 ? (
              <span className="text-xs text-slate-500">
                暂无项目，请先到「项目」页创建
              </span>
            ) : (
              <select
                className="input !w-auto !py-1 text-xs"
                value={currentProjectId ?? ""}
                onChange={(e) =>
                  setCurrentProject(Number(e.target.value) || null)
                }
              >
                {projects.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.name}
                  </option>
                ))}
              </select>
            )}
            {currentProject && (
              <div className="flex items-center gap-1.5 flex-wrap">
                <StatChip label="总" value={currentProject.stats.total} />
                <StatChip
                  label="待收集"
                  value={currentProject.stats.pending ?? 0}
                />
                <StatChip
                  label="完成"
                  value={currentProject.stats.completed ?? 0}
                />
                <StatChip
                  label="失败"
                  value={currentProject.stats.failed ?? 0}
                />
              </div>
            )}
          </div>
        )}

        {page === "projects" && (
          <ProjectsPage
            showToast={showToast}
            onSelected={(id) => {
              setCurrentProject(id);
              setPage("import");
            }}
          />
        )}
        {page === "import" && (
          <ImportPage
            project={currentProject}
            showToast={showToast}
            onGoProjects={() => setPage("projects")}
          />
        )}
        {page === "collect" && (
          <CollectPage
            project={currentProject}
            showToast={showToast}
            onGoProjects={() => setPage("projects")}
          />
        )}
        {page === "review" && (
          <ReviewPage
            project={currentProject}
            showToast={showToast}
            onGoProjects={() => setPage("projects")}
          />
        )}
        {page === "export" && (
          <ExportPage
            project={currentProject}
            showToast={showToast}
            onGoProjects={() => setPage("projects")}
          />
        )}
        {page === "usage" && <UsagePage showToast={showToast} />}
        {page === "settings" && <SettingsPage showToast={showToast} />}
      </main>

      {/* ── 唤出导航按钮（导航收起时显示，对齐 Memora）── */}
      {!navOpen && (
        <button
          onClick={() => setNavOpen(true)}
          title="展开导航"
          className="fixed bottom-4 left-4 z-30 w-10 h-10 rounded-full bg-slate-800/95 border border-slate-700 text-slate-300 hover:text-cyan-300 hover:border-cyan-700 shadow-lg flex items-center justify-center text-lg cursor-pointer transition-colors"
        >
          ☰
        </button>
      )}

      {/* ── 全局提示 ── */}
      {toast && (
        <div
          className={`fixed bottom-6 right-6 z-50 px-4 py-2.5 rounded-xl text-sm shadow-xl border max-w-sm ${
            toast.kind === "ok"
              ? "bg-emerald-950/95 border-emerald-800 text-emerald-200"
              : "bg-rose-950/95 border-rose-800 text-rose-200"
          }`}
        >
          {toast.text}
        </div>
      )}
    </div>
  );
}