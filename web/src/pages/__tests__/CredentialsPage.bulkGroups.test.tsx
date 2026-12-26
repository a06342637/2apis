import { QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Layout } from "@/Layout";
import type { CredentialGroup } from "@/api/types";
import { fullSession, jsonResponse, makeClient, makeCredential, renderPage, userEvent } from "@/test-utils";
import { CredentialsPage } from "../CredentialsPage";

const rows = [
  makeCredential({ id: "mi-a", provider: "miora", nickname: "匹配主号" }),
  makeCredential({ id: "mi-b", provider: "miora", nickname: "匹配备用" }),
  makeCredential({ id: "mi-hidden", provider: "miora", nickname: "隐藏账号" }),
  makeCredential({ id: "ca-a", provider: "codearts", nickname: "其他渠道" }),
];
function setup(options: { write?: boolean; accounts?: typeof rows; move?: (id: string, body: unknown) => Response | Promise<Response> } = {}) {
  const write = options.write ?? true;
  let groups: CredentialGroup[] = [
    { id: "g1", provider: "miora", name: "原分组", credential_ids: ["mi-a", "mi-hidden"], member_count: 2, created_at: 1, updated_at: 1 },
    { id: "g2", provider: "miora", name: "目标分组", credential_ids: ["mi-b"], member_count: 1, created_at: 1, updated_at: 1 },
  ];
  const moves: { id: string; body: { group_id: string | null; expected_group_ids: string[] } }[] = [];
  const signals: AbortSignal[] = [];
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const match = url.match(/^\/api\/credentials\/([^/]+)\/group$/);
    if (match && init?.method === "PUT") {
      const id = match[1];
      const body = JSON.parse(String(init.body));
      moves.push({ id, body });
      signals.push(init.signal!);
      const result = options.move ? await options.move(id, body) : jsonResponse({ ok: true });
      if (result.ok) groups = groups.map((group) => {
        const members = (group.credential_ids ?? []).filter((member) => member !== id);
        if (body.group_id === group.id) members.push(id);
        return { ...group, credential_ids: members, member_count: members.length };
      });
      return result;
    }
    if (url.startsWith("/api/credentials")) return jsonResponse({ credentials: options.accounts ?? rows,
      is_operator: write, is_admin: false, expiry_window_seconds: 129600, expiry_secondary_window_seconds: 604800, token_expiry_warning_seconds: 3600 });
    if (url.startsWith("/api/credential-groups")) return jsonResponse({ groups, is_operator: write });
    if (url === "/api/playground/models") return jsonResponse({ data: [] });
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", fetch);
  return { fetch, moves, signals, getGroups: () => groups };
}
async function selectVisible() {
  await screen.findByTestId("group-select-miora");
  fireEvent.change(screen.getByTestId("credential-search"), { target: { value: "匹配" } });
  await userEvent.click(screen.getByTestId("group-select-miora"));
  await userEvent.click(screen.getByTestId("batch-move-groups"));
  await userEvent.click(screen.getByTestId("bulk-move-group-g2"));
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

describe("凭证页可见选择批量分组", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("operator筛选全选只调整可见选中账号，隐藏选中及未选账号不受影响", async () => {
    const { moves, getGroups } = setup();
    renderPage(<CredentialsPage />, { username: "ops", role: "operator", is_admin: false });
    await screen.findByTestId("group-toggle-miora");
    await userEvent.click(screen.getByTestId("group-toggle-miora"));
    await userEvent.click(screen.getByTestId("select-mi-hidden"));
    await selectVisible();
    expect(screen.getByTestId("bulk-move-group-save")).toHaveTextContent("确认调整 2 个账号");
    await userEvent.click(screen.getByTestId("bulk-move-group-save"));
    await screen.findByTestId("credentials-bulk-move-result");
    expect(moves).toEqual([
      { id: "mi-a", body: { group_id: "g2", expected_group_ids: ["g1"] } },
      { id: "mi-b", body: { group_id: "g2", expected_group_ids: ["g2"] } },
    ]);
    expect(getGroups()[0].credential_ids).toEqual(["mi-hidden"]);
    expect(getGroups()[1].credential_ids).toEqual(["mi-a", "mi-b"]);
    expect(screen.queryByTestId("credentials-batch-bar")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "关闭" }));
    fireEvent.change(screen.getByTestId("credential-search"), { target: { value: "隐藏" } });
    expect(screen.getByTestId("select-mi-hidden")).toBeChecked();
    expect(screen.getByTestId("batch-selected-count")).toHaveTextContent("已选 1 个");
  });

  it("打开确认后再次变更筛选不能扩选或移动隐藏行", async () => {
    const { moves } = setup();
    renderPage(<CredentialsPage />);
    await selectVisible();
    fireEvent.change(screen.getByTestId("credential-search"), { target: { value: "匹配主号" } });
    expect(screen.getByTestId("bulk-move-group-save")).toHaveTextContent("确认调整 1 个账号");
    await userEvent.click(screen.getByTestId("bulk-move-group-save"));
    await screen.findByTestId("credentials-bulk-move-result");
    expect(moves.map((item) => item.id)).toEqual(["mi-a"]);
  });

  it("混渠道选择禁用按钮并提示先按渠道筛选，viewer无入口", async () => {
    const { moves } = setup();
    const view = renderPage(<CredentialsPage />);
    await screen.findByTestId("group-select-miora");
    await userEvent.click(screen.getByTestId("group-select-miora"));
    await userEvent.click(screen.getByTestId("group-select-codearts"));
    expect(screen.getByTestId("batch-move-groups")).toBeDisabled();
    expect(screen.getByTestId("batch-move-groups-hint")).toHaveTextContent("先按渠道筛选");
    fireEvent.click(screen.getByTestId("batch-move-groups"));
    expect(screen.queryByTestId("credential-bulk-move-groups-dialog")).not.toBeInTheDocument();
    expect(moves).toHaveLength(0);
    view.unmount();
    setup({ write: false });
    renderPage(<CredentialsPage />, { username: "viewer", role: "viewer" });
    await screen.findByTestId("group-toggle-miora");
    expect(screen.queryByTestId("batch-move-groups")).not.toBeInTheDocument();
    expect(screen.queryByTestId("group-select-miora")).not.toBeInTheDocument();
  });

  it("部分失败刷新groups和credentials，成功取消选择，失败保留可读明细且只失败重试", async () => {
    let reject = true;
    const { moves, fetch } = setup({ move: (id) => id === "mi-b" && reject
      ? jsonResponse({ error: { code: "failed", message: "渠道暂不可用" } }, 500) : jsonResponse({ ok: true }) });
    renderPage(<CredentialsPage />);
    await selectVisible();
    await userEvent.click(screen.getByTestId("bulk-move-group-save"));
    const result = await screen.findByTestId("credentials-bulk-move-result");
    expect(result).toHaveTextContent("成功 1，失败 1");
    expect(screen.getByTestId("bulk-move-failure")).toHaveTextContent("匹配备用：渠道暂不可用");
    expect(screen.getByTestId("select-mi-a")).not.toBeChecked();
    expect(screen.getByTestId("select-mi-b")).toBeChecked();
    await waitFor(() => {
      expect(fetch.mock.calls.filter(([url]) => String(url).startsWith("/api/credential-groups"))).toHaveLength(2);
      expect(fetch.mock.calls.filter(([url, init]) => String(url).startsWith("/api/credentials") && !init?.method)).toHaveLength(2);
    });
    reject = false;
    await userEvent.click(screen.getByTestId("bulk-move-group-save"));
    await waitFor(() => expect(screen.getByTestId("credentials-bulk-move-result")).toHaveTextContent("成功 1，失败 0"));
    expect(moves.map((item) => item.id)).toEqual(["mi-a", "mi-b", "mi-b"]);
    expect(screen.queryByTestId("credentials-batch-bar")).not.toBeInTheDocument();
  });

  it("批量清空仅选中行；原单条调整菜单仍使用单条原子move", async () => {
    const { moves, getGroups } = setup();
    renderPage(<CredentialsPage />);
    await selectVisible();
    await userEvent.click(screen.getByTestId("bulk-move-group-clear"));
    await userEvent.click(screen.getByTestId("bulk-move-group-save"));
    await screen.findByTestId("credentials-bulk-move-result");
    expect(moves.map((item) => item.body.group_id)).toEqual([null, null]);
    expect(getGroups()[0].credential_ids).toEqual(["mi-hidden"]);
    await userEvent.click(screen.getByRole("button", { name: "关闭" }));
    await userEvent.click(screen.getByTestId("actions-mi-a"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "调整分组" }));
    expect(screen.getByTestId("credential-move-groups-dialog")).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("move-group-g1"));
    await userEvent.click(screen.getByTestId("move-group-save"));
    await screen.findByTestId("credentials-notice");
    expect(moves[2]).toEqual({ id: "mi-a", body: { group_id: "g1", expected_group_ids: [] } });
  });

  it.each(["unmount", "identity", "returning-identity"])("%s stops pending queue and does not update another session", async (leave) => {
    const pending = deferred<Response>();
    const accounts = Array.from({ length: 8 }, (_, i) => makeCredential({ id: `mi-${i}`, provider: "miora", nickname: `账号${i}` }));
    const { moves, signals } = setup({ accounts, move: () => pending.promise });
    const client = makeClient();
    const tree = (username: string) => <QueryClientProvider client={client}><MemoryRouter><Routes>
      <Route element={<Layout session={fullSession({ username, is_admin: true })} />}>
        <Route path="*" element={<CredentialsPage />} />
      </Route>
    </Routes></MemoryRouter></QueryClientProvider>;
    const view = render(tree("alice"));
    await screen.findByTestId("group-select-miora");
    await userEvent.click(screen.getByTestId("group-select-miora"));
    await userEvent.click(screen.getByTestId("batch-move-groups"));
    await userEvent.click(screen.getByTestId("bulk-move-group-g2"));
    await userEvent.click(screen.getByTestId("bulk-move-group-save"));
    expect(moves).toHaveLength(4);
    if (leave === "unmount") view.unmount();
    else {
      view.rerender(tree("bob"));
      await screen.findByTestId("group-select-miora");
      if (leave === "returning-identity") {
        view.rerender(tree("alice"));
        await screen.findByTestId("group-select-miora");
      }
    }
    expect(signals).toHaveLength(4);
    expect(signals.every((signal) => signal.aborted)).toBe(true);
    await act(async () => pending.resolve(jsonResponse({ ok: true })));
    expect(moves).toHaveLength(4);
    expect(screen.queryByTestId("credentials-bulk-move-result")).not.toBeInTheDocument();
    expect(screen.queryByTestId("credential-bulk-move-groups-dialog")).not.toBeInTheDocument();
    expect(screen.queryByTestId("credentials-error")).not.toBeInTheDocument();
  });
});
