import type { WorkflowPageProps } from "../workflow";
import { EmptyState, PageHeader } from "../components";

// M4 将实现：记录筛选 → 人工抽检标记 → 通过/驳回
export default function ReviewPage({ project, onGoProjects }: WorkflowPageProps) {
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
      <PageHeader title="数据复核" desc={`项目：${project.name}`} />
      <EmptyState
        icon="🚧"
        title="复核功能建设中"
        desc="里程碑 M4：按状态/长度/标签筛选、prompt 与响应对照、人工抽检标记。"
      />
    </div>
  );
}