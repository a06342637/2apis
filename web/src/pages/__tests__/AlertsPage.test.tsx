import { QueryClient } from "@tanstack/react-query";
import { screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AlertsPage } from "../AlertsPage";
import { renderPage, settle, userEvent } from "@/test-utils";

function stubFetch(body: unknown, status = 200) {
  const spy = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) =>
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
  vi.stubGlobal("fetch", spy);
  return spy;
}

const ALERT = {
  id: "alert_1", ts: 1_700_000_000, rule: "pool_empty", severity: "critical",
  scope: "pool", message: "凭证池可用数为 0", detail: "{}", delivered: 1,
  delivery_error: null, resolved_at: null, read_at: null,
};

describe("AlertsPage", () => {
  it("默认每页 10 条，翻页发送 offset 并保留底部分页", async () => {
    const spy = stubFetch({ alerts: [ALERT], total: 21, unread_total: 21 });
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    expect(screen.getByTestId("alerts-page-size")).toHaveValue("10");
    expect(spy.mock.calls.some(([url]) => String(url).includes("limit=10&offset=0"))).toBe(true);
    await userEvent.click(screen.getByTestId("alerts-next"));
    await settle();
    expect(screen.getByTestId("alerts-page-info")).toHaveTextContent("第 2 / 3 页");
    expect(spy.mock.calls.some(([url]) => String(url).includes("limit=10&offset=10"))).toBe(true);
    await userEvent.selectOptions(screen.getByTestId("alerts-page-size"), "20");
    await settle();
    expect(screen.getByTestId("alerts-page-info")).toHaveTextContent("第 1 / 2 页");
    expect(spy.mock.calls.some(([url]) => String(url).includes("limit=20&offset=0"))).toBe(true);
  });

  it("全部已读跨分页 POST 并刷新列表和侧栏，已读不等于恢复", async () => {
    let read = false;
    const spy = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === "/api/alerts/read-all") {
        expect(init?.method).toBe("POST");
        expect(init?.body).toBeUndefined();
        read = true;
        return new Response(JSON.stringify({ ok: true, updated: 12 }));
      }
      return new Response(JSON.stringify({
        alerts: [{ ...ALERT, read_at: read ? 1_700_000_500 : null }],
        total: 12, unread_total: read ? 0 : 12,
      }));
    });
    vi.stubGlobal("fetch", spy);
    const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    expect(screen.getByTestId("alert-row-alert_1")).toHaveTextContent("未读");
    expect(screen.getByTestId("alerts-page")).toHaveTextContent("覆盖所有分页的历史告警");
    await userEvent.click(screen.getByTestId("alerts-read-all"));
    await settle();
    expect(screen.getByTestId("alert-row-alert_1")).toHaveTextContent("已读");
    expect(screen.getByTestId("alert-row-alert_1")).toHaveTextContent("严重");
    expect(screen.getByTestId("alert-resolve-alert_1")).toBeInTheDocument();
    expect(screen.getByTestId("alerts-read-all")).toBeDisabled();
    expect(invalidate.mock.calls.some(([filter]) => filter?.queryKey?.includes("alerts"))).toBe(true);
    expect(invalidate.mock.calls.some(([filter]) => filter?.queryKey?.includes("nav-badges"))).toBe(true);
    expect(spy.mock.calls.filter(([url]) => String(url).startsWith("/api/alerts?")).length).toBeGreaterThan(1);
  });

  it("当前页全已读但其他页有未读时仍可全部已读", async () => {
    stubFetch({ alerts: [{ ...ALERT, read_at: 1, resolved_at: null }], total: 20, unread_total: 5 });
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    expect(screen.getByTestId("alerts-read-all")).toBeEnabled();
    expect(screen.getByTestId("alert-row-alert_1")).toHaveTextContent("已读");
  });

  it("全部已读失败展示错误且不改变阅读和恢复状态", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith("/read-all")) {
        return new Response(JSON.stringify({ error: { message: "read failed" } }), { status: 500 });
      }
      return new Response(JSON.stringify({ alerts: [ALERT], total: 1, unread_total: 1 }));
    }));
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    await userEvent.click(screen.getByTestId("alerts-read-all"));
    await waitFor(() => expect(screen.getByTestId("read-all-error")).toHaveTextContent("read failed"));
    expect(screen.getByTestId("alert-row-alert_1")).toHaveTextContent("未读");
    expect(screen.getByTestId("alert-resolve-alert_1")).toBeEnabled();
    expect(screen.getByTestId("alerts-read-all")).toBeEnabled();
  });

  it("全部已读请求 pending 时禁用按钮", async () => {
    let finish: (() => void) | undefined;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith("/read-all")) {
        await new Promise<void>((resolve) => { finish = resolve; });
        return new Response(JSON.stringify({ ok: true, updated: 1 }));
      }
      return new Response(JSON.stringify({ alerts: [ALERT], total: 1, unread_total: 1 }));
    }));
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    await userEvent.click(screen.getByTestId("alerts-read-all"));
    expect(screen.getByTestId("alerts-read-all")).toBeDisabled();
    expect(screen.getByTestId("alerts-read-all")).toHaveTextContent("标记中");
    finish?.();
    await settle();
  });

  it("告警加载失败时禁用全部已读并显示失败态", async () => {
    stubFetch({ error: { message: "failed" } }, 500);
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    expect(screen.getByTestId("alerts-read-all")).toBeDisabled();
    expect(screen.getByTestId("alerts-error-state")).toBeInTheDocument();
  });

  it("无未读时禁用全部已读", async () => {
    stubFetch({ alerts: [ALERT], total: 1, unread_total: 0 });
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    expect(screen.getByTestId("alerts-read-all")).toBeDisabled();
  });

  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("渲染告警行：规则标签、级别、推送状态", async () => {
    stubFetch({ alerts: [
      ALERT,
      { ...ALERT, id: "alert_2", rule: "task_failed", severity: "warning",
        scope: "growth", delivered: 0, delivery_error: null },
      { ...ALERT, id: "alert_3", rule: "error_rate", severity: "warning",
        scope: "pool", delivered: 0, delivery_error: "500" },
    ] });
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();

    expect(screen.getByTestId("alerts-table")).toBeInTheDocument();
    expect(screen.getByTestId("alerts-page")).toHaveTextContent("后台周期评估九类规则");
    expect(screen.getByTestId("alerts-page")).toHaveTextContent("同一事件仅首次记录并推送");
    expect(screen.getByTestId("alerts-page")).toHaveTextContent("恢复只更新原记录，不另发通知");
    expect(screen.getByTestId("alert-row-alert_1")).toHaveTextContent("凭证池耗尽");
    expect(screen.getByTestId("alert-row-alert_1")).toHaveTextContent("严重");
    expect(screen.getByTestId("alert-row-alert_1")).toHaveTextContent("已推送");
    expect(screen.getByTestId("alert-row-alert_2")).toHaveTextContent("后台任务连续失败");
    expect(screen.getByTestId("alert-row-alert_2")).toHaveTextContent("站内");
    expect(screen.getByTestId("alert-row-alert_3")).toHaveTextContent("推送失败");
  });

  it("已恢复的告警显示「已恢复」而非严重度", async () => {
    stubFetch({ alerts: [
      { ...ALERT, id: "alert_r", resolved_at: 1_700_000_500 },
    ] });
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    const row = screen.getByTestId("alert-row-alert_r");
    expect(row).toHaveTextContent("已恢复");
    expect(row).toHaveTextContent("未读");
    expect(row).not.toHaveTextContent("严重");
  });

  it("未知规则回落到原始 key，不崩", async () => {
    stubFetch({ alerts: [{ ...ALERT, id: "alert_x", rule: "brand_new_rule" }] });
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    expect(screen.getByTestId("alert-row-alert_x")).toHaveTextContent("brand_new_rule");
  });

  it("对象列优先展示昵称与渠道，已删除凭证标短 id 并同步替换说明里的内部标识", async () => {
    stubFetch({
      alerts: [
        {
          ...ALERT,
          id: "alert_nick",
          rule: "checkin_failing",
          severity: "warning",
          scope: "cred_abcdef123456",
          scope_nickname: "主号",
          scope_provider: "raccoon",
          message: "凭证 cred_abcdef123456 连续 3 轮签到失败",
          detail: "{}",
        },
        {
          ...ALERT,
          id: "alert_del",
          rule: "checkin_failing",
          severity: "warning",
          scope: "cred_deadbeef9999",
          scope_nickname: null,
          scope_provider: null,
          message: "凭证 cred_deadbeef9999 连续 3 轮签到失败",
          detail: "{}",
        },
      ],
    });
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    const nickRow = screen.getByTestId("alert-row-alert_nick");
    expect(nickRow).toHaveTextContent("连续签到失败");
    expect(nickRow).toHaveTextContent("主号（小浣熊）");
    expect(nickRow).not.toHaveTextContent("cred_abcdef123456");

    const delRow = screen.getByTestId("alert-row-alert_del");
    expect(delRow).toHaveTextContent("cred_deadb（凭证已删除）");
    expect(delRow).toHaveTextContent("凭证 cred_deadb 连续 3 轮签到失败");
  });

  it("无记录时显示占位", async () => {
    stubFetch({ alerts: [] });
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    expect(screen.getByTestId("no-alerts")).toBeInTheDocument();
    expect(screen.getByTestId("alerts-read-all")).toBeDisabled();
  });

  it("未恢复的行有「标记恢复」按钮，已恢复的没有", async () => {
    stubFetch({ alerts: [
      ALERT,
      { ...ALERT, id: "alert_done", resolved_at: 1_700_000_500 },
    ] });
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    expect(screen.getByTestId("alert-resolve-alert_1")).toBeInTheDocument();
    expect(screen.queryByTestId("alert-resolve-alert_done")).not.toBeInTheDocument();
  });

  it("点「标记恢复」POST 到对应端点并回读列表", async () => {
    const spy = stubFetch({ alerts: [ALERT] });
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();

    await userEvent.click(screen.getByTestId("alert-resolve-alert_1"));
    await settle();

    const call = spy.mock.calls.find(
      ([input, init]) => String(input) === "/api/alerts/alert_1/resolve"
        && (init as RequestInit | undefined)?.method === "POST",
    );
    expect(call).toBeDefined();
    // 成功后失效列表 → 重新拉取（至少两次 GET /api/alerts）
    const listCalls = spy.mock.calls.filter(
      ([input]) => String(input).startsWith("/api/alerts"),
    );
    expect(listCalls.length).toBeGreaterThan(1);
  });

  it("标记恢复失败时展示错误，不静默", async () => {
    const spy = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/resolve")) {
        return new Response(JSON.stringify({ error: { message: "already resolved" } }),
                            { status: 400, headers: { "Content-Type": "application/json" } });
      }
      return new Response(JSON.stringify({ alerts: [ALERT] }), {
        status: 200, headers: { "Content-Type": "application/json" },
      });
    });
    vi.stubGlobal("fetch", spy);
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();

    await userEvent.click(screen.getByTestId("alert-resolve-alert_1"));

    await waitFor(() =>
      expect(screen.getByTestId("resolve-error")).toHaveTextContent("标记恢复失败"));
  });
});


