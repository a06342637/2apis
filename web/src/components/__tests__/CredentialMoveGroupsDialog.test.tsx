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

  it("仅展示同渠道分组，并将凭证从原分组调整到目标分组", async () => {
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

    // 取消 C 分组、勾选 D 分组并保存
    fireEvent.click(screen.getByTestId("move-group-grp_c"));
    fireEvent.click(screen.getByTestId("move-group-grp_d"));
    fireEvent.click(screen.getByTestId("move-group-save"));

    await waitFor(() => expect(onSaved).toHaveBeenCalledWith("已调整分组：D分组-CodeArts"));
    expect(calls).toEqual([
      {
        url: "/api/credential-groups/grp_c",
        method: "PUT",
        body: { credential_ids: ["cred_ca_2"], expected_updated_at: 10 },
      },
      {
        url: "/api/credential-groups/grp_d",
        method: "PUT",
        body: { credential_ids: ["cred_ca_3", "cred_ca_1"], expected_updated_at: 20 },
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
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
