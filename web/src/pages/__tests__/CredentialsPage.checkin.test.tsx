import { screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import {
  expandCredentialGroups, jsonResponse, makeCredential, mockCredentialsFetch,
  renderPage, settle, userEvent,
} from "@/test-utils";
import { CredentialsPage } from "../CredentialsPage";

const OPERATOR = { username: "op", is_admin: false, role: "operator" } as const;
const target = "raccoon-selected";
const settingsUrl = `/api/credentials/${target}/checkin-settings`;

async function openMenu(id: string) {
  await userEvent.click(await screen.findByTestId(`actions-${id}`));
}

async function expand() {
  await settle();
  await expandCredentialGroups();
}

describe("单账号启停签到", () => {
  it("从三点菜单启停，服务端状态回显，仍可查看记录和探测", async () => {
    let paused = false;
    const fetch = mockCredentialsFetch({
      [`/api/credentials/${target}/checkin-events`]: { events: [] },
      "/api/credentials": () => jsonResponse({ is_operator: true, credentials: [
        makeCredential({ id: target, provider: "raccoon", checkin_paused: paused }),
        makeCredential({ id: "other", provider: "raccoon" }),
      ] }),
    });
    const dispatch = fetch.getMockImplementation()!;
    fetch.mockImplementation((input, init) => {
      if (String(input) === settingsUrl && init?.method === "PUT") {
        ({ paused } = JSON.parse(String(init.body)));
        return Promise.resolve(jsonResponse({ checkin_paused: paused }));
      }
      return dispatch(input, init);
    });
    renderPage(<CredentialsPage />, OPERATOR);
    await expand();

    await openMenu(target);
    await userEvent.click(screen.getByRole("menuitem", { name: "停止签到" }));
    const checkin = screen.getByTestId(`checkin-${target}`);
    await waitFor(() => expect(checkin).toHaveTextContent("已停签"));
    expect(checkin).toBeDisabled();
    expect(screen.getByTestId("checkin-other")).toBeEnabled();
    expect(screen.getByTestId(`probe-${target}`)).toBeEnabled();
    expect(screen.getByText("已停止该账号签到，不影响模型调用。")).toBeInTheDocument();

    await openMenu(target);
    expect(screen.getByRole("menuitem", { name: "恢复签到" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("menuitem", { name: "签到记录" }));
    expect(await screen.findByTestId(`checkin-drawer-${target}`)).toBeInTheDocument();
    await openMenu(target);
    await userEvent.click(screen.getByRole("menuitem", { name: "恢复签到" }));
    await waitFor(() => expect(checkin).toBeEnabled());
    expect(checkin).toHaveTextContent("签到");
    expect(screen.getByText("已恢复该账号签到。")).toBeInTheDocument();
    expect(fetch.mock.calls.filter(([url]) => url === settingsUrl).map(([, init]) => ({
      method: init?.method, body: JSON.parse(String(init?.body)),
    }))).toEqual([
      { method: "PUT", body: { paused: true } }, { method: "PUT", body: { paused: false } },
    ]);
    expect(fetch.mock.calls.some(([url, init]) =>
      String(url).endsWith("/checkin") && init?.method === "POST")).toBe(false);
  }, 15_000);

  it("接口拒绝时不把账号显示成已停签", async () => {
    mockCredentialsFetch({
      [settingsUrl]: () => jsonResponse({ error: { message: "账号已删除" } }, 400),
      "/api/credentials": { is_operator: true,
        credentials: [makeCredential({ id: target, provider: "raccoon" })] },
    });
    renderPage(<CredentialsPage />, OPERATOR);
    await expand();
    await openMenu(target);
    await userEvent.click(screen.getByRole("menuitem", { name: "停止签到" }));
    expect(await screen.findByText("账号已删除")).toBeInTheDocument();
    expect(screen.getByTestId(`checkin-${target}`)).toBeEnabled();
  });

  it("不支持签到的渠道没有启停入口", async () => {
    mockCredentialsFetch({ "/api/credentials": { is_operator: true,
      credentials: [makeCredential({ id: target, provider: "miora" })] } });
    renderPage(<CredentialsPage />, OPERATOR);
    await expand();
    await openMenu(target);
    expect(screen.queryByRole("menuitem", { name: /停止签到|恢复签到/ })).not.toBeInTheDocument();
  });

  it("只读用户不能改签到设置", async () => {
    mockCredentialsFetch({ "/api/credentials": { is_operator: false,
      credentials: [makeCredential({ id: target, provider: "raccoon" })] } });
    renderPage(<CredentialsPage />, { username: "viewer", is_admin: false });
    await expand();
    expect(screen.getByTestId(`row-${target}`)).toBeInTheDocument();
    expect(screen.queryByTestId(`actions-${target}`)).not.toBeInTheDocument();
  });
});
