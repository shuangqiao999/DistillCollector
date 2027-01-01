// ── 共享 UI 组件（对齐 Memora 的暗色卡片风格）──
import type { ReactNode } from "react";

export function PageHeader({
  title,
  desc,
  children,
}: {
  title: string;
  desc?: string;
  children?: ReactNode;
}) {
  return (
    <div className="shrink-0 flex items-start justify-between gap-4 px-6 pt-5 pb-4 border-b border-slate-800">
      <div className="min-w-0">
        <h1 className="text-lg font-semibold text-slate-100">{title}</h1>
        {desc && <p className="text-xs text-slate-500 mt-1">{desc}</p>}
      </div>
      {children && <div className="shrink-0 flex items-center gap-2">{children}</div>}
    </div>
  );
}

export function EmptyState({
  icon,
  title,
  desc,
  action,
}: {
  icon: string;
  title: string;
  desc?: string;
  action?: ReactNode;
}) {
  return (
    <div className="flex-1 flex flex-col items-center justify-center text-center px-6 py-16">
      <div className="text-4xl mb-3">{icon}</div>
      <div className="text-slate-300 font-medium">{title}</div>
      {desc && <div className="text-xs text-slate-500 mt-2 max-w-md">{desc}</div>}
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}

export function Modal({
  title,
  onClose,
  children,
  footer,
  wide,
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  wide?: boolean;
}) {
  return (
    <div
      className="fixed inset-0 z-40 bg-black/60 flex items-center justify-center p-4"
      onClick={onClose}
    >
      <div
        className={`bg-slate-900 border border-slate-700 rounded-xl shadow-2xl w-full ${
          wide ? "max-w-3xl" : "max-w-md"
        } max-h-[85vh] flex flex-col`}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="shrink-0 flex items-center justify-between px-5 py-3 border-b border-slate-800">
          <div className="text-sm font-semibold text-slate-100">{title}</div>
          <button
            onClick={onClose}
            className="text-slate-500 hover:text-slate-300 cursor-pointer text-lg leading-none"
          >
            ×
          </button>
        </div>
        <div className="flex-1 overflow-y-auto px-5 py-4">{children}</div>
        {footer && (
          <div className="shrink-0 flex justify-end gap-2 px-5 py-3 border-t border-slate-800">
            {footer}
          </div>
        )}
      </div>
    </div>
  );
}

export function ConfirmModal({
  title,
  message,
  confirmLabel = "确认",
  danger,
  busy,
  onConfirm,
  onClose,
}: {
  title: string;
  message: string;
  confirmLabel?: string;
  danger?: boolean;
  busy?: boolean;
  onConfirm: () => void;
  onClose: () => void;
}) {
  return (
    <Modal
      title={title}
      onClose={onClose}
      footer={
        <>
          <button className="btn-ghost" onClick={onClose} disabled={busy}>
            取消
          </button>
          <button
            className={danger ? "btn-danger" : "btn-primary"}
            onClick={onConfirm}
            disabled={busy}
          >
            {busy ? "处理中…" : confirmLabel}
          </button>
        </>
      }
    >
      <p className="text-sm text-slate-300 leading-relaxed whitespace-pre-wrap">
        {message}
      </p>
    </Modal>
  );
}

const STATUS_COLORS: Record<string, string> = {
  pending: "bg-slate-700/60 text-slate-300",
  running: "bg-sky-900/60 text-sky-300",
  completed: "bg-emerald-900/60 text-emerald-300",
  failed: "bg-rose-900/60 text-rose-300",
  skipped: "bg-amber-900/60 text-amber-300",
  committed: "bg-emerald-900/60 text-emerald-300",
  parsing: "bg-sky-900/60 text-sky-300",
  preview: "bg-sky-900/60 text-sky-300",
  rolled_back: "bg-slate-700/60 text-slate-400",
};

export function StatusTag({ status }: { status: string }) {
  const cls = STATUS_COLORS[status] || "bg-slate-800 text-slate-300";
  return <span className={`tag ${cls}`}>{status}</span>;
}

export function StatChip({
  label,
  value,
  className = "",
}: {
  label: string;
  value: number | string;
  className?: string;
}) {
  return (
    <span
      className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-slate-800/80 border border-slate-700 text-[11px] text-slate-300 ${className}`}
    >
      <span className="text-slate-500">{label}</span>
      <span className="font-semibold">{value}</span>
    </span>
  );
}

export function Spinner({ label = "加载中…" }: { label?: string }) {
  return (
    <div className="flex items-center gap-2 text-sm text-slate-500 py-8 justify-center">
      <span className="w-4 h-4 border-2 border-slate-600 border-t-cyan-500 rounded-full animate-spin" />
      {label}
    </div>
  );
}