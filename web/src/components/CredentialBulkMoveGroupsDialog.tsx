import { FolderInput } from "lucide-react";
import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { ApiError } from "../api/client";
import { moveCredentialToGroup } from "../api/credentialGroups";
import { providerLabel } from "../api/providers";
import type { Credential, CredentialGroup, Provider } from "../api/types";
import { useDialogFocus } from "../hooks/useDialogFocus";
import { errorText } from "../lib/errors";
import { Button, Notice } from "../ui";

const MOVE_WORKERS = 4;
type Failure = { id: string; label: string; message: string; conflict: boolean };

/** Only move the captured, still visible selection; never replace a group's full membership. */
export function CredentialBulkMoveGroupsDialog({
  ids, provider, credentials, groups, loading, onRetry, onCompleted, onBusyChange, isCurrent, onClose,
}: {
  ids: string[];
  provider: Provider;
  credentials: Credential[];
  groups: CredentialGroup[] | undefined;
  loading: boolean;
  onRetry: () => Promise<CredentialGroup[] | undefined>;
  onCompleted: (ids: string[], failed: number) => void;
  onBusyChange: (busy: boolean) => void;
  isCurrent: () => boolean;
  onClose: () => void;
}) {
  const [snapshot, setSnapshot] = useState(groups);
  const [target, setTarget] = useState<string | null | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);
  const [failures, setFailures] = useState<Failure[] | null>(null);
  const [completed, setCompleted] = useState<string[]>([]);
  const [summary, setSummary] = useState("");
  const working = useRef(false);
  const mounted = useRef(false);
  const requestController = useRef<AbortController | null>(null);
  const current = useRef({ credentials, isCurrent });
  current.current = { credentials, isCurrent };
  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      requestController.current?.abort();
    };
  }, []);
  useLayoutEffect(() => {
    // Abort during the identity-changing commit, before passive effects or async preflight resumes.
    if (!isCurrent()) requestController.current?.abort();
  });
  useEffect(() => {
    if (!snapshot && groups) setSnapshot(groups);
  }, [snapshot, groups]);
  const active = () => mounted.current && current.current.isCurrent();
  const close = () => { if (!working.current) onClose(); };
  const dialogRef = useDialogFocus<HTMLDivElement>(close);
  const radioName = useId();
  const providerGroups = snapshot?.filter((group) => group.provider === provider);
  const captured = new Set(ids);
  const eligible = credentials.filter((row) => captured.has(row.id) && !completed.includes(row.id)
    && (!failures || failures.some((failure) => failure.id === row.id)));
  const mixed = eligible.some((row) => row.provider !== provider);

  const save = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!active() || working.current || conflict || target === undefined || !providerGroups) return;
    // Re-read the current visible selection at submit time, intersecting with the opening snapshot.
    const rows = current.current.credentials.filter((row) => captured.has(row.id)
      && !completed.includes(row.id) && (!failures || failures.some((failure) => failure.id === row.id)));
    if (rows.some((row) => row.provider !== provider)) {
      setError("不能跨渠道调整分组，请先按渠道筛选后再选择账号。");
      return;
    }
    if (!rows.length) {
      setError("当前没有仍可见且选中的待调整账号，请关闭后重新选择。");
      return;
    }
    if (providerGroups.some((group) => !Array.isArray(group.credential_ids))
      || (target !== null && !providerGroups.some((group) => group.id === target))) {
      setConflict(true);
      setError("目标分组或组成员不可用，请重新载入分组后再提交。");
      return;
    }
    const controller = new AbortController();
    requestController.current = controller;
    working.current = true;
    setBusy(true);
    onBusyChange(true);
    setError("");
    const succeeded: string[] = [];
    const failed: Failure[] = [];
    let cursor = 0;
    const worker = async () => {
      // Never dispatch another request after unmount or session change.
      while (active() && !controller.signal.aborted && cursor < rows.length) {
        const row = rows[cursor++];
        const previous = providerGroups.filter((group) => group.credential_ids!.includes(row.id)).map((group) => group.id);
        try {
          const result = await moveCredentialToGroup(row.id, target, previous, controller.signal);
          if (!result.ok) throw new ApiError(200, "invalid_response", "服务端未确认调整成功");
          succeeded.push(row.id);
        } catch (caught) {
          const stale = caught instanceof ApiError && caught.status === 409;
          failed.push({ id: row.id, label: row.nickname || row.id.slice(0, 12), conflict: stale,
            message: stale ? "分组已被其他操作修改，请重新载入分组后重试。"
              : errorText(caught, "调整分组失败，请稍后重试。") });
        }
      }
    };
    try {
      await Promise.all(Array.from({ length: Math.min(MOVE_WORKERS, rows.length) }, worker));
      if (!active()) return;
      setCompleted((previous) => [...previous, ...succeeded]);
      setFailures(failed);
      setConflict(failed.some((failure) => failure.conflict));
      setSummary(`批量调整分组：成功 ${succeeded.length} / ${rows.length}${failed.length ? `，失败 ${failed.length}` : ""}。`);
      // Refresh both lists even if every request failed (especially optimistic concurrency conflicts).
      onCompleted(succeeded, failed.length);
    } finally {
      if (requestController.current === controller) requestController.current = null;
      if (active()) {
        working.current = false;
        setBusy(false);
        onBusyChange(false);
      }
    }
  };

  const reload = async () => {
    if (!active() || working.current) return;
    working.current = true;
    setBusy(true);
    onBusyChange(true);
    setError("");
    try {
      const latest = await onRetry();
      if (!active()) return;
      if (!latest) throw new Error("重新载入分组失败");
      setSnapshot(latest);
      if (target !== null && !latest.some((group) => group.provider === provider && group.id === target)) setTarget(undefined);
      setConflict(false);
    } catch {
      if (active()) setError("重新载入分组失败，请稍后重试。");
    } finally {
      if (active()) {
        working.current = false;
        setBusy(false);
        onBusyChange(false);
      }
    }
  };

  return (
    <div className="fixed inset-0 z-50 grid place-items-center bg-black/50 p-4 backdrop-blur-sm" onClick={close}>
      <div ref={dialogRef} role="dialog" aria-modal="true" aria-label="批量调整分组"
        data-testid="credential-bulk-move-groups-dialog" onClick={(event) => event.stopPropagation()}
        className="max-h-[90vh] w-full max-w-lg overflow-y-auto rounded-xl border border-border bg-card p-5 shadow-xl">
        <h2 className="mb-3 flex items-center gap-2 text-sm font-semibold"><FolderInput className="size-4" />批量调整分组 · {providerLabel(provider)}</h2>
        <p className="mb-3 text-xs text-muted-foreground">
          打开时选中 {ids.length} 个账号；当前待调整 {eligible.length} 个（仅仍可见且选中的账号，不含已成功项）。
          只能选择一个同渠道分组，或移回未分组。相关分组绑定的 API Key 将使用调整后的账号范围；未选账号不受影响。
        </p>
        {mixed && <Notice tone="danger">不能跨渠道调整分组，请先按渠道筛选后再选择账号。</Notice>}
        {!snapshot ? (
          <div className="space-y-3">
            <p role={loading ? undefined : "alert"}>{loading ? "正在加载同渠道分组…" : "账号分组加载失败。"}</p>
            {!loading && <Button size="sm" disabled={busy} onClick={() => void reload()}>重试分组列表</Button>}
          </div>
        ) : (
          <form className="space-y-4" onSubmit={save}>
            <fieldset disabled={busy || completed.length === ids.length} className="space-y-2">
              <legend className="sr-only">批量目标分组（单选）</legend>
              {providerGroups?.map((group) => <label key={group.id} className="flex items-center gap-2 rounded-lg border border-border p-3 text-sm">
                <input type="radio" name={radioName} checked={target === group.id}
                  data-testid={`bulk-move-group-${group.id}`} onChange={() => setTarget(group.id)} />
                {group.name} · {group.member_count} 个账号
              </label>)}
              <label className="flex items-center gap-2 rounded-lg border border-border p-3 text-sm">
                <input type="radio" name={radioName} checked={target === null}
                  data-testid="bulk-move-group-clear" onChange={() => setTarget(null)} />未分组（移出全部分组）
              </label>
            </fieldset>
            {summary && <Notice tone={failures?.length ? "warn" : "ok"}><span data-testid="bulk-move-result">{summary}</span></Notice>}
            {failures && failures.length > 0 && <ul className="max-h-48 overflow-y-auto text-xs text-destructive" aria-label="调整失败明细">
              {failures.map((failure) => <li key={failure.id} data-testid="bulk-move-failure">{failure.label}：{failure.message}</li>)}
            </ul>}
            {conflict && <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => void reload()}>重新载入分组</Button>}
            <div className="flex justify-end gap-2">
              <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={close}>{summary ? "关闭" : "取消"}</Button>
              <Button type="submit" size="sm" variant="primary" data-testid="bulk-move-group-save"
                disabled={busy || conflict || mixed || target === undefined || eligible.length === 0}>
                {busy ? "调整中…" : failures ? `仅重试失败的 ${eligible.length} 个账号` : `确认调整 ${eligible.length} 个账号`}
              </Button>
            </div>
          </form>
        )}
        {error && <Notice tone="danger">{error}</Notice>}
        {!snapshot && <Button size="sm" variant="ghost" disabled={busy} onClick={close}>取消</Button>}
      </div>
    </div>
  );
}
