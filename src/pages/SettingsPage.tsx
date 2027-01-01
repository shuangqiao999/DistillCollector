import { useQuery } from "@tanstack/react-query";
import { api } from "../api";
import { PageHeader, Spinner } from "../components";

function InfoRow({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-start justify-between gap-4 py-2 border-b border-slate-800/60 last:border-0">
      <span className="text-xs text-slate-500 shrink-0">{label}</span>
      <span className="text-xs text-slate-300 text-right break-all">{value}</span>
    </div>
  );
}

export default function SettingsPage({
  showToast,
}: {
  showToast: (kind: "ok" | "err", text: string) => void;
}) {
  const healthQuery = useQuery({
    queryKey: ["health"],
    queryFn: api.health,
    refetchInterval: 10_000,
    retry: 1,
  });
  const infoQuery = useQuery({
    queryKey: ["system-info"],
    queryFn: api.systemInfo,
    retry: 1,
  });

  const info = infoQuery.data;
  const health = healthQuery.data;

  return (
    <div className="flex-1 flex flex-col overflow-hidden">
      <PageHeader title="设置" desc="运行状态与本地数据位置" />
      <div className="flex-1 overflow-y-auto px-6 py-4 max-w-2xl">
        <div className="card mb-4">
          <div className="text-sm font-medium text-slate-200 mb-2">
            运行状态
          </div>
          {healthQuery.isLoading && <Spinner />}
          {health && (
            <>
              <InfoRow
                label="后端服务"
                value={`${health.status} · v${health.version} · PID ${health.pid}`}
              />
              <InfoRow
                label="本地 API"
                value="127.0.0.1（仅回环，Bearer token 鉴权）"
              />
            </>
          )}
          {!health && healthQuery.isError && (
            <div className="text-xs text-rose-400">
              后端未就绪：{String((healthQuery.error as Error)?.message)}
            </div>
          )}
        </div>

        <div className="card mb-4">
          <div className="text-sm font-medium text-slate-200 mb-2">
            本地数据（设计书 §13）
          </div>
          {infoQuery.isLoading && <Spinner />}
          {info && (
            <>
              <InfoRow label="数据目录" value={info.data_dir} />
              <InfoRow label="上传留存" value={info.uploads_dir} />
              <InfoRow label="导出目录" value={info.exports_dir} />
              <InfoRow
                label="单文件上限"
                value={`${info.limits.max_file_mb} MB / ${info.limits.max_rows.toLocaleString()} 行`}
              />
              <InfoRow
                label="单条 prompt 上限"
                value={`${info.limits.max_prompt_chars.toLocaleString()} 字符`}
              />
              <InfoRow
                label="运行模式"
                value={info.desktop_mode ? "桌面（鉴权开启）" : "开发（鉴权豁免）"}
              />
            </>
          )}
        </div>

        <div className="card">
          <div className="text-sm font-medium text-slate-200 mb-2">关于</div>
          <p className="text-xs text-slate-500 leading-relaxed">
            DistillCollector / 蒸馏采集器：本地优先的桌面应用，批量收集教师模型响应，
            留存数据可导出为蒸馏/微调可用的标准 messages JSONL。
            除教师模型 API 外，所有功能离线可用；API Key 优先存入系统密钥库。
          </p>
          <button
            className="btn-ghost !py-1 text-xs mt-3"
            onClick={() => {
              showToast("ok", "数据仅存储在本机，未配置任何云端同步");
            }}
          >
            隐私说明
          </button>
        </div>
      </div>
    </div>
  );
}