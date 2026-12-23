import { BellRing, CheckCheck } from "lucide-react";
import { useState } from "react";
import { ALERT_RULE_LABEL, alertMessage, alertScopeLabel, formatTime } from "../api/display";
import { useAlerts, useDeleteAllAlerts, useReadAllAlerts, useResolveAlert } from "../api/hooks";
import { useSessionContext } from "../Layout";
import { useDialogFocus } from "../hooks/useDialogFocus";
import { useSort } from "../hooks/useSort";
import { PageHeader } from "../components/PageHeader";
import { PageSkeleton } from "../components/PageSkeleton";
import { Pagination } from "../components/Pagination";
import { SortableHead } from "../components/SortableHead";
import {
  Badge,
  Button,
  EmptyState,
  Notice,
  Panel,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "../ui";

/** 严重度 → 徽标色调：critical 红、warning 黄，未知回落到中性。 */
function severityTone(severity: string): "danger" | "warn" | "muted" {
  if (severity === "critical") return "danger";
  if (severity === "warning") return "warn";
  return "muted";
}

export function AlertsPage() {
  const session = useSessionContext();
  const { sort, order, toggle } = useSort("ts", "desc", { ts: "desc" });
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(10);
  // 30 秒轮询：告警是「刚刚发生了什么」，用户停留时自动刷新。
  const { data, isLoading, isFetching, isError } = useAlerts(
    session.username, 30_000, sort, order, pageSize, page * pageSize);
  const resolve = useResolveAlert(session.username);
  const readAll = useReadAllAlerts(session.username);
  const deleteAll = useDeleteAllAlerts(session.username);
  const [confirmDelete, setConfirmDelete] = useState(false);

  const alerts = data?.alerts ?? [];
  const total = data?.total ?? 0;
  // 后端总数跨分页；旧响应缺字段时不把当前页已读误当成全表已读。
  const hasUnread = data?.unread_total !== undefined
    ? data.unread_total > 0
    : alerts.some((alert) => alert.read_at == null) || total > alerts.length;
  // 正在处置的那条：只禁用它自己的按钮，别把整张表锁住
  const resolvingId = resolve.isPending ? resolve.variables : undefined;

  // 换排序 = 换数据集：回到第一页，避免停在越界页码上（空白）
  const toggleSort = (columnKey: string) => {
    toggle(columnKey);
    setPage(0);
  };
  const changePageSize = (size: number) => {
    setPageSize(size);
    setPage(0);
  };

  return (
    <div className="space-y-6" data-testid="alerts-page">
      <PageHeader
        eyebrow="运维"
        title="运维告警"
        description="后台周期评估九类规则：凭证池耗尽、任务连续失败、token 临近到期、上游错误率、单 Key 用量、非工作时段请求、成本预算、渠道零成功、签到连续失败。同一事件仅首次记录并推送，持续期间不重复提醒，重启后仍去重；恢复只更新原记录，不另发通知。恢复后再发生可重新提醒；签到失败每天每账号最多一次，token 到期通知按单账号最小间隔去重（默认 24 小时，可在「设置 → 账号维护 → token 预刷新」调整）。规则已下线或误报时可手动标记恢复。"
        icon={<BellRing className="size-5" />}
      />

      <div className="flex flex-wrap items-center gap-3">
        <Button
          size="sm"
          data-testid="alerts-read-all"
          disabled={isLoading || isError || isFetching || readAll.isPending || deleteAll.isPending || !hasUnread}
          onClick={() => readAll.mutate()}
        >
          <CheckCheck className="mr-1 size-3" />
          {readAll.isPending ? "标记中…" : "全部标记已读"}
        </Button>
        <span className="text-xs text-muted-foreground">
          覆盖所有分页的历史告警（含已恢复记录），不改变告警恢复状态。
        </span>
      </div>
      <Button variant="danger" size="sm" data-testid="alerts-delete-all"
              disabled={isLoading || isError || isFetching || readAll.isPending || deleteAll.isPending || total === 0}
              onClick={() => { deleteAll.reset(); setConfirmDelete(true); }}>
        删除全部通知
      </Button>
      {confirmDelete && (
        <DeleteAlertsDialog total={total} busy={deleteAll.isPending}
          onCancel={() => setConfirmDelete(false)}
          onConfirm={() => deleteAll.mutate(undefined, { onSuccess: () => {
            setPage(0); setConfirmDelete(false);
          } })} />
      )}
      {deleteAll.isError && (
        <div data-testid="delete-all-error" role="alert">
          <Notice tone="danger" className="text-sm">
            删除全部通知失败：{deleteAll.error instanceof Error ? deleteAll.error.message : "未知错误"}
          </Notice>
        </div>
      )}
      {readAll.isError && (
        <div data-testid="read-all-error" role="alert">
          <Notice tone="danger" className="text-sm">
            全部标记已读失败：{readAll.error instanceof Error ? readAll.error.message : "未知错误"}
          </Notice>
        </div>
      )}

      {resolve.isError && (
        <div data-testid="resolve-error" role="alert">
          <Notice tone="danger" className="text-sm">
            标记恢复失败：{resolve.error instanceof Error ? resolve.error.message : "未知错误"}
          </Notice>
        </div>
      )}

      <Panel
        title={`最近告警${data ? `（共 ${total} 条）` : ""}`}
        aria-label="告警记录"
      >
        {isLoading ? (
          <PageSkeleton variant="table" rows={5} />
        ) : isError ? (
          // 加载失败不是「无告警」：此前显示「暂无告警记录…一切正常时保持空白」，
          // 用户会把故障读成「系统健康」，故障被完全吞掉。
          <EmptyState
            icon={<BellRing className="size-5" />}
            title="告警记录加载失败"
            description="服务暂时不可用或会话已过期，请稍后重试。"
            data-testid="alerts-error-state"
          />
        ) : alerts.length === 0 ? (
          <EmptyState
            icon={<BellRing className="size-5" />}
            title="暂无告警记录"
            description="后台评估命中风险后在此通知；清空列表不代表故障已恢复。"
            data-testid="no-alerts"
          />
        ) : (
          <>
            <Table data-testid="alerts-table" cards>
              <TableHeader>
                <TableRow>
                  <SortableHead label="时间" columnKey="ts" active={sort === "ts"}
                                direction={order} onToggle={toggleSort} testId="sort-ts" />
                  <SortableHead label="级别" columnKey="severity" active={sort === "severity"}
                                direction={order} onToggle={toggleSort} testId="sort-severity" />
                  <SortableHead label="规则" columnKey="rule" active={sort === "rule"}
                                direction={order} onToggle={toggleSort} testId="sort-rule" />
                  <SortableHead label="对象" columnKey="scope" active={sort === "scope"}
                                direction={order} onToggle={toggleSort} testId="sort-scope" />
                  <TableHead>说明</TableHead>
                  <SortableHead label="推送" columnKey="delivered" active={sort === "delivered"}
                                direction={order} onToggle={toggleSort} testId="sort-delivered" />
                  <TableHead>阅读</TableHead>
                  <TableHead>操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {alerts.map((alert) => (
                  <TableRow key={alert.id} data-testid={`alert-row-${alert.id}`}>
                    <TableCell label="时间" className="whitespace-nowrap text-xs tabular-nums">
                      {formatTime(alert.ts)}
                    </TableCell>
                    <TableCell label="级别">
                      {alert.resolved_at !== null ? (
                        <Badge tone="ok" dot>
                          已恢复
                        </Badge>
                      ) : (
                        <Badge tone={severityTone(alert.severity)} dot>
                          {alert.severity === "critical" ? "严重" : "警告"}
                        </Badge>
                      )}
                    </TableCell>
                    <TableCell label="规则" className="text-xs">
                      {ALERT_RULE_LABEL[alert.rule] ?? alert.rule}
                    </TableCell>
                    <TableCell label="对象" className="text-xs">
                      <span title={alert.scope}>{alertScopeLabel(alert)}</span>
                    </TableCell>
                    <TableCell label="说明" className="text-xs">{alertMessage(alert)}</TableCell>
                    <TableCell label="推送">
                      {alert.delivered === 1 ? (
                        <Badge tone="ok" dot>
                          已推送
                        </Badge>
                      ) : (
                        <Badge tone="muted">
                          {alert.delivery_error ? "推送失败" : "站内"}
                        </Badge>
                      )}
                    </TableCell>
                    <TableCell label="阅读">
                      <Badge tone={alert.read_at == null ? "warn" : "muted"}>
                        {alert.read_at == null ? "未读" : "已读"}
                      </Badge>
                    </TableCell>
                    <TableCell label="操作">
                      {alert.resolved_at === null ? (
                        <Button
                          size="sm"
                          variant="ghost"
                          data-testid={`alert-resolve-${alert.id}`}
                          disabled={resolvingId === alert.id}
                          onClick={() => resolve.mutate(alert.id)}
                        >
                          <CheckCheck className="mr-1 size-3" />
                          标记恢复
                        </Button>
                      ) : (
                        <span className="text-xs text-muted-foreground">—</span>
                      )}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            <Pagination
              testId="alerts"
              page={page}
              pageSize={pageSize}
              total={total}
              busy={isFetching}
              onPageChange={setPage}
              onPageSizeChange={changePageSize}
            />
          </>
        )}
      </Panel>

      <Notice tone="muted">
        告警记录与请求明细同一保留期（默认 90 天），由后台清理任务裁剪。
        webhook 地址与各规则阈值见「任务与配置」页的「运维告警」卡片。
        「标记恢复」用于规则已下线或误报等后台无法自动判定的情况，操作会记入审计。
      </Notice>
    </div>
  );
}

function DeleteAlertsDialog({ total, busy, onCancel, onConfirm }: {
  total: number; busy: boolean; onCancel: () => void; onConfirm: () => void;
}) {
  const ref = useDialogFocus<HTMLDivElement>(busy ? undefined : onCancel);
  return (
    <div className="fixed inset-0 z-50 grid place-items-center bg-black/50 p-4 backdrop-blur-sm">
      <div ref={ref} role="dialog" aria-modal="true" aria-label="删除全部告警通知"
           className="w-full max-w-md space-y-3 rounded-xl border border-border bg-card p-5 shadow-xl">
        <h2 className="text-sm font-semibold">删除全部告警通知</h2>
        <p className="text-sm text-muted-foreground">
          将删除所有分页的全部 {total} 条通知（含已读、未读和已恢复记录），不可撤销。
          此操作仅清空通知列表，不解除故障，持续事件不重报；故障恢复后再次发生仍会通知。
        </p>
        <div className="flex justify-end gap-2">
          <Button variant="ghost" data-testid="alerts-delete-cancel" disabled={busy} onClick={onCancel}>取消</Button>
          <Button variant="danger" data-testid="alerts-delete-confirm" disabled={busy} onClick={onConfirm}>
            {busy ? "删除中…" : "确认删除全部"}
          </Button>
        </div>
      </div>
    </div>
  );
}
