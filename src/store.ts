// ── 全局 UI 状态（Zustand，设计书 §3 技术选型）──
import { create } from "zustand";

interface UIState {
  /** 当前工作项目（导入/收集/复核/导出页围绕它展开）；null = 未选择 */
  currentProjectId: number | null;
  setCurrentProject: (id: number | null) => void;
}

export const useUIStore = create<UIState>((set) => ({
  currentProjectId: null,
  setCurrentProject: (id) => set({ currentProjectId: id }),
}));