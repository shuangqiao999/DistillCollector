// ── 工作流页共享 props ──
import type { ProjectWithStats } from "./types";

export interface WorkflowPageProps {
  project: ProjectWithStats | null;
  showToast: (kind: "ok" | "err", text: string) => void;
  onGoProjects: () => void;
}