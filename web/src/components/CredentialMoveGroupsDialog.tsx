import { FolderInput } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { ApiError } from "../api/client";
import { moveCredentialToGroup } from "../api/credentialGroups";
import { providerLabel } from "../api/providers";
import type { Credential, CredentialGroup } from "../api/types";
import { useDialogFocus } from "../hooks/useDialogFocus";
import { errorText } from "../lib/errors";
import { Button, Notice } from "../ui";

type Choice = { previous: string[]; selected: string | null | undefined };

function membershipChoice(groups: CredentialGroup[], credential: Credential): Choice {
  const previous = groups
    .filter((group) => group.provider === credential.provider && group.credential_ids?.includes(credential.id))
    .map((group) => group.id);
  // 旧数据有多个分组时，不能默认把账号从可能仍有 Key 使用的组里移走。
  return { previous, selected: previous.length > 1 ? undefined : previous[0] ?? null };
}

/** 单条账号只选择一个同渠道分组，或明确移回未分组；提交一次原子调整。 */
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
  const [choice, setChoice] = useState<Choice | undefined>(() => groups && membershipChoice(groups, credential));
  const radioName = useId();
  const [busy, setBusy] = useState(false);
  const working = useRef(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);

  useEffect(() => {
    if (!choice && groups) setChoice(membershipChoice(groups, credential));
  }, [choice, credential, groups]);

  const close = () => {
    if (!working.current) onClose();
  };
  const dialogRef = useDialogFocus<HTMLDivElement>(close);

  const select = (selected: string | null) => {
    setChoice((previous) => previous && { ...previous, selected });
  };

  const save = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!providerGroups || choice?.selected === undefined || conflict || working.current) return;
    if (providerGroups.some((group) => !Array.isArray(group.credential_ids))) {
      setError("无法读取组成员，请重新载入分组后再保存。");
      setConflict(true);
      return;
    }
    const { selected, previous } = choice;
    const target = providerGroups.find((group) => group.id === selected);
    if (selected !== null && !target) {
      setError("目标分组已不存在，请重新载入分组后再保存。");
      setConflict(true);
      return;
    }
    if (previous.length === (target ? 1 : 0) && (previous[0] ?? null) === selected) {
      onClose();
      return;
    }

    working.current = true;
    setBusy(true);
    setError("");
    setConflict(false);
    try {
      await moveCredentialToGroup(credential.id, selected, previous);
      onSaved(target
        ? `已调整分组：${target.name}`
        : "已将该凭证移出全部分组（回到未分组）。");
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
    if (working.current) return;
    working.current = true;
    setBusy(true);
    setError("");
    try {
      const latest = await onRetry();
      if (!latest) throw new Error("重新载入分组失败");
      setChoice(membershipChoice(latest, credential));
      setConflict(false);
    } catch {
      setError("重新载入分组失败，请稍后重试。");
    } finally {
      working.current = false;
      setBusy(false);
    }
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
          只能选择一个同渠道（{providerTitle}）分组，也可以移回未分组。保存后，相关分组绑定的 API Key 将使用调整后的账号范围。
        </p>

        {!groups ? (
          <div className="space-y-3">
            <p className="text-xs text-muted-foreground" role={loading || error ? undefined : "alert"}>
              {loading ? "正在加载同渠道分组…" : "账号分组加载失败。"}
            </p>
            {error && <Notice tone="danger">{error}</Notice>}
            {!loading && (
              <Button size="sm" disabled={busy} onClick={() => void reload()}>
                重试分组列表
              </Button>
            )}
          </div>
        ) : (
          <form onSubmit={save} className="space-y-4">
            {providerGroups && providerGroups.length > 0 ? (
              <fieldset className="space-y-2" data-testid="move-group-options" disabled={busy || !choice}>
                <legend className="sr-only">目标分组（单选）</legend>
                {(choice?.previous.length ?? 0) > 1 && (
                  <p className="text-xs text-warn-ink">此账号原在多个分组。请选择要保留的一组，或选择未分组。</p>
                )}
                {providerGroups.map((group) => {
                  return (
                    <label
                      key={group.id}
                      className="flex cursor-pointer items-center justify-between gap-3 rounded-lg border border-border px-3 py-2 text-sm hover:bg-muted/40"
                    >
                      <span className="flex min-w-0 items-center gap-2.5">
                        <input
                          type="radio"
                          name={radioName}
                          checked={choice?.selected === group.id}
                          data-testid={`move-group-${group.id}`}
                          className="size-4 shrink-0 accent-primary"
                          onChange={() => select(group.id)}
                        />
                        <span className="truncate font-medium">{group.name}</span>
                      </span>
                      <span className="shrink-0 text-xs text-muted-foreground">
                        {choice?.previous.includes(group.id) ? "原分组 · " : ""}{group.member_count} 个账号
                      </span>
                    </label>
                  );
                })}
                <label className="flex cursor-pointer items-center gap-2.5 rounded-lg border border-border px-3 py-2 text-sm hover:bg-muted/40">
                  <input
                    type="radio"
                    name={radioName}
                    checked={choice?.selected === null}
                    data-testid="move-group-clear"
                    className="size-4 shrink-0 accent-primary"
                    onChange={() => select(null)}
                  />
                  未分组（移出全部分组）
                </label>
              </fieldset>
            ) : (
              <p className="rounded-lg border border-dashed border-border p-3 text-xs text-muted-foreground">
                {providerTitle} 渠道下暂无账号分组，请先在渠道组头点击「账号分组」新建分组。
              </p>
            )}

            {error && <Notice tone="danger">{error}</Notice>}
            {conflict && (
              <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => void reload()}>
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
                disabled={busy || conflict || !providerGroups?.length || choice?.selected === undefined}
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
