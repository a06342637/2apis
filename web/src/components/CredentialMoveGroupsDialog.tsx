import { FolderInput } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { ApiError } from "../api/client";
import { updateCredentialGroup } from "../api/credentialGroups";
import { providerLabel } from "../api/providers";
import type { Credential, CredentialGroup } from "../api/types";
import { useDialogFocus } from "../hooks/useDialogFocus";
import { errorText } from "../lib/errors";
import { Button, Checkbox, Notice } from "../ui";

/**
 * 单条凭证调整所属分组（仅限同渠道下的已有分组，可多选或清空移回未分组）。
 *
 * 复用既有 `PUT /api/credential-groups/{id}`，仅对成员实际发生变化的分组发写请求，
 * 保留后端的同渠道校验、乐观锁冲突检测（409）与 `credential_group.update` 审计。
 */
export function CredentialMoveGroupsDialog({
  credential,
  groups,
  loading,
  onRetry,
  onSaved,
  onClose,
}: {
  credential: Credential;
  groups: CredentialGroup[] | undefined;
  loading: boolean;
  onRetry: () => Promise<CredentialGroup[] | undefined>;
  onSaved: (message: string) => void;
  onClose: () => void;
}) {
  const providerGroups = groups?.filter((group) => group.provider === credential.provider);
  const initialSelected = () =>
    new Set(
      (providerGroups ?? [])
        .filter((group) => group.credential_ids?.includes(credential.id))
        .map((group) => group.id),
    );
  const [selected, setSelected] = useState<Set<string>>(initialSelected);
  const [initialized, setInitialized] = useState(Boolean(groups));
  const [busy, setBusy] = useState(false);
  const working = useRef(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);

  useEffect(() => {
    if (!initialized && groups) {
      setSelected(
        new Set(
          groups
            .filter(
              (group) =>
                group.provider === credential.provider
                && group.credential_ids?.includes(credential.id),
            )
            .map((group) => group.id),
        ),
      );
      setInitialized(true);
    }
  }, [credential.id, credential.provider, groups, initialized]);

  const close = () => {
    if (!working.current) onClose();
  };
  const dialogRef = useDialogFocus<HTMLDivElement>(close);

  const toggle = (groupId: string, checked: boolean) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (checked) next.add(groupId);
      else next.delete(groupId);
      return next;
    });
  };

  const save = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!providerGroups || working.current) return;
    const missingMembers = providerGroups.some((group) => !Array.isArray(group.credential_ids));
    if (missingMembers) {
      setError("无法读取组成员，请重试分组列表后再保存。");
      return;
    }
    const changes = providerGroups
      .map((group) => {
        const members = group.credential_ids ?? [];
        const wasIn = members.includes(credential.id);
        const nowIn = selected.has(group.id);
        if (wasIn === nowIn) return null;
        const nextMembers = nowIn
          ? [...members, credential.id]
          : members.filter((id) => id !== credential.id);
        return { group, nextMembers };
      })
      .filter((item): item is { group: CredentialGroup; nextMembers: string[] } => item !== null);

    if (changes.length === 0) {
      onClose();
      return;
    }

    working.current = true;
    setBusy(true);
    setError("");
    setConflict(false);
    try {
      for (const { group, nextMembers } of changes) {
        await updateCredentialGroup(group.id, {
          credential_ids: nextMembers,
          expected_updated_at: group.updated_at,
        });
      }
      const names = providerGroups
        .filter((group) => selected.has(group.id))
        .map((group) => group.name);
      onSaved(
        names.length > 0
          ? `已调整分组：${names.join("、")}`
          : "已将该凭证移出全部分组（回到未分组）。",
      );
    } catch (caught) {
      const stale = caught instanceof ApiError && caught.status === 409;
      setConflict(stale);
      setError(
        stale
          ? "分组刚被其他操作修改，请点击「重新载入分组」后再保存。"
          : errorText(caught, "调整分组失败，请稍后重试。"),
      );
    } finally {
      working.current = false;
      setBusy(false);
    }
  };

  const reload = async () => {
    setError("");
    setConflict(false);
    const latest = await onRetry();
    if (!latest) {
      setError("重新载入分组失败，请稍后重试。");
      return;
    }
    setSelected(
      new Set(
        latest
          .filter(
            (group) =>
              group.provider === credential.provider
              && group.credential_ids?.includes(credential.id),
          )
          .map((group) => group.id),
      ),
    );
  };

  const label = credential.nickname || credential.id.slice(0, 12);
  const providerTitle = providerLabel(credential.provider);

  return (
    <div
      className="fixed inset-0 z-50 grid place-items-center bg-black/50 p-4 backdrop-blur-sm"
      onClick={close}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-label={`调整分组 · ${label}`}
        data-testid="credential-move-groups-dialog"
        onClick={(event) => event.stopPropagation()}
        className="max-h-[90vh] w-full max-w-md overflow-y-auto rounded-xl border border-border bg-card p-5 shadow-xl"
      >
        <div className="mb-3 flex items-center justify-between gap-2">
          <h2 className="flex min-w-0 items-center gap-2 text-sm font-semibold">
            <FolderInput className="size-4 shrink-0 text-muted-foreground" />
            <span className="truncate">调整分组 · {label}</span>
          </h2>
          <span className="shrink-0 rounded-md border border-border bg-muted/40 px-2 py-0.5 text-xs text-muted-foreground">
            {providerTitle}
          </span>
        </div>
        <p className="mb-4 text-xs text-muted-foreground">
          仅可调整到同渠道（{providerTitle}）下的分组；勾选目标分组或取消勾选移回未分组，保存后立即生效。
        </p>

        {!groups ? (
          <div className="space-y-3">
            <p className="text-xs text-muted-foreground" role={loading ? undefined : "alert"}>
              {loading ? "正在加载同渠道分组…" : "账号分组加载失败。"}
            </p>
            {!loading && (
              <Button size="sm" onClick={() => void reload()}>
                重试分组列表
              </Button>
            )}
          </div>
        ) : (
          <form onSubmit={save} className="space-y-4">
            {providerGroups && providerGroups.length > 0 ? (
              <div className="space-y-2" data-testid="move-group-options">
                {providerGroups.map((group) => {
                  const checked = selected.has(group.id);
                  return (
                    <label
                      key={group.id}
                      className="flex cursor-pointer items-center justify-between gap-3 rounded-lg border border-border px-3 py-2 text-sm hover:bg-muted/40"
                    >
                      <span className="flex min-w-0 items-center gap-2.5">
                        <Checkbox
                          checked={checked}
                          disabled={busy}
                          data-testid={`move-group-${group.id}`}
                          onCheckedChange={(value) => toggle(group.id, value === true)}
                        />
                        <span className="truncate font-medium">{group.name}</span>
                      </span>
                      <span className="shrink-0 text-xs text-muted-foreground">
                        {group.member_count} 个账号
                      </span>
                    </label>
                  );
                })}
                {selected.size > 0 && (
                  <div className="flex justify-end">
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      disabled={busy}
                      data-testid="move-group-clear"
                      onClick={() => setSelected(new Set())}
                    >
                      移出全部分组
                    </Button>
                  </div>
                )}
              </div>
            ) : (
              <p className="rounded-lg border border-dashed border-border p-3 text-xs text-muted-foreground">
                {providerTitle} 渠道下暂无账号分组，请先在渠道组头点击「账号分组」新建分组。
              </p>
            )}

            {error && (
              <div role="alert">
                <Notice tone="danger">{error}</Notice>
              </div>
            )}
            {conflict && (
              <Button type="button" size="sm" variant="ghost" onClick={() => void reload()}>
                重新载入分组
              </Button>
            )}

            <div className="flex justify-end gap-2">
              <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={close}>
                取消
              </Button>
              <Button
                type="submit"
                size="sm"
                variant="primary"
                disabled={busy || !providerGroups?.length}
                data-testid="move-group-save"
              >
                {busy ? "保存中…" : "保存分组"}
              </Button>
            </div>
          </form>
        )}
      </div>
    </div>
  );
}
