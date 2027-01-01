import type { WorkflowPageProps } from "../workflow";
import { EmptyState, PageHeader } from "../components";

// M3 将实现：教师模型配置 → 批量收集 → 并发/重试 → SSE 进度 → 单条录入
export default function CollectPage({ project, onGoProjects }: WorkflowPageProps) {
  if (!project) {
    return (
      <EmptyState
        icon="⚡"
        title="尚未选择项目"
        desc="收集教师模型响应需要先创建或选择一个项目。"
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
      <PageHeader title="教师模型收集" desc={`项目：${project.name}`} />
      <EmptyState
        icon="🚧"
        title="收集功能建设中"
        desc="里程碑 M3：OpenAI 兼容 / Ollama 端点适配、并发调度、指数退避重试、SSE 进度、单条提示录入。"
      />
    </div>
  );
}