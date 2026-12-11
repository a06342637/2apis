import { useRef, useState, type FormEvent } from "react";
import { RefreshCw } from "lucide-react";
import { api } from "../api/client";
import { providerLabel } from "../api/providers";
import type { Credential } from "../api/types";
import { useDialogFocus } from "../hooks/useDialogFocus";
import type { LoginLinkCancelRegistry } from "../hooks/useLoginLink";
import { parseCredentialInput } from "../lib/credentialImport";
import { errorText } from "../lib/errors";
import { Button, Field, Textarea } from "../ui";
import { LOGIN_PROVIDERS, MioraImportHelp } from "./AddCredentialDialog";
import { CredentialLoginLink } from "./CredentialLoginLink";

const UPDATED = "已重新提取并更新当前账号凭证。";

export function CredentialRefreshDialog({ credential, canAuthorize, onClose, onSaved }: {
  credential: Credential;
  canAuthorize: boolean;
  onClose: () => void;
  onSaved: (message: string) => void;
}) {
  const { provider, id, nickname } = credential;
  const apiKeyChannel = ["zen", "generic"].includes(provider);
  const missingMioraRefresh = provider === "miora" && credential.has_refresh_token === false;
  const [raw, setRaw] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const cancels = useRef<LoginLinkCancelRegistry>({});
  const dialogRef = useDialogFocus<HTMLDivElement>(busy ? undefined : onClose);

  const update = async (operation: () => Promise<unknown>) => {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await cancels.current[provider]?.();
      await operation();
      onSaved(UPDATED);
    } catch (caught) {
      setError(errorText(caught, "更新凭证失败，请重试。"));
    } finally {
      setBusy(false);
    }
  };

  const replace = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (apiKeyChannel && !raw.trim().startsWith("{")) {
      void update(() => api.replaceCredential(id, provider, { api_key: raw.trim() }));
      return;
    }
    const parsed = parseCredentialInput(raw, provider);
    if (!parsed.ok) {
      setError(parsed.error);
      return;
    }
    if (parsed.provider !== provider) {
      setError("新凭证与当前渠道不匹配。");
      return;
    }
    void update(() => api.replaceCredential(id, provider, parsed.credential));
  };

  return (
    <div className="fixed inset-0 z-50 grid place-items-center bg-black/50 p-4 backdrop-blur-sm"
      onClick={() => { if (!busy) onClose(); }}>
      <div ref={dialogRef} role="dialog" aria-modal="true" aria-labelledby="credential-refresh-title"
        onClick={(event) => event.stopPropagation()}
        className="max-h-[90vh] w-full max-w-lg space-y-3 overflow-y-auto rounded-xl border border-border bg-card p-5 shadow-xl">
        <h2 id="credential-refresh-title" className="text-sm font-semibold">重新提取 Key</h2>
        <p className="break-all text-xs text-muted-foreground">{providerLabel(provider)} · {nickname || id}</p>
        {(LOGIN_PROVIDERS.includes(provider) || provider === "miora" || provider === "raccoon") && (
          <div className="space-y-1">
            <Button type="button" size="sm" variant="primary" disabled={busy || missingMioraRefresh}
              onClick={() => void update(() => api.refreshCredential(id))}>
              <RefreshCw className="size-3.5" /> {busy ? "处理中…" : "使用已保存的令牌重新提取"}
            </Button>
            {missingMioraRefresh && (
              <p className="text-xs text-muted-foreground" data-testid="miora-no-refresh-hint">
                当前凭证不含 refresh_token，15 天到期前可正常调用；粘贴含 refresh_token 的新凭证后即可自动续签。
              </p>
            )}
          </div>
        )}
        {canAuthorize && LOGIN_PROVIDERS.includes(provider) && (
          <CredentialLoginLink provider={provider} credentialId={id} cancelRegistry={cancels.current}
            disabled={busy} onNotice={() => {}} onImported={onSaved} />
        )}
        <form onSubmit={replace} className="space-y-3">
          <Field label="粘贴新凭证" htmlFor="credential-refresh-input"
            hint="提交后会更新当前账号，请确认新凭证来自同一账号。">
            <Textarea id="credential-refresh-input" value={raw} disabled={busy}
              placeholder={apiKeyChannel ? "API Key" : "凭证 JSON、Cookie 或令牌"}
              autoComplete="off" spellCheck={false} rows={4}
              onChange={(event) => { setRaw(event.target.value); setError(""); }} />
          </Field>
          {provider === "miora" && <MioraImportHelp replacing />}
          {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
          <div className="flex justify-end gap-2">
            <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={onClose}>取消</Button>
            <Button type="submit" size="sm" variant="primary" disabled={busy || !raw.trim()}>
              替换当前凭证
            </Button>
          </div>
        </form>
      </div>
    </div>
  );
}
