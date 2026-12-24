import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Activity,
  CheckCircle2,
  Globe,
  KeyRound,
  Lock,
  Network,
  RotateCcw,
  Save,
  Server,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  XCircle,
} from "lucide-react";
import { useState } from "react";
import { adminKey } from "../api/hooks";
import {
  raccoonProxyApi,
  type RaccoonProxyConfig,
  type RaccoonProxyMode,
  type RaccoonProxyScheme,
  type RaccoonProxyTestResult,
} from "../api/raccoonProxy";
import { useSessionContext } from "../Layout";
import { errorText } from "../lib/errors";
import { Badge, Button, Card, Field, Input, Notice, Select } from "../ui";

const DEFAULT_CONFIG: RaccoonProxyConfig = {
  mode: "off",
  scheme: "socks5h",
  host: "",
  port: 1080,
  username: "",
  password: "",
  has_password: false,
  ssh_host: "",
  ssh_port: 22,
  ssh_username: "root",
  ssh_password: "",
  has_ssh_password: false,
  ssh_fingerprint: "",
};

const MODES: {
  value: RaccoonProxyMode;
  label: string;
  hint: string;
  icon: typeof Globe;
}[] = [
  { value: "off", label: "直连 / 默认", hint: "跟随 .env 或直接出网", icon: Globe },
  { value: "socks5", label: "SOCKS5", hint: "推荐 socks5h 远端解析", icon: Network },
  { value: "http", label: "HTTP / HTTPS", hint: "标准 HTTP(S) 代理", icon: Server },
  { value: "ssh", label: "SSH 隧道", hint: "IP + root + 密码转发", icon: Terminal },
];

/** 快捷解析粘贴的完整代理地址（如 `socks5h://proxy.example.com:1080` 或带账密 URL）。 */
function parseProxyUrlInput(raw: string): Partial<RaccoonProxyConfig> | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const candidate = trimmed.includes("://") ? trimmed : `socks5h://${trimmed}`;
  try {
    const parsed = new URL(candidate);
    const proto = parsed.protocol.replace(/:$/, "").toLowerCase();
    if (!["http", "https", "socks5", "socks5h"].includes(proto)) return null;
    if (!parsed.hostname) return null;
    const mode: RaccoonProxyMode = proto.startsWith("socks5") ? "socks5" : "http";
    const defaultPort = proto === "https" ? 443 : proto === "http" ? 8080 : 1080;
    const port = parsed.port ? Number(parsed.port) : defaultPort;
    if (!Number.isInteger(port) || port < 1 || port > 65535) return null;
    return {
      mode,
      scheme: proto as RaccoonProxyScheme,
      host: parsed.hostname.replace(/^\[|\]$/g, ""),
      port,
      username: decodeURIComponent(parsed.username),
      password: decodeURIComponent(parsed.password),
      clear_password: parsed.password === "" && parsed.username === "",
    };
  } catch {
    return null;
  }
}