describe("delete all alert notifications", () => {
  it("confirms all pages, cancels safely, refreshes badges and resets page", async () => {
    let deleted = false;
    const spy = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === "/api/alerts/delete-all") {
        expect(init?.method).toBe("POST");
        expect(init?.body).toBeUndefined();
        deleted = true;
        return new Response(JSON.stringify({ ok: true, deleted: 21 }));
      }
      return new Response(JSON.stringify({ alerts: deleted ? [] : [ALERT], total: deleted ? 0 : 21,
        unread_total: deleted ? 0 : 21 }));
    });
    vi.stubGlobal("fetch", spy);
    const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    await userEvent.click(screen.getByTestId("alerts-next"));
    await settle();
    await userEvent.click(screen.getByTestId("alerts-delete-all"));
    expect(screen.getByRole("dialog")).toHaveTextContent("全部 21 条通知");
    expect(screen.getByRole("dialog")).toHaveTextContent("不解除故障");
    await userEvent.click(screen.getByTestId("alerts-delete-cancel"));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(deleted).toBe(false);
    await userEvent.click(screen.getByTestId("alerts-delete-all"));
    await userEvent.click(screen.getByTestId("alerts-delete-confirm"));
    await settle();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByTestId("no-alerts")).toBeInTheDocument();
    expect(screen.getByTestId("alerts-delete-all")).toBeDisabled();
    expect(spy.mock.calls.at(-1)?.[0]).toContain("offset=0");
    expect(invalidate.mock.calls.some(([filter]) => filter?.queryKey?.includes("alerts"))).toBe(true);
    expect(invalidate.mock.calls.some(([filter]) => filter?.queryKey?.includes("nav-badges"))).toBe(true);
  });

  it("keeps confirmation pending then shows failure without deleting rows", async () => {
    let finish!: (response: Response) => void;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === "/api/alerts/delete-all") {
        return new Promise<Response>((resolve) => { finish = resolve; });
      }
      return new Response(JSON.stringify({ alerts: [ALERT], total: 1, unread_total: 1 }));
    }));
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    await userEvent.click(screen.getByTestId("alerts-delete-all"));
    await userEvent.click(screen.getByTestId("alerts-delete-confirm"));
    expect(screen.getByTestId("alerts-delete-confirm")).toBeDisabled();
    expect(screen.getByTestId("alerts-delete-cancel")).toBeDisabled();
    expect(screen.getByTestId("alerts-delete-all")).toBeDisabled();
    finish(new Response(JSON.stringify({ error: { message: "delete failed" } }), { status: 500 }));
    await waitFor(() => expect(screen.getByTestId("delete-all-error")).toHaveTextContent("delete failed"));
    expect(screen.getByTestId("alert-row-alert_1")).toBeInTheDocument();
    expect(screen.getByTestId("alerts-delete-confirm")).toBeEnabled();
  });

  it("disables delete when loading, empty or failed", async () => {
    stubFetch({ alerts: [], total: 0, unread_total: 0 });
    const view = renderPage(<AlertsPage />, { username: "root", is_admin: true });
    expect(screen.getByTestId("alerts-delete-all")).toBeDisabled();
    await settle();
    expect(screen.getByTestId("alerts-delete-all")).toBeDisabled();
    view.unmount();
    stubFetch({ error: { message: "unavailable" } }, 500);
    renderPage(<AlertsPage />, { username: "root", is_admin: true });
    await settle();
    expect(screen.getByTestId("alerts-delete-all")).toBeDisabled();
  });
});
