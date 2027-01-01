// ── 类型定义（与后端 API 响应对齐）──

export interface ProjectStats {
  total: number;
  pending?: number;
  running?: number;
  completed?: number;
  failed?: number;
  skipped?: number;
}

export interface Project {
  id: number;
  name: string;
  description: string;
  teacher_model: string;
  teacher_endpoint: string;
  student_model: string | null;
  has_api_key: boolean;
  created_at: string;
  updated_at: string;
}

export interface ProjectWithStats extends Project {
  stats: ProjectStats;
}

export interface Health {
  status: string;
  app: string;
  version: string;
  pid: number;
}

export interface SystemInfo {
  version: string;
  data_dir: string;
  uploads_dir: string;
  exports_dir: string;
  desktop_mode: boolean;
  limits: {
    max_file_mb: number;
    max_rows: number;
    max_prompt_chars: number;
  };
}

export interface ProjectCreateInput {
  name: string;
  description?: string;
  teacher_model?: string;
  teacher_endpoint?: string;
  student_model?: string | null;
  api_key?: string | null;
}

export type ProjectPatchInput = Partial<ProjectCreateInput>;