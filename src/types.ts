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

// ── 设置：全局教师模型配置（参照 Memora 设置页供应商预设）──

export interface ProviderPreset {
  slug: string;
  name: string;
  base_url: string;
  needs_key: boolean;
  is_local: boolean;
  note: string;
}

export interface TeacherSettings {
  provider: string;
  base_url: string;
  model: string;
  models: string[]; // 最近一次拉取的模型列表缓存（新建项目下拉框用）
  has_api_key: boolean;
}

export interface TeacherSettingsInput {
  provider?: string;
  base_url?: string;
  model?: string;
  api_key?: string | null; // null/掩码 = 不修改；"" = 清除
  models?: string[] | null;
}

// 全局裁判模型配置（导出评分门禁用；与教师同构、独立存储）
export interface JudgeSettings {
  provider: string;
  base_url: string;
  model: string;
  models: string[];
  has_api_key: boolean;
}

export type JudgeSettingsInput = TeacherSettingsInput;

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
  success?: number;
  failed?: number;
  status?: string;
  message?: string;
  [key: string]: unknown;
}

// ── 教师模型收集（设计书 §6.3/§8）──

export interface CollectStatus {
  active: boolean;
  by_status: Record<string, number>;
}

export interface RecoveryInfo {
  reset: number;
  projects: Record<string, number>;
}

export interface ReviewMark {
  approved: boolean;
  reviewed_at?: string;
}

export interface RecordBrief {
  id: number;
  batch_id: number | null;
  status: string;
  prompt_preview: string;
  prompt_chars: number;
  has_system: boolean;
  response_preview: string;
  response_chars: number;
  error_message: string | null;
  attempt_count: number;
  source_file: string | null;
  source_row: number | null;
  review: ReviewMark | null; // null=未抽检
  updated_at: string | null;
}

export interface RecordDetail extends RecordBrief {
  prompt_text: string;
  system_prompt: string | null;
  teacher_response: string | null;
  metadata_json: string;
  created_at: string | null;
}

export interface AttemptBrief {
  id: number;
  model: string;
  status: string;
  error: string | null;
  latency_ms: number | null;
  response_preview: string;
  created_at: string | null;
}

export interface RecordsPage {
  records: RecordBrief[];
  total: number;
  limit: number;
  offset: number;
}

// ── 复核与导出（设计书 §9）──

export interface ReviewStats {
  approved: number;
  rejected: number;
  unreviewed: number;
}

export interface ExportFiltersInput {
  min_response_chars?: number;
  tag?: string;
  include_unreviewed?: boolean;
  exclude_rejected?: boolean;
  dedup_responses?: boolean;
  pii_policy?: "off" | "mask" | "drop";
  val_ratio?: number;
  test_ratio?: number;
  seed?: number;
  // LLM 裁判评分门禁
  score_min?: number | null;
  judge_source?: "auto" | "teacher" | "custom"; // auto=有全局裁判用之，否则教师自评
  judge_endpoint?: string;
  judge_model?: string;
  judge_api_key?: string; // 只写：后端永不回传明文（掩码为 "***"）
  judge_concurrency?: number;
}

export interface JudgeGateStats {
  enabled: boolean;
  score_min: number | null;
  judge_source?: string;
  judged: number;
  cache_hits: number;
  dropped: number;
  failed: number;
  avg: number | null;
}

export interface GateStats {
  eligible: number;
  format_dropped: number;
  too_short: number;
  rejected_excluded: number;
  unreviewed_excluded: number;
  tag_dropped: number;
  pii: { policy_hits: Record<string, number>; dropped: number };
  dedup_removed: number;
  judge?: JudgeGateStats;
  review: { approved: number; rejected: number; unreviewed: number };
  final: number;
}

export interface ExportPreview {
  gates: GateStats;
  split: Record<string, number>;
  scoring?: {
    enabled: boolean;
    score_min: number;
    judge_source: "global" | "teacher" | "custom"; // 解析后的实际来源
    judge_endpoint: string;
    judge_model: string;
    self_judging: boolean; // 裁判 == 项目教师模型（自评分）
    candidates: number;
    note: string;
  };
}

export interface ExportFileEntry {
  name: string;
  rows: number;
  sha256: string;
}

export interface ExportJob {
  id: number;
  project_id: number;
  status: string; // running / completed / failed
  row_count: number;
  output_dir: string;
  manifest_path: string | null;
  files: string[];
  filters: ExportFiltersInput;
  error: string | null;
  created_at: string | null;
}

// ── AI 出题生成（题集来源扩展：自然语言 → 教师模型出题 → CSV → 自动入库）──

export interface QgenTopic {
  name: string;
  count: number;
}

export interface QgenPlan {
  total: number;
  subject: string;
  style: string;
  extra: string;
  topics: QgenTopic[];
  difficulty: { 易: number; 中: number; 难: number }; // 相对权重
}

export type QgenPlanInput = Omit<QgenPlan, "difficulty"> & {
  difficulty: Record<string, number>;
};

export interface QgenJob {
  id: number;
  project_id: number;
  status: "running" | "completed" | "cancelled" | "failed";
  request_text: string; // 原始自然语言需求（留痕）
  plan: QgenPlan | Record<string, never>;
  total_planned: number;
  generated: number;
  dup_dropped: number;
  failed_batches: number;
  model: string;
  has_csv: boolean;
  batch_id: number | null; // 自动入库产生的导入批次
  error: string | null;
  created_at: string | null;
}

// ── Token 用量统计（参照 Memora v0.14.0：append-only 计量 + 聚合视图）──

export interface TokenUsageRow {
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  reasoning_tokens: number;
}

export interface TokenUsageScene extends TokenUsageRow {
  scene: string; // collect / judge / qgen_plan / qgen_batch
}

export interface TokenUsageDay extends TokenUsageRow {
  date: string; // YYYY-MM-DD
}

export interface TokenUsageRecent {
  id: number;
  project_id: number | null;
  scene: string;
  model: string;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  reasoning_tokens: number;
  created_at: string | null;
}

export interface TokenUsageSummary {
  totals: TokenUsageRow;
  scenes: TokenUsageScene[];
  daily: TokenUsageDay[];
  recent: TokenUsageRecent[];
}