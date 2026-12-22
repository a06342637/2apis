import { useCallback, useEffect, useState } from "react";
import { Gift, RefreshCw, X } from "lucide-react";
import { api } from "../api/client";
import type {
  Credential,
  RaccoonClaimTarget,
  RaccoonNewUserTask,
  RaccoonNewUserTaskKey,
} from "../api/types";
import { useDialogFocus } from "../hooks/useDialogFocus";
import { errorText } from "../lib/errors";
import { Badge, Button, Notice, Tabs } from "../ui";

type TaskTab = "all" | RaccoonNewUserTaskKey;

const TASK_TAB_OPTIONS: { value: TaskTab; label: string }[] = [
  { value: "all", label: "全部三端" },
  { value: "register_pack", label: "注册礼包" },
  { value: "desktop_login", label: "桌面端" },
  { value: "mobile_login", label: "移动端" },
];

export function RaccoonTasksDialog({
  credential,
  onClose,
  onClaimed,
}: {
  credential: Credential;
  onClose: () => void;
  onClaimed: (message: string) => void;
}) {
  const [tasks, setTasks] = useState<RaccoonNewUserTask[]>([]);
  const [tab, setTab] = useState<TaskTab>("all");
  const [loading, setLoading] = useState(true);
  const [claiming, setClaiming] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const busy = claiming !== null;
  const dialogRef = useDialogFocus<HTMLDivElement>(busy ? undefined : onClose);

  const loadTasks = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const response = await api.raccoonTasks(credential.id);
      setTasks(Array.isArray(response?.tasks) ? response.tasks : []);
    } catch (caught) {
      setError(errorText(caught, "读取三端新人任务状态失败"));
    } finally {
      setLoading(false);
    }
  }, [credential.id]);

  useEffect(() => {
    void loadTasks();
  }, [loadTasks]);

  const claim = async (targets?: RaccoonClaimTarget[]) => {
    if (busy) return;
    const key = targets ? targets.join(",") : "all";
    setClaiming(key);
    setNotice(null);
    setError(null);
    try {
      const response = await api.claimRaccoonPoints(credential.id, targets);
      if (Array.isArray(response?.tasks) && response.tasks.length > 0) setTasks(response.tasks);
      const summary = (response?.results ?? [])
        .map((item) =>
          item.granted
            ? `${item.label} +${item.points}`
            : `${item.label}已领取过`,
        )
        .join("；");
      const message =
        response.granted_points > 0
          ? `领取成功（+${response.granted_points} 积分）：${summary}`
          : `无需重复领取：${summary}`;
      setNotice(message);
      onClaimed(message);
    } catch (caught) {
      setError(errorText(caught, "领取积分失败"));
    } finally {
      setClaiming(null);
    }
  };

  const visibleTasks = tab === "all" ? tasks : tasks.filter((item) => item.key === tab);
  const hasUnclaimed = tasks.some((item) => item.claimable && !item.completed);

  return (
    <div
      className="fixed inset-0 z-50 grid place-items-center bg-black/50 p-4 backdrop-blur-sm"
      onClick={() => !busy && onClose()}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="raccoon-tasks-title"
        data-testid="raccoon-tasks-dialog"
        onClick={(event) => event.stopPropagation()}
        className="max-h-[90vh] w-full max-w-xl space-y-3 overflow-y-auto rounded-xl border border-border bg-card p-5 shadow-xl"
      >
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2 id="raccoon-tasks-title" className="flex items-center gap-1.5 text-sm font-semibold">
              <Gift className="size-4" /> 小浣熊 · 新人三端积分
            </h2>
            <p className="mt-0.5 text-xs text-muted-foreground">
              {credential.nickname || credential.id.slice(0, 12)}
            </p>
          </div>
          <Button
            size="icon"
            variant="ghost"
            aria-label="关闭"
            data-testid="raccoon-tasks-close"
            disabled={busy}
            onClick={onClose}
          >
            <X className="size-4" />
          </Button>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2">
          <Tabs
            value={tab}
            options={TASK_TAB_OPTIONS}
            onChange={(value) => setTab(value as TaskTab)}
            testId="raccoon-tasks-tabs"
            compact
          />
          <div className="flex items-center gap-1.5">
            <Button
              size="sm"
              variant="ghost"
              disabled={loading || busy}
              data-testid="raccoon-tasks-refresh"
              onClick={() => void loadTasks()}
            >
              <RefreshCw className="size-3.5" /> 刷新
            </Button>
            <Button
              size="sm"
              variant="primary"
              disabled={loading || busy}
              data-testid="raccoon-tasks-claim-all"
              onClick={() => void claim()}
            >
              {claiming === "all"
                ? "领取中…"
                : hasUnclaimed
                  ? "一键领取未领端"
                  : "重试领取两端"}
            </Button>
          </div>
        </div>

        {notice && (
          <div data-testid="raccoon-tasks-notice">
            <Notice tone="ok">{notice}</Notice>
          </div>
        )}
        {error && (
          <div data-testid="raccoon-tasks-error">
            <Notice tone="danger">{error}</Notice>
          </div>
        )}

        {loading ? (
          <p className="py-6 text-center text-xs text-muted-foreground" data-testid="raccoon-tasks-loading">
            正在查询三端任务状态…
          </p>
        ) : (
          <div className="space-y-2" data-testid="raccoon-tasks-list">
            {visibleTasks.map((task) => (
              <div
                key={task.key}
                data-testid={`raccoon-task-${task.key}`}
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border p-3"
              >
                <div className="min-w-0 flex-1 space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-medium">{task.label}</span>
                    <Badge tone={task.completed ? "ok" : "warn"}>
                      {task.completed ? "已到账" : task.claimable ? "待领取" : task.status}
                    </Badge>
                    <span className="text-xs font-medium text-primary">+{task.points} 积分</span>
                  </div>
                  <p className="text-xs text-muted-foreground">{task.description}</p>
                </div>
                {task.claimable ? (
                  <Button
                    size="sm"
                    variant={task.completed ? "ghost" : "default"}
                    disabled={busy}
                    data-testid={`raccoon-claim-${task.key}`}
                    onClick={() => void claim([task.key as RaccoonClaimTarget])}
                  >
                    {claiming === task.key
                      ? "领取中…"
                      : task.completed
                        ? "重新校验"
                        : `单独领取 +${task.points}`}
                  </Button>
                ) : (
                  <span className="text-xs text-muted-foreground">注册自动到账</span>
                )}
              </div>
            ))}
          </div>
        )}

        <p className="text-[11px] text-muted-foreground">
          说明：注册礼包、桌面端、移动端各 3000 积分（共 9000），均幂等发放、不可重复刷取；其余
          3000（活跃与首充）为受邀专属任务，需上游真实活跃/付费触发。
        </p>
      </div>
    </div>
  );
}
