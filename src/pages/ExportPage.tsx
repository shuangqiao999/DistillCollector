import type { WorkflowPageProps } from "../workflow";
import { EmptyState, PageHeader } from "../components";

// M4 将实现：导出筛选 → 质量门禁 → messages JSONL + manifest.json
export default function ExportPage({ project, onGoProjects }: WorkflowPageProps) {
  if (!project) {
    return (
      <EmptyState
        icon="📤"
        title="尚未选择项目"
        desc="导出蒸馏数据集需要先创建或选择一个项目。"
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
      <PageHeader title="导出" desc={`项目：${project.name}`} />
      <EmptyState
        icon="🚧"
        title="导出功能建设中"
        desc="里程碑 M4：质量门禁（格式/去重/PII/评测隔离）、messages JSONL、manifest.json 可追溯。"
      />
    </div>
  );
}