import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Credential, CredentialGroup } from "../../api/types";
import { jsonResponse } from "../../test-utils";
import { CredentialMoveGroupsDialog } from "../CredentialMoveGroupsDialog";

const CRED = {
  id: "cred_ca_1",
  provider: "codearts",
  nickname: "trrpzayqgyvn@outlook.com",
  enabled: 1,
  disabled: 0,
  tags: [],
} as unknown as Credential;

const GROUPS: CredentialGroup[] = [
  {
    id: "grp_c",
    provider: "codearts",
    name: "C分组-CodeArts",
    created_at: 1,
    updated_at: 10,
    credential_ids: ["cred_ca_1", "cred_ca_2"],
    member_count: 2,
  },
  {
    id: "grp_d",
    provider: "codearts",
    name: "D分组-CodeArts",
    created_at: 1,
    updated_at: 20,
    credential_ids: ["cred_ca_3"],
    member_count: 1,
  },
  {
    id: "grp_miora",
    provider: "miora",
    name: "B-Miora",
    created_at: 1,
    updated_at: 30,
    credential_ids: [],
    member_count: 0,
  },
];

describe("CredentialMoveGroupsDialog", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("仅展示同渠道分组，并将凭证从原分组调整到目标分组（单选）", async () => {
    const calls: { url: string; method?: string; body: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        calls.push({
          url: String(input),
          method: init?.method,
          body: init?.body ? JSON.parse(String(init.body)) : null,
        });
        return jsonResponse({ ok: true });
      }),
    );
    const onSaved = vi.fn();
    render(
      <CredentialMoveGroupsDialog
        credential={CRED}
        groups={GROUPS}
        loading={false}
        onRetry={vi.fn(async () => GROUPS)}
        onSaved={onSaved}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByTestId("move-group-grp_c")).toBeInTheDocument();
    expect(screen.getByTestId("move-group-grp_d")).toBeInTheDocument();
    expect(screen.queryByTestId("move-group-grp_miora")).not.toBeInTheDocument();

    expect(screen.getByTestId("move-group-grp_c")).toBeChecked();
    fireEvent.click(screen.getByTestId("move-group-grp_d"));
    expect(screen.getByTestId("move-group-grp_c")).not.toBeChecked();
    expect(screen.getByTestId("move-group-grp_d")).toBeChecked();
    expect(screen.getAllByRole("radio", { checked: true })).toHaveLength(1);
    fireEvent.click(screen.getByTestId("move-group-save"));

    await waitFor(() => expect(onSaved).toHaveBeenCalledWith("已调整分组：D分组-CodeArts"));
    expect(calls).toEqual([
      {
        url: "/api/credentials/cred_ca_1/group",
        method: "PUT",
        body: { group_id: "grp_d", expected_group_ids: ["grp_c"] },
      },
    ]);
  });

  it("支持一键移出全部分组并回到未分组", async () => {
    const fetchMock = vi.fn(async () => jsonResponse({ ok: true }));
    vi.stubGlobal("fetch", fetchMock);
    const onSaved = vi.fn();
    render(
      <CredentialMoveGroupsDialog
        credential={CRED}
        groups={GROUPS}
        loading={false}
        onRetry={vi.fn(async () => GROUPS)}
        onSaved={onSaved}
        onClose={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByTestId("move-group-clear"));
    fireEvent.click(screen.getByTestId("move-group-save"));

    await waitFor(() =>
      expect(onSaved).toHaveBeenCalledWith("已将该凭证移出全部分组（回到未分组）。"),
    );
    expect(fetchMock).toHaveBeenCalledExactlyOnceWith(
      "/api/credentials/cred_ca_1/group",
      expect.objectContaining({ body: JSON.stringify({ group_id: null, expected_group_ids: ["grp_c"] }) }),
    );
  });

  it("历史多组账号不默认选择；选定其中一组后一次保存", async () => {
    const legacy = GROUPS.map((group) => group.id === "grp_d"
      ? { ...group, credential_ids: ["cred_ca_3", CRED.id] }
      : group);
    const fetchMock = vi.fn(async () => jsonResponse({ ok: true }));
    vi.stubGlobal("fetch", fetchMock);
    const onSaved = vi.fn();
    render(<CredentialMoveGroupsDialog credential={CRED} groups={legacy} loading={false}
      onRetry={vi.fn()} onClose={vi.fn()} onSaved={onSaved} />);
    expect(screen.getByText(/此账号原在多个分组/)).toBeInTheDocument();
    expect(screen.queryAllByRole("radio", { checked: true })).toHaveLength(0);
    expect(screen.getByTestId("move-group-save")).toBeDisabled();
    expect(fetchMock).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("move-group-grp_c"));
    expect(screen.getAllByRole("radio", { checked: true })).toHaveLength(1);
    fireEvent.click(screen.getByTestId("move-group-save"));
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    expect(fetchMock).toHaveBeenCalledExactlyOnceWith(
      "/api/credentials/cred_ca_1/group",
      expect.objectContaining({ body: JSON.stringify({ group_id: "grp_c", expected_group_ids: ["grp_c", "grp_d"] }) }),
    );
  });

  it("有并发调整时保留草稿，显式重载后才可按最新分组保存", async () => {
    const latest = GROUPS.map((group) => group.id === "grp_c"
      ? { ...group, credential_ids: ["cred_ca_2"] }
      : group);
    const fetchMock = vi.fn().mockResolvedValueOnce(jsonResponse({ detail: "conflict" }, 409))
      .mockResolvedValueOnce(jsonResponse({ ok: true }));
    vi.stubGlobal("fetch", fetchMock);
    const onRetry = vi.fn(async () => latest);
    const onSaved = vi.fn();
    render(<CredentialMoveGroupsDialog credential={CRED} groups={GROUPS} loading={false}
      onRetry={onRetry} onClose={vi.fn()} onSaved={onSaved} />);
    fireEvent.click(screen.getByTestId("move-group-grp_d"));
    fireEvent.click(screen.getByTestId("move-group-save"));
    expect(await screen.findByRole("alert")).toHaveTextContent("分组刚被其他操作修改");
    expect(screen.getByTestId("move-group-grp_d")).toBeChecked();
    expect(screen.getByTestId("move-group-save")).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "重新载入分组" }));
    await waitFor(() => expect(screen.getByTestId("move-group-clear")).toBeChecked());
    fireEvent.click(screen.getByTestId("move-group-grp_d"));
    fireEvent.click(screen.getByTestId("move-group-save"));
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
    expect(fetchMock.mock.calls[1][1].body).toBe(JSON.stringify({ group_id: "grp_d", expected_group_ids: [] }));
  });
});
