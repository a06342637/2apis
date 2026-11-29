import type { ReactNode } from "react";
import type { MaintenanceQueueStatus } from "../api/types";
import { Card, Notice } from "../ui";

const LABELS: Record<string, string> = {
  refresh: "Token 预刷新", quota_probe: "额度探测", checkin: "签到",
  checkin_status: "签到状态", growth: "成长中心", activity: "活跃上报",
  account_list: "上游账号列表", account_switch: "上游账号切换",
};

export function MaintenanceQueuePanel({ status, stale, children }: {
  status: MaintenanceQueueStatus;
  stale: boolean;
  children: ReactNode;
}) {
  const kinds = Object.entries(status.by_kind);
  const isIdle = status.waiting === 0 && status.running === 0 && status.pending_probes === 0;
  return (
    <Card className="space-y-4 p-4" data-testid="maintenance-queue-panel">
      <div>
        <h3 className="text-sm font-semibold">账号维护队列</h3>
        <p className="mt-1 text-xs text-muted-foreground">
          所有渠道共用。后台与人工维护统一排队，同一凭证串行，不占用聊天的并发名额。
        </p>
      </div>
      {stale && (
        <Notice tone="warn">队列状态刷新失败，当前显示上次成功获取的快照。</Notice>
      )}
      <dl className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        {([
          ["运行中 / 上限", `${status.running} / ${status.concurrency}`],
          ["共享队列等待 / 容量", `${status.waiting} / ${status.capacity}`],
          ["即时额度探测待办 / 容量", `${status.pending_probes} / ${status.capacity}`],
          ["单渠道并发上限", Math.min(status.per_channel, status.concurrency)],
        ] as const).map(([label, value]) => (
          <div key={label} className="rounded-lg border border-border px-3 py-2">
            <dt className="text-xs text-muted-foreground">{label}</dt>
            <dd className="mt-1 text-lg font-semibold tabular-nums">{value}</dd>
          </div>
        ))}
      </dl>
      {kinds.length > 0 && (
        <ul className="space-y-1 text-xs" aria-label="各类任务排队情况">
          {kinds.map(([kind, item]) => (
            <li key={kind} className="flex flex-wrap justify-between gap-2 border-b border-border py-1.5">
              <span>{LABELS[kind] ?? kind}</span>
              <span className="text-muted-foreground">等待 {item.waiting} · 运行 {item.running}</span>
            </li>
          ))}
        </ul>
      )}
      {isIdle && <p className="text-xs text-muted-foreground">暂无排队或执行中的任务。</p>}
      <p className="text-xs text-muted-foreground">
        本次启动累计：释放名额 {status.released} · 超限拒绝 {status.rejected} · 取消 {status.cancelled}。
        详细情况可在「服务端日志」筛选「账号维护队列」。
      </p>
      <div className="border-t border-border pt-3">
        <h4 className="text-sm font-medium">并发与容量</h4>
        <p className="mb-2 mt-1 text-xs text-muted-foreground">
          点击页面上方「保存」后生效。调低上限不会中断已开始的任务；队列满时不发送上游请求。
        </p>
        {children}
      </div>
    </Card>
  );
}
