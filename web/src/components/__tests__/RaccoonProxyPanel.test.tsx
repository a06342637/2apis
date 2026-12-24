import { screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { RaccoonProxyPanel } from "../RaccoonProxyPanel";
import { jsonResponse, renderPage, settle, userEvent } from "@/test-utils";

const BASE_STATUS = {
  config: {
    mode: "off" as const,
    scheme: "socks5h" as const,
    host: "",
    port: 1080,
    username: "",
    has_password: false,
    ssh_host: "",
    ssh_port: 22,
    ssh_username: "root",
    has_ssh_password: false,
    ssh_fingerprint: "",
  },
  runtime: {
    active: false,
    mode: "off" as const,
    summary: "直连（未配置专属代理）",
    env_proxy_configured: false,
    local_port: null,
    tunnel_alive: false,
    last_error: "",
    last_test: null,
  },
};

describe("RaccoonProxyPanel", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  it("支持切换 SSH 模式填写 IP/root/密码、检测连通性、回填指纹并保存生效", async () => {
    const calls: { url: string; method: string; body?: string }[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      calls.push({ url, method, body: typeof init?.body === "string" ? init.body : undefined });
      if (url.endsWith("/api/raccoon/proxy/test") && method === "POST") {
        return jsonResponse({
          ok: true,
          waf_blocked: false,
          status_code: 200,
          latency_ms: 145,
          egress_ip: "121.40.1.2 (CN Hangzhou)",
          mode: "ssh",
          host_fingerprint: "SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
          tested_at: 1_700_000_000,
          message: "连通正常，已通过小浣熊 WAF 检测（HTTP 200，145ms）",
        });
      }
      if (url.endsWith("/api/raccoon/proxy") && method === "PUT") {
        return jsonResponse({
          config: {
            ...BASE_STATUS.config,
            mode: "ssh",
            ssh_host: "121.40.1.2",
            ssh_port: 22,
            ssh_username: "root",
            has_ssh_password: true,
            ssh_fingerprint: "SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
          },
          runtime: {
            active: true,
            mode: "ssh",
            summary: "ssh://root@121.40.1.2:22 → 127.0.0.1:43210",
            env_proxy_configured: false,
            local_port: 43210,
            tunnel_alive: true,
            last_error: "",
            last_test: null,
          },
        });
      }
      return jsonResponse(BASE_STATUS);
    });
    vi.stubGlobal("fetch", fetchMock);

    const user = userEvent.setup();
    renderPage(<RaccoonProxyPanel />);
    await settle();

    expect(screen.getByTestId("raccoon-proxy-status-badge")).toHaveTextContent("当前直连");

    await user.click(screen.getByTestId("raccoon-proxy-mode-ssh"));
    await user.type(screen.getByTestId("raccoon-ssh-host"), "121.40.1.2");
    await user.type(screen.getByTestId("raccoon-ssh-password"), "demo-val-123");

    await user.click(screen.getByTestId("raccoon-proxy-test"));
    await waitFor(() => {
      expect(screen.getByTestId("raccoon-proxy-test-result")).toHaveTextContent("已通过小浣熊 WAF 检测");
    });
    expect(screen.getByTestId("raccoon-proxy-test-result")).toHaveTextContent("121.40.1.2 (CN Hangzhou)");

    await user.click(screen.getByTestId("raccoon-ssh-pin-fingerprint"));
    expect(screen.getByTestId("raccoon-ssh-fingerprint")).toHaveValue(
      "SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
    );

    await user.click(screen.getByTestId("raccoon-proxy-save"));
    await waitFor(() => {
      expect(screen.getByTestId("raccoon-proxy-status-badge")).toHaveTextContent("SSH 隧道已连接");
    });
    const putCall = calls.find((c) => c.method === "PUT");
    expect(putCall?.body).toContain('"ssh_host":"121.40.1.2"');
    expect(putCall?.body).toContain('"ssh_password":"demo-val-123"');
  });

  it("支持快捷粘贴解析 SOCKS5 / HTTP 代理地址并展示 WAF 403 拦截提示", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/api/raccoon/proxy/test") && init?.method === "POST") {
          return jsonResponse({
            ok: false,
            waf_blocked: true,
            status_code: 403,
            latency_ms: 88,
            egress_ip: "147.224.11.209 (US)",
            mode: "socks5",
            host_fingerprint: "",
            tested_at: 1_700_000_000,
            message: "代理已连通，但出口仍被小浣熊火山引擎 WAF 拦截（HTTP 403）",
          });
        }
        return jsonResponse(BASE_STATUS);
      }),
    );

    const user = userEvent.setup();
    renderPage(<RaccoonProxyPanel />);
    await settle();

    await user.click(screen.getByTestId("raccoon-proxy-mode-socks5"));
    await user.type(
      screen.getByTestId("raccoon-proxy-quick-url"),
      "http://alice:demo123@10.20.30.40:7890",
    );
    await user.click(screen.getByTestId("raccoon-proxy-parse-url"));

    expect(screen.getByTestId("raccoon-proxy-host")).toHaveValue("10.20.30.40");
    expect(screen.getByTestId("raccoon-proxy-port")).toHaveValue(7890);
    expect(screen.getByTestId("raccoon-proxy-username")).toHaveValue("alice");

    await user.click(screen.getByTestId("raccoon-proxy-test"));
    await waitFor(() => {
      expect(screen.getByTestId("raccoon-proxy-test-result")).toHaveTextContent("火山引擎 WAF 拦截");
    });
  });
});
