import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { expandCredentialGroups, jsonResponse, makeCredential, mockCredentialsFetch,
  renderPage, settle, userEvent } from "@/test-utils";
import type { Provider } from "../../api/types";
import { CredentialsPage } from "../CredentialsPage";

const id = "current-account";
const url = `/api/credentials/${id}`;

async function open(provider: Provider) {
  renderPage(<CredentialsPage />, { username: "root", is_admin: true });
  await settle();
  await expandCredentialGroups();
  await userEvent.click(await screen.findByTestId(`actions-${id}`));
  await userEvent.click(screen.getByRole("menuitem", { name: "重新提取 Key" }));
  const dialog = screen.getByRole("dialog", { name: "重新提取 Key" });
  expect(dialog).toHaveTextContent(`现有 ${provider} 账号`);
  return within(dialog);
}

function mock(provider: Provider, routes: Parameters<typeof mockCredentialsFetch>[0]) {
  return mockCredentialsFetch({
    ...routes,
    "/api/credentials": () => jsonResponse({ is_admin: true, is_operator: true,
      credentials: [makeCredential({ provider, id, nickname: `现有 ${provider} 账号` })] }),
  });
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("Miora 从账号菜单续签，失败后可将新凭证保存到同一个账号", async () => {
  const fetch = mock("miora", {
    [`${url}/refresh`]: () => jsonResponse({ error: { message: "刷新令牌已失效" } }, 400),
    [`${url}/credential`]: () => jsonResponse({ ok: true }),
  });
  const dialog = await open("miora");
  await userEvent.click(dialog.getByRole("button", { name: "使用已保存的令牌重新提取" }));
  expect(await dialog.findByRole("alert")).toHaveTextContent("刷新令牌已失效");
  expect(dialog.getByRole("link", { name: "打开 Miora 登录" })).toBeVisible();
  const input = dialog.getByRole("textbox", { name: "粘贴新凭证" });
  const replacement = { provider: "miora", nickname: "忽略外层昵称", tags: ["ignore"],
    credential: { authToken: "synthetic-replacement", refreshToken: "synthetic-refresh" } };
  fireEvent.change(input, { target: { value: JSON.stringify({ ...replacement, provider: "trae" }) } });
  await userEvent.click(dialog.getByRole("button", { name: "替换当前凭证" }));
  expect(dialog.getByRole("alert")).toHaveTextContent("新凭证与当前渠道不匹配");
  expect(fetch.mock.calls.some(([path]) => path === `${url}/credential`)).toBe(false);

  fireEvent.change(input, { target: { value: JSON.stringify(replacement) } });
  await userEvent.click(dialog.getByRole("button", { name: "替换当前凭证" }));
  await waitFor(() => expect(screen.getByText("已重新提取并更新当前账号凭证。")).toBeVisible());
  expect(fetch.mock.calls.filter(([path]) => path === `${url}/refresh`)[0]?.[1]?.method).toBe("POST");
  const request = fetch.mock.calls.find(([path]) => path === `${url}/credential`)?.[1];
  expect(request?.method).toBe("PUT");
  expect(JSON.parse(String(request?.body))).toEqual({ provider: "miora", credential: replacement.credential });
  expect(screen.queryByRole("dialog", { name: "重新提取 Key" })).toBeNull();
});

it("CodeArts 重新授权将目标账号带入登录与回调请求", async () => {
  const fetch = mock("codearts", {
    "/api/auth/upstream/start": () => jsonResponse({ state: "pasted-state", flow: "paste",
      auth_url: "https://example.com/authorize" }),
    "/api/auth/upstream/complete": () => jsonResponse({ status: "success", credential_id: id, merged: true }),
  });
  const dialog = await open("codearts");
  await userEvent.click(dialog.getByText("重新授权当前账号"));
  await userEvent.click(dialog.getByRole("button", { name: "获取链接" }));
  expect(await dialog.findByRole("link", { name: "打开授权页面" })).toHaveAttribute("href", "https://example.com/authorize");
  const callback = "http://127.0.0.1:12800/oauth/callback?code=fixture";
  fireEvent.change(dialog.getByRole("textbox", { name: "CodeArts 回调链接" }), { target: { value: callback } });
  await userEvent.click(dialog.getByRole("button", { name: "完成登录" }));
  await waitFor(() => expect(screen.getByText("已重新提取并更新当前账号凭证。")).toBeVisible());
  for (const action of ["start", "complete"]) {
    const init = fetch.mock.calls.find(([path]) => path === `/api/auth/upstream/${action}`)?.[1];
    expect(JSON.parse(String(init?.body))).toMatchObject({ provider: "codearts", credential_id: id });
  }
});

it("Miora 凭证列表与续签弹窗按 has_refresh_token 区分自动续签与仅短期票", async () => {
  mockCredentialsFetch({
    "/api/credentials": () => jsonResponse({
      is_admin: true,
      is_operator: true,
      credentials: [
        makeCredential({
          provider: "miora",
          id: "miora-short",
          nickname: "old@mexta.top",
          token_expires_at: Math.floor(Date.now() / 1000) + 10 * 86400,
          has_refresh_token: false,
        }),
        makeCredential({
          provider: "miora",
          id: "miora-auto",
          nickname: "new@mexta.top",
          token_expires_at: 0,
          has_refresh_token: true,
        }),
      ],
    }),
  });
  renderPage(<CredentialsPage />, { username: "root", is_admin: true });
  await settle();
  await expandCredentialGroups();
  expect(screen.getByTestId("token-refreshable-miora-short")).toHaveTextContent("仅短期票");
  expect(screen.getByTestId("token-refreshable-miora-auto")).toHaveTextContent("自动续签");

  await userEvent.click(await screen.findByTestId("actions-miora-short"));
  await userEvent.click(screen.getByRole("menuitem", { name: "重新提取 Key" }));
  const dialog = within(screen.getByRole("dialog", { name: "重新提取 Key" }));
  expect(dialog.getByRole("button", { name: "使用已保存的令牌重新提取" })).toBeDisabled();
  expect(dialog.getByTestId("miora-no-refresh-hint")).toHaveTextContent("不含 refresh_token");
});

it("三点菜单为 Miora 及其他可续签渠道提供一键手动续签，无 refresh_token 的 Miora 置灰", async () => {
  const fetch = mockCredentialsFetch({
    "/api/credentials": () => jsonResponse({
      is_admin: true,
      is_operator: true,
      credentials: [
        makeCredential({ provider: "miora", id: "m-ok", nickname: "ok@mexta.top", has_refresh_token: true }),
        makeCredential({ provider: "miora", id: "m-no", nickname: "no@mexta.top", has_refresh_token: false }),
        makeCredential({ provider: "codearts", id: "ca-1", nickname: "ca-account" }),
      ],
    }),
    "/api/credentials/m-ok/refresh": () => jsonResponse({ ok: true }),
    "/api/credentials/ca-1/refresh": () => jsonResponse({ ok: true }),
  });
  renderPage(<CredentialsPage />, { username: "root", is_admin: true });
  await settle();
  await expandCredentialGroups();

  await userEvent.click(await screen.findByTestId("actions-m-no"));
  expect(screen.getByRole("menuitem", { name: "手动续签" })).toHaveAttribute("aria-disabled", "true");
  await userEvent.keyboard("{Escape}");

  await userEvent.click(await screen.findByTestId("actions-m-ok"));
  await userEvent.click(screen.getByRole("menuitem", { name: "手动续签" }));
  await waitFor(() => expect(screen.getByText("续签成功：已更新令牌并入队重新探测额度。")).toBeVisible());
  expect(fetch.mock.calls.some(([path, init]) => path === "/api/credentials/m-ok/refresh" && init?.method === "POST")).toBe(true);

  await userEvent.click(await screen.findByTestId("actions-ca-1"));
  await userEvent.click(screen.getByRole("menuitem", { name: "手动续签" }));
  await waitFor(() => expect(
    fetch.mock.calls.some(([path, init]) => path === "/api/credentials/ca-1/refresh" && init?.method === "POST"),
  ).toBe(true));
});
