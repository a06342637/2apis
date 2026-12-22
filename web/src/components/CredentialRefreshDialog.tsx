import { useRef, useState, type FormEvent } from "react";
import { Copy, ExternalLink, RefreshCw } from "lucide-react";
import { api } from "../api/client";
import { providerLabel } from "../api/providers";
import type { Credential } from "../api/types";
import { useDialogFocus } from "../hooks/useDialogFocus";
import type { LoginLinkCancelRegistry } from "../hooks/useLoginLink";
import { copyText } from "../lib/clipboard";
import { parseCredentialInput } from "../lib/credentialImport";
import { errorText } from "../lib/errors";
import { Button, Field, Input, Textarea } from "../ui";
import { LOGIN_PROVIDERS, MioraImportHelp } from "./AddCredentialDialog";
import { CredentialLoginLink } from "./CredentialLoginLink";
import { RaccoonImportHelp, buildRaccoonAuthorizeUrl } from "./RaccoonImportHelp";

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
  const missingRaccoonDirect = provider === "raccoon" && credential.has_refresh_token === false;
  const [raw, setRaw] = useState("");
  const [authUrl, setAuthUrl] = useState(() =>
    provider === "raccoon" ? buildRaccoonAuthorizeUrl() : "",
  );
  const [authCopyLabel, setAuthCopyLabel] = useState("复制授权链接（可贴进无痕窗口）");
  const [authCode, setAuthCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const cancels = useRef<LoginLinkCancelRegistry>({});
  const dialogRef = useDialogFocus<HTMLDivElement>(busy ? undefined : onClose);

  const update = async (operation: () => Promise<unknown>, successMessage = UPDATED) => {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await cancels.current[provider]?.();
      await operation();
      onSaved(successMessage);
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

  const exchangeRaccoonCode = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!authCode.trim()) return;
    void update(
      () => api.exchangeRaccoonCode(id, authCode.trim()),
      "已通过桌面授权换码续签新 30 天凭证。",
    );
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
            <Button type="button" size="sm" variant="primary"
              disabled={busy || missingMioraRefresh || missingRaccoonDirect}
              onClick={() => void update(() => api.refreshCredential(id))}>
              <RefreshCw className="size-3.5" /> {busy ? "处理中…" : "使用已保存的令牌重新提取"}
            </Button>
            {missingMioraRefresh && (
              <p className="text-xs text-muted-foreground" data-testid="miora-no-refresh-hint">
                当前凭证不含 refresh_token，15 天到期前可正常调用；粘贴含 refresh_token 的新凭证后即可自动续签。
              </p>
            )}
            {missingRaccoonDirect && (
              <p className="text-xs text-muted-foreground" data-testid="raccoon-no-refresh-hint">
                小浣熊纯 Token 无法直接刷新延长 30 天；请在下方复制授权链接到无痕窗口完成桌面授权换码，或在「任务与配置 → 网关配置 → 小浣熊账号」配置外部续签服务。
              </p>
            )}
          </div>
        )}
        {provider === "raccoon" && (
          <form onSubmit={exchangeRaccoonCode} className="space-y-2 rounded-lg border border-border p-3"
            data-testid="raccoon-exchange-code-section">
            <div className="text-xs font-medium">桌面授权换码续签（换出全新 30 天凭证）</div>
            <p className="text-xs text-muted-foreground">
              复制下方授权链接，在已登录对应小浣熊账号的浏览器 / <strong>无痕窗口</strong>打开并点击「确认授权」（若弹出验证手动完成），再把回调地址（<code>office-raccoon://...</code>）或 <code>authorization_code</code> 粘回下方即可换新 30 天票。
            </p>
            <div className="space-y-1.5">
              <code
                data-testid="raccoon-auth-url"
                className="block select-all break-all rounded border border-border bg-muted/40 p-2 font-mono text-[11px]"
              >
                {authUrl}
              </code>
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="default"
                  data-testid="raccoon-copy-auth-url"
                  disabled={busy}
                  onClick={async () =>
                    setAuthCopyLabel(
                      (await copyText(authUrl)) ? "已复制授权链接" : "复制失败，请手动选中上方链接",
                    )
                  }
                >
                  <Copy className="size-3.5" /> {authCopyLabel}
                </Button>
                <a
                  href={authUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  data-testid="raccoon-open-auth-url"
                  className="inline-flex h-8 items-center gap-1 rounded-md border border-border px-2.5 text-xs font-medium hover:bg-muted/60"
                >
                  <ExternalLink className="size-3.5" /> 直接打开
                </a>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  data-testid="raccoon-regenerate-auth-url"
                  disabled={busy}
                  onClick={() => {
                    setAuthUrl(buildRaccoonAuthorizeUrl());
                    setAuthCopyLabel("复制授权链接（可贴进无痕窗口）");
                  }}
                >
                  换一个 state
                </Button>
              </div>
            </div>
            <div className="flex flex-wrap items-end gap-2">
              <div className="min-w-0 flex-1">
                <Field label="粘贴回调链接或 authorization_code" htmlFor="raccoon-auth-code-input">
                  <Input
                    id="raccoon-auth-code-input"
                    data-testid="raccoon-auth-code-input"
                    value={authCode}
                    disabled={busy}
                    autoComplete="off"
                    placeholder="office-raccoon://...?code=... 或纯 authorization_code"
                    onChange={(event) => { setAuthCode(event.target.value); setError(""); }}
                  />
                </Field>
              </div>
              <Button
                type="submit"
                size="sm"
                variant="primary"
                data-testid="raccoon-exchange-code-submit"
                disabled={busy || !authCode.trim()}
              >
                换取新 30 天凭证
              </Button>
            </div>
          </form>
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
          {provider === "raccoon" && <RaccoonImportHelp replacing />}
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
