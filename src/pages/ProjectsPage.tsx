import { useState, type ChangeEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import { useUIStore } from "../store";
import type { ProjectWithStats, TeacherSettings } from "../types";
import {
  ConfirmModal,
  EmptyState,
  Modal,
  PageHeader,
  Spinner,
  StatChip,
} from "../components";

interface FormState {
  name: string;
  description: string;
  teacher_model: string;
  teacher_endpoint: string;
  api_key: string;
  student_model: string;
}

const EMPTY_FORM: FormState = {
  name: "",
  description: "",
  teacher_model: "",
  teacher_endpoint: "",
  api_key: "",
  student_model: "",
};

function ProjectForm({
  initial,
  hasKey,
  busy,
  teacher,
  onSubmit,
}: {
  initial: FormState;
  hasKey: boolean;
  busy: boolean;
  teacher?: TeacherSettings;
  onSubmit: (f: FormState) => void;
}) {
  const [form, setForm] = useState<FormState>(initial);
  const set = (k: keyof FormState) => (
    e: ChangeEvent<HTMLInputElement | HTMLTextAreaElement>,
  ) => setForm((f) => ({ ...f, [k]: e.target.value }));

  // 设置页已拉取的模型列表（下拉框数据源）；当前值不在列表时也保留展示
  const modelOptions = teacher
    ? Array.from(
        new Set([teacher.model, ...teacher.models].filter(Boolean)),
      )
    : [];

  return (
    <form
      className="space-y-3"
      onSubmit={(e) => {
        e.preventDefault();
        onSubmit(form);
      }}
    >
      <div>
        <label className="label">项目名称 *</label>
        <input
          className="input"
          value={form.name}
          onChange={set("name")}
          placeholder="如：高中数学蒸馏"
          autoFocus
        />
      </div>
      <div>
        <label className="label">描述</label>
        <textarea
          className="input resize-none"
          rows={2}
          value={form.description}
          onChange={set("description")}
        />
      </div>
      {modelOptions.length > 0 && (
        <div>
          <label className="label">教师模型选择（来自设置页已拉取列表）</label>
          <select
            className="input"
            value={modelOptions.includes(form.teacher_model) ? form.teacher_model : ""}
            onChange={(e) => {
              const v = e.target.value;
              if (!v) return;
              setForm((f) => ({
                ...f,
                teacher_model: v,
                // 端点为空时一并填入全局配置（用户已填则不覆盖）
                teacher_endpoint: f.teacher_endpoint.trim()
                  ? f.teacher_endpoint
                  : (teacher?.base_url ?? ""),
              }));
            }}
          >
            <option value="">— 选择模型，或在下方手动填写 —</option>
            {modelOptions.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </select>
          <p className="text-[11px] text-slate-500 mt-1">
            选择后自动填入模型名{teacher?.base_url ? "与端点" : ""}
            ；仍可手动修改。配置入口：设置 → 教师模型配置。
          </p>
        </div>
      )}
      <div className="grid grid-cols-2 gap-3">
        <div>
          <label className="label">教师模型</label>
          <input
            className="input"
            value={form.teacher_model}
            onChange={set("teacher_model")}
            placeholder="如：gpt-4o / qwen2.5-72b"
          />
        </div>
        <div>
          <label className="label">端点 Base URL</label>
          <input
            className="input"
            value={form.teacher_endpoint}
            onChange={set("teacher_endpoint")}
            placeholder="如：https://api.openai.com/v1"
          />
        </div>
      </div>
      <div>
        <label className="label">
          API Key（只写不读回；留空 = 不修改）
          {teacher?.has_api_key && (
            <span className="text-slate-500">
              {" "}
              · 全局教师 Key 已配置，留空即复用
            </span>
          )}
        </label>
        <input
          className="input"
          type="password"
          value={form.api_key}
          onChange={set("api_key")}
          placeholder={hasKey ? "••••••（已配置，留空保持不变）" : "sk-..."}
        />
      </div>
      <div>
        <label className="label">学生模型（可选，对比采集用）</label>
        <input
          className="input"
          value={form.student_model}
          onChange={set("student_model")}
        />
      </div>
      <div className="flex justify-end pt-1">
        <button className="btn-primary" type="submit" disabled={busy}>
          {busy ? "保存中…" : "保存"}
        </button>
      </div>
    </form>
  );
}

export default function ProjectsPage({
  showToast,
  onSelected,
}: {
  showToast: (kind: "ok" | "err", text: string) => void;
  onSelected: (id: number) => void;
}) {
  const queryClient = useQueryClient();
  const projectsQuery = useQuery({
    queryKey: ["projects"],
    queryFn: api.listProjects,
  });
  // 全局教师模型配置（设置页拉取的模型列表 → 新建项目下拉框）
  const teacherQuery = useQuery({
    queryKey: ["teacher-settings"],
    queryFn: api.getTeacherSettings,
    retry: 0,
  });
  const currentProjectId = useUIStore((s) => s.currentProjectId);

  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<ProjectWithStats | null>(null);
  const [deleting, setDeleting] = useState<ProjectWithStats | null>(null);

  const invalidate = () =>
    queryClient.invalidateQueries({ queryKey: ["projects"] });

  const saveMut = useMutation({
    mutationFn: async (f: FormState) => {
      const payload = {
        name: f.name.trim(),
        description: f.description,
        teacher_model: f.teacher_model.trim(),
        teacher_endpoint: f.teacher_endpoint.trim(),
        api_key: f.api_key || null,
        student_model: f.student_model.trim() || null,
      };
      if (editing) return api.patchProject(editing.id, payload);
      return api.createProject(payload);
    },
    onSuccess: () => {
      invalidate();
      showToast("ok", editing ? "项目已更新" : "项目已创建");
      setFormOpen(false);
      setEditing(null);
    },
    onError: (e: Error) => showToast("err", e.message),
  });

  const deleteMut = useMutation({
    mutationFn: (id: number) => api.deleteProject(id),
    onSuccess: (_r, id) => {
      invalidate();
      if (currentProjectId === id) useUIStore.getState().setCurrentProject(null);
      showToast("ok", "项目已删除");
      setDeleting(null);
    },
    onError: (e: Error) => showToast("err", e.message),
  });

  const projects = projectsQuery.data ?? [];

  return (
    <div className="flex-1 flex flex-col overflow-hidden">
      <PageHeader
        title="项目管理"
        desc="每个项目独立留存题集、收集记录与导出产物（设计书 §6.1）"
      >
        <button
          className="btn-primary"
          onClick={() => {
            setEditing(null);
            setFormOpen(true);
          }}
        >
          ＋ 新建项目
        </button>
      </PageHeader>

      <div className="flex-1 overflow-y-auto px-6 py-4">
        {projectsQuery.isLoading && <Spinner />}
        {projectsQuery.isError && (
          <EmptyState
            icon="⚠️"
            title="项目列表加载失败"
            desc={String((projectsQuery.error as Error)?.message ?? "")}
          />
        )}
        {!projectsQuery.isLoading && projects.length === 0 && (
          <EmptyState
            icon="📁"
            title="还没有项目"
            desc="创建第一个项目，然后导入题集开始收集教师模型响应。"
            action={
              <button
                className="btn-primary"
                onClick={() => {
                  setEditing(null);
                  setFormOpen(true);
                }}
              >
                ＋ 新建项目
              </button>
            }
          />
        )}
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {projects.map((p) => (
            <div key={p.id} className="card flex flex-col gap-2">
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="font-medium text-slate-100 truncate">
                    {p.name}
                    {p.id === currentProjectId && (
                      <span className="tag bg-cyan-900/60 text-cyan-300 ml-2">
                        当前
                      </span>
                    )}
                  </div>
                  {p.description && (
                    <div className="text-xs text-slate-500 mt-1 line-clamp-2">
                      {p.description}
                    </div>
                  )}
                </div>
              </div>
              <div className="text-[11px] text-slate-500 truncate">
                教师模型：{p.teacher_model || "未配置"}
                {p.teacher_endpoint ? ` · ${p.teacher_endpoint}` : ""}
                {p.has_api_key ? " · 🔑" : ""}
              </div>
              <div className="flex items-center gap-1.5 flex-wrap">
                <StatChip label="总" value={p.stats.total} />
                <StatChip label="待" value={p.stats.pending ?? 0} />
                <StatChip label="成" value={p.stats.completed ?? 0} />
                <StatChip label="败" value={p.stats.failed ?? 0} />
              </div>
              <div className="flex items-center gap-2 pt-1 mt-auto">
                <button
                  className="btn-primary !py-1 text-xs"
                  onClick={() => onSelected(p.id)}
                >
                  进入工作区
                </button>
                <button
                  className="btn-ghost !py-1 text-xs"
                  onClick={() => {
                    setEditing(p);
                    setFormOpen(true);
                  }}
                >
                  编辑
                </button>
                <button
                  className="btn-danger !py-1 text-xs ml-auto"
                  onClick={() => setDeleting(p)}
                >
                  删除
                </button>
              </div>
            </div>
          ))}
        </div>
      </div>

      {formOpen && (
        <Modal
          title={editing ? "编辑项目" : "新建项目"}
          onClose={() => {
            setFormOpen(false);
            setEditing(null);
          }}
        >
          <ProjectForm
            initial={
              editing
                ? {
                    name: editing.name,
                    description: editing.description,
                    teacher_model: editing.teacher_model,
                    teacher_endpoint: editing.teacher_endpoint,
                    api_key: "",
                    student_model: editing.student_model ?? "",
                  }
                : EMPTY_FORM
            }
            hasKey={!!editing?.has_api_key}
            busy={saveMut.isPending}
            teacher={teacherQuery.data}
            onSubmit={(f) => saveMut.mutate(f)}
          />
        </Modal>
      )}

      {deleting && (
        <ConfirmModal
          title="删除项目"
          danger
          busy={deleteMut.isPending}
          message={`确定删除项目「${deleting.name}」？\n将级联删除其全部题集记录、导入批次与导出产物，不可恢复。`}
          confirmLabel="删除"
          onConfirm={() => deleteMut.mutate(deleting.id)}
          onClose={() => setDeleting(null)}
        />
      )}
    </div>
  );
}