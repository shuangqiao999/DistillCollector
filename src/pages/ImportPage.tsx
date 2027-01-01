import type { WorkflowPageProps } from "../workflow";
import { EmptyState, PageHeader } from "../components";

// M2 将实现：文件选择 → 解析预览 → 字段映射 → 确认入库 → 批次回滚（设计书 §5）
export default function ImportPage({ project, onGoProjects }: WorkflowPageProps) {
  if (!project) {
    return (
      <EmptyState
        icon="📥"
        title="尚未选择项目"
        desc="导入题集需要先创建或选择一个项目。"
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
      <PageHeader title="题集导入" desc={`项目：${project.name}`} />
      <EmptyState
        icon="🚧"
        title="导入功能建设中"
        desc="里程碑 M2：CSV/TXT/JSONL/JSON 解析、字段映射、预览确认、去重入库、错误报告与批次回滚。"
      />
    </div>
  );
}