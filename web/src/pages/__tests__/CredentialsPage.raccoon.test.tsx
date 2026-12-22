import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  expandCredentialGroups,
  jsonResponse,
  makeCredential,
  mockCredentialsFetch,
  renderPage,
  settle,
  userEvent,
} from "@/test-utils";
import { AddCredentialDialog } from "../../components/AddCredentialDialog";
import { BatchImportDialog } from "../../components/BatchImportDialog";
import { parseCredentialInput } from "../../lib/credentialImport";
import { CredentialsPage } from "../CredentialsPage";

describe("小浣熊导入、三端积分与桌面授权换码", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("单个添加与批量导入选中小浣熊时展示 F12 一键提取，且不再硬编码默认昵称", async () => {
    const requests: Record<string, unknown>[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input) === "/api/credentials" && init?.method === "POST") {
          requests.push(JSON.parse(String(init.body)));
          return jsonResponse({ id: "cred_rc1", merged: false });
        }
        return jsonResponse({});
      }),
    );

    renderPage(
      <AddCredentialDialog
        open
        onClose={vi.fn()}
        credentialCount={0}
        hasZen={false}
        hasKilo={false}
        onImported={vi.fn()}
        onNotice={vi.fn()}
        onError={vi.fn()}
      />,
    );

    // 1. 登录 Tab 下的小浣熊手工添加：含 F12 提取说明，支持 Cookie 提交，不填硬编码「小浣熊」
    await userEvent.click(screen.getByTestId("manual-raccoon-summary"));
    expect(screen.getByTestId("raccoon-import-help")).toBeVisible();
    expect(screen.getByTestId("raccoon-copy-command")).toBeVisible();
    fireEvent.change(screen.getByTestId("raccoon-token"), {
      target: { value: "xhx_token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJwdS0xIn0.sig; other=1" },
    });
    await userEvent.click(screen.getByTestId("add-raccoon"));
    expect(requests[0]).toMatchObject({
      provider: "raccoon",
      nickname: "",
      credential: { cookie: "xhx_token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJwdS0xIn0.sig; other=1" },
    });

    // 2. JSON 导入 Tab 选中小浣熊同样展示 F12 提取说明
    await userEvent.click(screen.getByTestId("add-credential-tab-import"));
    await userEvent.selectOptions(screen.getByTestId("import-provider"), "raccoon");
    expect(screen.getByTestId("raccoon-json-help")).toBeVisible();
  });

  it("批量导入选中小浣熊时展示 F12 一键提取说明，并支持 cURL 识别与手机号/UID 默认命名", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({ groups: [] })));
    renderPage(
      <BatchImportDialog onClose={vi.fn()} onImported={vi.fn()} onNotice={vi.fn()} />,
    );
    expect(screen.queryByTestId("batch-raccoon-help")).toBeNull();
    await userEvent.selectOptions(screen.getByTestId("batch-provider"), "raccoon");
    expect(screen.getByTestId("batch-raccoon-help")).toBeVisible();

    const parsedCurl = parseCredentialInput(
      "curl 'https://xiaohuanxiong.com/api/web/auth/v1/user_info' -H 'Cookie: xhx_token=tok1234567890123456'",
      "miora",
    );
    expect(parsedCurl.ok && parsedCurl.provider).toBe("raccoon");

    const parsedPhone = parseCredentialInput(
      JSON.stringify({ access_token: "tok1234567890123456", phone: "13900001111", uid: "8792842" }),
      "raccoon",
    );
    expect(parsedPhone.ok && parsedPhone.nickname).toBe("13900001111");
  });

  it("行内三点菜单提供二/三级新人三端积分、分端状态弹窗，以及重新提取 Key 桌面授权换码", async () => {
    const fetchMock = mockCredentialsFetch({
      "/api/credentials/rc-1/raccoon/tasks": () =>
        jsonResponse({
          tasks: [
            {
              key: "register_pack",
              label: "注册礼包",
              points: 3000,
              claimable: false,
              description: "注册即自动发放",
              status: "completed",
              completed: true,
            },
            {
              key: "desktop_login",
              label: "桌面端登录奖励",
              points: 3000,
              claimable: true,
              description: "桌面端 +3000",
              status: "unfinished",
              completed: false,
            },
            {
              key: "mobile_login",
              label: "移动端登录奖励",
              points: 3000,
              claimable: true,
              description: "移动端 +3000",
              status: "unfinished",
              completed: false,
            },
          ],
        }),
      "/api/credentials/rc-1/raccoon/claim-points": () =>
        jsonResponse({
          granted_points: 3000,
          results: [
            {
              key: "desktop_login",
              label: "桌面端登录奖励",
              display_name: "桌面端登录奖励",
              granted: true,
              already_claimed: false,
              points: 3000,
            },
          ],
          tasks: [
            {
              key: "register_pack",
              label: "注册礼包",
              points: 3000,
              claimable: false,
              description: "注册即自动发放",
              status: "completed",
              completed: true,
            },
            {
              key: "desktop_login",
              label: "桌面端登录奖励",
              points: 3000,
              claimable: true,
              description: "桌面端 +3000",
              status: "completed",
              completed: true,
            },
            {
              key: "mobile_login",
              label: "移动端登录奖励",
              points: 3000,
              claimable: true,
              description: "移动端 +3000",
              status: "unfinished",
              completed: false,
            },
          ],
        }),
      "/api/credentials/rc-1/raccoon/exchange-code": () => jsonResponse({ ok: true }),
      "/api/credentials": () =>
        jsonResponse({
          is_admin: true,
          is_operator: true,
          credentials: [
            makeCredential({
              provider: "raccoon",
              id: "rc-1",
              nickname: "13900008888",
              token_expires_at: Math.floor(Date.now() / 1000) + 15 * 86400,
              has_refresh_token: false,
            }),
          ],
        }),
    });

    renderPage(<CredentialsPage />, { username: "root", is_admin: true });
    await settle();
    await expandCredentialGroups();

    expect(screen.getByTestId("token-refreshable-rc-1")).toHaveTextContent("需授权续签");

    // 1. 打开行内三点菜单，检查手动续签置灰 & 展开新人三端积分二级菜单
    await userEvent.click(await screen.findByTestId("actions-rc-1"));
    expect(screen.getByRole("menuitem", { name: "手动续签" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    await userEvent.hover(screen.getByTestId("raccoon-points-sub-rc-1"));
    await userEvent.click(await screen.findByTestId("raccoon-tasks-open-rc-1"));

    const tasksDialog = within(await screen.findByTestId("raccoon-tasks-dialog"));
    expect(await tasksDialog.findByTestId("raccoon-task-desktop_login")).toBeVisible();
    // 切换移动端分页只展示移动端，再切回全部点击单独领取桌面端
    await userEvent.click(tasksDialog.getByTestId("raccoon-tasks-tabs-mobile_login"));
    expect(tasksDialog.queryByTestId("raccoon-task-desktop_login")).toBeNull();
    expect(tasksDialog.getByTestId("raccoon-task-mobile_login")).toBeVisible();
    await userEvent.click(tasksDialog.getByTestId("raccoon-tasks-tabs-all"));
    await userEvent.click(tasksDialog.getByTestId("raccoon-claim-desktop_login"));
    expect(await tasksDialog.findByTestId("raccoon-tasks-notice")).toHaveTextContent("+3000");
    await userEvent.click(tasksDialog.getByTestId("raccoon-tasks-close"));

    // 2. 重新提取 Key：展示可复制的授权链接，并支持粘贴回调链接换新 30 天票
    await userEvent.click(await screen.findByTestId("actions-rc-1"));
    await userEvent.click(screen.getByRole("menuitem", { name: "重新提取 Key" }));
    const refreshDialog = within(screen.getByRole("dialog", { name: "重新提取 Key" }));
    expect(refreshDialog.getByTestId("raccoon-no-refresh-hint")).toBeVisible();
    expect(refreshDialog.getByTestId("raccoon-auth-url")).toHaveTextContent(
      "https://xiaohuanxiong.com/authorize?login_source=desktop",
    );
    expect(refreshDialog.getByTestId("raccoon-copy-auth-url")).toBeVisible();
    fireEvent.change(refreshDialog.getByTestId("raccoon-auth-code-input"), {
      target: { value: "office-raccoon://callback?code=fresh-code-99" },
    });
    await userEvent.click(refreshDialog.getByTestId("raccoon-exchange-code-submit"));
    await waitFor(() =>
      expect(screen.getByText("已通过桌面授权换码续签新 30 天凭证。")).toBeVisible(),
    );
    expect(
      fetchMock.mock.calls.some(
        ([path, init]) =>
          path === "/api/credentials/rc-1/raccoon/exchange-code"
          && init?.method === "POST"
          && JSON.parse(String(init.body)).code === "office-raccoon://callback?code=fresh-code-99",
      ),
    ).toBe(true);
  });
});
