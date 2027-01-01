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

// ── 题集导入（设计书 §5/§6.2）──

export interface ImportBatch {
  id: number;
  project_id: number;
  source_filename: string;
  source_format: string;
  file_hash: string;
  encoding: string | null;
  total_rows: number;
  success_rows: number;
  skipped_rows: number;
  failed_rows: number;
  status: string; // parsing / preview / committed / failed / rolled_back
  error: string | null;
  has_error_report: boolean;
  created_at: string;
}

export interface ImportSample {
  row: number;
  data: Record<string, unknown> | string;
}

export interface ImportPreview {
  batch_id: number;
  status: string;
  format: string;
  encoding: string;
  columns: string[];
  samples: ImportSample[];
  total_rows: number;
  empty_rows: number;
  bad_rows: number;
  dup_rows: number;
  file_size: number;
}

export interface CommitInput {
  mapping: {
    prompt?: string;
    system_prompt?: string;
    metadata?: string[];
    include_unmapped?: boolean;
  };
  dedup_policy: "skip" | "overwrite" | "mark";
  error_policy: "record_and_continue" | "fail_fast";
  max_prompt_chars?: number | null;
}

export interface ProgressEvent {
  type: string;
  phase?: string;
  processed?: number;
  total?: number;
  status?: string;
  message?: string;
  [key: string]: unknown;
}