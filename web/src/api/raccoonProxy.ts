import { request } from "./client";

export type RaccoonProxyMode = "off" | "http" | "socks5" | "ssh";
export type RaccoonProxyScheme = "http" | "https" | "socks5" | "socks5h";

export interface RaccoonProxyConfig {
  mode: RaccoonProxyMode;
  scheme: RaccoonProxyScheme;
  host: string;
  port: number;
  username: string;
  password?: string;
  has_password?: boolean;
  clear_password?: boolean;
  ssh_host: string;
  ssh_port: number;
  ssh_username: string;
  ssh_password?: string;
  has_ssh_password?: boolean;
  clear_ssh_password?: boolean;
  ssh_fingerprint: string;
}

export interface RaccoonProxyTestResult {
  ok: boolean;
  waf_blocked: boolean;
  status_code: number | null;
  latency_ms: number;
  egress_ip: string;
  mode: RaccoonProxyMode;
  host_fingerprint: string;
  tested_at: number;
  message: string;
}

export interface RaccoonProxyStatus {
  config: RaccoonProxyConfig;
  runtime: {
    active: boolean;
    mode: RaccoonProxyMode;
    summary: string;
    env_proxy_configured: boolean;
    local_port: number | null;
    tunnel_alive: boolean;
    last_error: string;
    last_test: RaccoonProxyTestResult | null;
  };
}

const ROOT = "/api/raccoon/proxy";

function stripFlags(draft: RaccoonProxyConfig): Record<string, unknown> {
  const payload: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(draft)) {
    if (key.startsWith("has_")) continue;
    payload[key] = value;
  }
  return payload;
}

export const raccoonProxyApi = {
  status: () => request<RaccoonProxyStatus>(ROOT),
  save: (draft: RaccoonProxyConfig) =>
    request<RaccoonProxyStatus>(
      ROOT,
      { method: "PUT", body: JSON.stringify(stripFlags(draft)) },
      35_000,
    ),
  test: (draft?: RaccoonProxyConfig) =>
    request<RaccoonProxyTestResult>(
      `${ROOT}/test`,
      {
        method: "POST",
        body: draft ? JSON.stringify(stripFlags(draft)) : "{}",
      },
      35_000,
    ),
};