export function RaccoonProxyPanel() {
  const { username } = useSessionContext();
  const queryClient = useQueryClient();
  const queryKey = adminKey(username, "raccoon-proxy");
  const query = useQuery({
    queryKey,
    queryFn: raccoonProxyApi.status,
    retry: false,
  });

  const [draft, setDraft] = useState<RaccoonProxyConfig | null>(null);
  const [quickUrl, setQuickUrl] = useState("");
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [feedback, setFeedback] = useState<{ tone: "ok" | "danger" | "warn"; text: string } | null>(
    null,
  );
  const [testResult, setTestResult] = useState<RaccoonProxyTestResult | null>(null);

  const status = query.data;
  const savedConfig = status?.config ?? DEFAULT_CONFIG;
  const config = draft ?? { ...savedConfig, password: "", ssh_password: "" };
  const runtime = status?.runtime;
  const latestTest = testResult ?? runtime?.last_test ?? null;
  const busy = saving || testing;

  const updateDraft = (patch: Partial<RaccoonProxyConfig>) => {
    setDraft((prev) => {
      const base = prev ?? { ...savedConfig, password: "", ssh_password: "" };
      return { ...base, ...patch };
    });
    setFeedback(null);
  };

  const selectMode = (mode: RaccoonProxyMode) => {
    const patch: Partial<RaccoonProxyConfig> = { mode };
    if (mode === "http" && !["http", "https"].includes(config.scheme)) {
      patch.scheme = "http";
      if (config.port === 1080) patch.port = 7890;
    } else if (mode === "socks5" && !["socks5", "socks5h"].includes(config.scheme)) {
      patch.scheme = "socks5h";
      if (config.port === 7890) patch.port = 1080;
    }
    updateDraft(patch);
  };

  const applyQuickUrl = () => {
    const parsed = parseProxyUrlInput(quickUrl);
    if (!parsed) {
      setFeedback({
        tone: "danger",
        text: "无法识别代理地址，示例：socks5h://proxy.example.com:1080 或 http://127.0.0.1:7890",
      });
      return;
    }
    updateDraft(parsed);
    setQuickUrl("");
    setFeedback({ tone: "ok", text: "已解析并填充代理参数，请点击「检测连通性」或「保存并生效」。" });
  };

  const handleSave = async (override?: RaccoonProxyConfig) => {
    const target = override ?? config;
    setSaving(true);
    setFeedback(null);
    try {
      const next = await raccoonProxyApi.save(target);
      queryClient.setQueryData(queryKey, next);
      setDraft(null);
      setFeedback({
        tone: "ok",
        text:
          target.mode === "off"
            ? "已恢复小浣熊直连 / 默认出口并立即生效。"
            : `小浣熊出口代理已保存并立即生效（${next.runtime.summary}）。`,
      });
    } catch (caught) {
      setFeedback({ tone: "danger", text: errorText(caught, "保存代理配置失败，请检查参数。") });
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async () => {
    setTesting(true);
    setFeedback(null);
    try {
      const result = await raccoonProxyApi.test(config);
      setTestResult(result);
      void query.refetch();
    } catch (caught) {
      setFeedback({ tone: "danger", text: errorText(caught, "连通性检测请求失败。") });
    } finally {
      setTesting(false);
    }
  };

  const statusTone = runtime?.last_error
    ? "danger"
    : runtime?.active
      ? "ok"
      : runtime?.env_proxy_configured
        ? "accent"
        : "muted";
  const statusLabel = runtime?.last_error
    ? "隧道异常"
    : runtime?.mode === "ssh"
      ? runtime.tunnel_alive
        ? "SSH 隧道已连接"
        : "SSH 重连中"
      : runtime?.mode === "socks5"
        ? "SOCKS5 已启用"
        : runtime?.mode === "http"
          ? "HTTP 代理已启用"
          : runtime?.env_proxy_configured
            ? ".env 代理生效"
            : "当前直连";

  return (
    <Card
      className="mb-4 gap-0 overflow-hidden border-border/90 p-0 shadow-xs"
      data-testid="raccoon-proxy-panel"
    >
      {/* 顶部状态头 */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border/80 bg-muted/35 px-4 py-3">
        <div className="flex items-center gap-2.5">
          <div className="flex size-8 items-center justify-center rounded-lg bg-primary/10 text-primary">
            <ShieldCheck className="size-4" />
          </div>
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="text-sm font-semibold">小浣熊专属出口代理</h3>
              <span data-testid="raccoon-proxy-status-badge">
                <Badge tone={statusTone}>{statusLabel}</Badge>
              </span>
            </div>
            <p className="mt-0.5 text-xs text-muted-foreground">
              仅作用于小浣熊渠道（对话、模型目录、额度与签到），支持 HTTP / SOCKS5 / SSH（IP + root + 密码）热切换，绕过海外 IP 火山引擎 WAF 403。
            </p>
          </div>
        </div>
        {runtime && (
          <code
            className="rounded-md border border-border/80 bg-background px-2.5 py-1 text-xs text-muted-foreground"
            data-testid="raccoon-proxy-summary"
          >
            {runtime.summary}
          </code>
        )}
      </div>

      <div className="space-y-4 p-4">
        {query.isError && (
          <Notice tone="danger">
            无法读取小浣熊代理配置。{" "}
            <button
              type="button"
              className="underline"
              onClick={() => void query.refetch()}
            >
              重试
            </button>
          </Notice>
        )}

        {runtime?.last_error && (
          <Notice tone="danger" data-testid="raccoon-proxy-runtime-error">
            当前隧道异常：{runtime.last_error}
          </Notice>
        )}

        {/* 四模式卡片切换 */}
        <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4" role="radiogroup" aria-label="小浣熊代理模式">
          {MODES.map((item) => {
            const Icon = item.icon;
            const selected = config.mode === item.value;
            return (
              <button
                key={item.value}
                type="button"
                role="radio"
                aria-checked={selected}
                disabled={busy}
                data-testid={`raccoon-proxy-mode-${item.value}`}
                onClick={() => selectMode(item.value)}
                className={`flex items-start gap-2.5 rounded-lg border px-3 py-2.5 text-left transition ${
                  selected
                    ? "border-primary bg-primary/5 ring-1 ring-primary/25"
                    : "border-border bg-background hover:bg-muted/40"
                }`}
              >
                <Icon
                  className={`mt-0.5 size-4 shrink-0 ${
                    selected ? "text-primary" : "text-muted-foreground"
                  }`}
                />
                <div className="min-w-0">
                  <div className="text-xs font-semibold">{item.label}</div>
                  <div className="mt-0.5 text-[11px] text-muted-foreground">{item.hint}</div>
                </div>
              </button>
            );
          })}
        </div>

        {/* HTTP / SOCKS5 表单 */}
        {(config.mode === "http" || config.mode === "socks5") && (
          <div className="space-y-3 rounded-lg border border-border/80 bg-muted/20 p-3.5">
            <div className="flex flex-wrap items-end gap-2">
              <div className="min-w-56 flex-1">
                <Field label="快捷粘贴完整代理 URL（可选）" htmlFor="raccoon-proxy-quick-url">
                  <Input
                    id="raccoon-proxy-quick-url"
                    data-testid="raccoon-proxy-quick-url"
                    value={quickUrl}
                    disabled={busy}
                    placeholder={
                      config.mode === "socks5"
                        ? "socks5h://proxy.example.com:1080"
                        : "http://proxy.example.com:7890"
                    }
                    onChange={(e) => setQuickUrl(e.target.value)}
                  />
                </Field>
              </div>
              <Button
                size="sm"
                variant="default"
                disabled={busy || !quickUrl.trim()}
                data-testid="raccoon-proxy-parse-url"
                onClick={applyQuickUrl}
              >
                解析填入
              </Button>
            </div>

            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
              <Field label="协议" htmlFor="raccoon-proxy-scheme">
                <Select
                  id="raccoon-proxy-scheme"
                  data-testid="raccoon-proxy-scheme"
                  value={config.scheme}
                  disabled={busy}
                  onChange={(e) => updateDraft({ scheme: e.target.value as RaccoonProxyScheme })}
                >
                  {config.mode === "socks5" ? (
                    <>
                      <option value="socks5h">socks5h（远端 DNS，推荐）</option>
                      <option value="socks5">socks5（本地 DNS）</option>
                    </>
                  ) : (
                    <>
                      <option value="http">http</option>
                      <option value="https">https</option>
                    </>
                  )}
                </Select>
              </Field>
              <div className="sm:col-span-2">
                <Field label="代理主机 IP / 域名" htmlFor="raccoon-proxy-host">
                  <Input
                    id="raccoon-proxy-host"
                    data-testid="raccoon-proxy-host"
                    value={config.host}
                    disabled={busy}
                    placeholder="例如 121.40.x.x 或 host.docker.internal"
                    onChange={(e) => updateDraft({ host: e.target.value })}
                  />
                </Field>
              </div>
              <Field label="端口" htmlFor="raccoon-proxy-port">
                <Input
                  id="raccoon-proxy-port"
                  data-testid="raccoon-proxy-port"
                  type="number"
                  min={1}
                  max={65535}
                  value={config.port}
                  disabled={busy}
                  onChange={(e) => updateDraft({ port: Number(e.target.value) })}
                />
              </Field>
              <Field label="用户名（可选）" htmlFor="raccoon-proxy-username">
                <Input
                  id="raccoon-proxy-username"
                  data-testid="raccoon-proxy-username"
                  autoComplete="off"
                  value={config.username}
                  disabled={busy}
                  placeholder="无认证留空"
                  onChange={(e) => updateDraft({ username: e.target.value })}
                />
              </Field>
            </div>

            <div className="flex flex-wrap items-end gap-3">
              <div className="w-full max-w-sm">
                <Field label="代理密码（可选，加密存储）" htmlFor="raccoon-proxy-password">
                  <Input
                    id="raccoon-proxy-password"
                    data-testid="raccoon-proxy-password"
                    type="password"
                    autoComplete="new-password"
                    value={config.password ?? ""}
                    disabled={busy}
                    placeholder={
                      savedConfig.has_password && !config.clear_password
                        ? "已加密保存，留空不修改"
                        : "无认证留空"
                    }
                    onChange={(e) => updateDraft({ password: e.target.value, clear_password: false })}
                  />
                </Field>
              </div>
              {savedConfig.has_password && !config.clear_password && (
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={busy}
                  onClick={() => updateDraft({ password: "", clear_password: true })}
                >
                  清除已存密码
                </Button>
              )}
            </div>
          </div>
        )}

        {/* SSH 隧道表单 */}
        {config.mode === "ssh" && (
          <div className="space-y-3 rounded-lg border border-border/80 bg-muted/20 p-3.5">
            <div className="flex items-center gap-2 text-xs text-muted-foreground">
              <Lock className="size-3.5 text-primary" />
              <span>
                网关将在容器回环 <code>127.0.0.1</code> 自动拉起本地 SOCKS5-over-SSH 隧道（断线自动重连，密码采用 Fernet 加密存储）。
              </span>
            </div>
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
              <Field label="国内服务器 IP / 域名" htmlFor="raccoon-ssh-host">
                <Input
                  id="raccoon-ssh-host"
                  data-testid="raccoon-ssh-host"
                  value={config.ssh_host}
                  disabled={busy}
                  placeholder="例如 121.40.x.x"
                  onChange={(e) => updateDraft({ ssh_host: e.target.value })}
                />
              </Field>
              <Field label="SSH 端口" htmlFor="raccoon-ssh-port">
                <Input
                  id="raccoon-ssh-port"
                  data-testid="raccoon-ssh-port"
                  type="number"
                  min={1}
                  max={65535}
                  value={config.ssh_port}
                  disabled={busy}
                  onChange={(e) => updateDraft({ ssh_port: Number(e.target.value) })}
                />
              </Field>
              <Field label="SSH 用户名" htmlFor="raccoon-ssh-username">
                <Input
                  id="raccoon-ssh-username"
                  data-testid="raccoon-ssh-username"
                  autoComplete="off"
                  value={config.ssh_username}
                  disabled={busy}
                  placeholder="root"
                  onChange={(e) => updateDraft({ ssh_username: e.target.value })}
                />
              </Field>
              <Field label="SSH 登录密码（加密存储）" htmlFor="raccoon-ssh-password">
                <Input
                  id="raccoon-ssh-password"
                  data-testid="raccoon-ssh-password"
                  type="password"
                  autoComplete="new-password"
                  value={config.ssh_password ?? ""}
                  disabled={busy}
                  placeholder={
                    savedConfig.has_ssh_password ? "已加密保存，留空不修改" : "输入 SSH 密码"
                  }
                  onChange={(e) =>
                    updateDraft({ ssh_password: e.target.value, clear_ssh_password: false })
                  }
                />
              </Field>
            </div>
            <div className="max-w-lg">
              <Field
                label="主机公钥 SHA256 指纹（可选，留空自动信任；检测后可一键锁定）"
                htmlFor="raccoon-ssh-fingerprint"
              >
                <Input
                  id="raccoon-ssh-fingerprint"
                  data-testid="raccoon-ssh-fingerprint"
                  value={config.ssh_fingerprint}
                  disabled={busy}
                  placeholder="SHA256:...（可留空）"
                  onChange={(e) => updateDraft({ ssh_fingerprint: e.target.value })}
                />
              </Field>
            </div>
          </div>
        )}

        {/* 操作栏 */}
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="primary"
            disabled={busy || !draft}
            data-testid="raccoon-proxy-save"
            onClick={() => void handleSave()}
          >
            <Save className="mr-1.5 size-3.5" />
            {saving ? "保存并应用中…" : "保存并生效"}
          </Button>
          <Button
            size="sm"
            variant="default"
            disabled={busy}
            data-testid="raccoon-proxy-test"
            onClick={() => void handleTest()}
          >
            <Activity className="mr-1.5 size-3.5" />
            {testing ? "检测中（含 WAF 验证）…" : "检测连通性"}
          </Button>
          {savedConfig.mode !== "off" && (
            <Button
              size="sm"
              variant="ghost"
              disabled={busy}
              data-testid="raccoon-proxy-reset"
              onClick={() =>
                void handleSave({ ...savedConfig, mode: "off", password: "", ssh_password: "" })
              }
            >
              <RotateCcw className="mr-1.5 size-3.5" />
              恢复直连
            </Button>
          )}
          {draft && (
            <span className="text-xs text-warn" data-testid="raccoon-proxy-dirty">
              有未保存修改（可直接点「检测连通性」先试跑）
            </span>
          )}
        </div>

        {/* 操作反馈 */}
        {feedback && (
          <div data-testid="raccoon-proxy-feedback" role="status">
            <Notice tone={feedback.tone}>{feedback.text}</Notice>
          </div>
        )}

        {/* 连通性检测结果卡片 */}
        {latestTest && (
          <div
            data-testid="raccoon-proxy-test-result"
            className={`rounded-lg border p-3 text-xs ${
              latestTest.ok
                ? "border-emerald-500/35 bg-emerald-500/5"
                : latestTest.waf_blocked
                  ? "border-amber-500/40 bg-amber-500/5"
                  : "border-destructive/35 bg-destructive/5"
            }`}
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 font-medium">
                {latestTest.ok ? (
                  <CheckCircle2 className="size-4 text-emerald-600 dark:text-emerald-400" />
                ) : latestTest.waf_blocked ? (
                  <ShieldAlert className="size-4 text-amber-600 dark:text-amber-400" />
                ) : (
                  <XCircle className="size-4 text-destructive" />
                )}
                <span>{latestTest.message}</span>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {latestTest.status_code !== null && (
                  <Badge tone={latestTest.ok ? "ok" : latestTest.waf_blocked ? "warn" : "danger"}>
                    HTTP {latestTest.status_code}
                  </Badge>
                )}
                {latestTest.latency_ms > 0 && (
                  <Badge tone="muted">{latestTest.latency_ms} ms</Badge>
                )}
              </div>
            </div>
            {(latestTest.egress_ip || latestTest.host_fingerprint) && (
              <div className="mt-2 flex flex-wrap items-center gap-3 text-muted-foreground">
                {latestTest.egress_ip && (
                  <span>
                    出口 IP：<code className="text-foreground">{latestTest.egress_ip}</code>
                  </span>
                )}
                {latestTest.host_fingerprint && (
                  <span className="flex items-center gap-1.5">
                    <KeyRound className="size-3" />
                    <code className="text-foreground">{latestTest.host_fingerprint}</code>
                    {config.mode === "ssh" &&
                      config.ssh_fingerprint !== latestTest.host_fingerprint && (
                        <button
                          type="button"
                          className="text-primary underline"
                          data-testid="raccoon-ssh-pin-fingerprint"
                          onClick={() =>
                            updateDraft({ ssh_fingerprint: latestTest.host_fingerprint })
                          }
                        >
                          填入锁定指纹
                        </button>
                      )}
                  </span>
                )}
              </div>
            )}
          </div>
        )}
      </div>
    </Card>
  );
}
