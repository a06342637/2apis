import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/api/client";
import * as groupsApi from "@/api/credentialGroups";
import type { Credential, CredentialGroup } from "@/api/types";
import { makeCredential } from "@/test-utils";
import { CredentialBulkMoveGroupsDialog } from "../CredentialBulkMoveGroupsDialog";

function credential(overrides: Record<string, unknown>) { return makeCredential(overrides) as Credential; }
const rows = ["a", "b", "c"].map((id) => credential({ id, nickname: `账号${id}`, provider: "miora" }));
const groups: CredentialGroup[] = [
  { id: "g1", provider: "miora", name: "第一组", credential_ids: ["a", "c", "hidden"], member_count: 3, created_at: 1, updated_at: 1 },
  { id: "g2", provider: "miora", name: "第二组", credential_ids: ["b", "c"], member_count: 2, created_at: 1, updated_at: 1 },
  { id: "foreign", provider: "codearts", name: "其他渠道组", credential_ids: [], member_count: 0, created_at: 1, updated_at: 1 },
];
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}
function mount(overrides: Partial<React.ComponentProps<typeof CredentialBulkMoveGroupsDialog>> = {}) {
  const props = { ids: ["a", "b", "c"], provider: "miora" as const, credentials: rows, groups,
    loading: false, onRetry: vi.fn(async () => groups), onCompleted: vi.fn(), onBusyChange: vi.fn(),
    isCurrent: () => true, onClose: vi.fn(), ...overrides };
  return { props, view: render(<CredentialBulkMoveGroupsDialog {...props} />) };
}
function save(target = "g2") {
  fireEvent.click(screen.getByTestId(target === "clear" ? "bulk-move-group-clear" : `bulk-move-group-${target}`));
  fireEvent.click(screen.getByTestId("bulk-move-group-save"));
}

describe("批量调整分组", () => {
  afterEach(() => { cleanup(); vi.restoreAllMocks(); });

  it("仅同渠道单选，每个账号携带独立旧成员列表，不改未选账号", async () => {
    const move = vi.spyOn(groupsApi, "moveCredentialToGroup").mockResolvedValue({ ok: true });
    const { props } = mount();
    expect(screen.queryByTestId("bulk-move-group-foreign")).not.toBeInTheDocument();
    expect(screen.getByTestId("bulk-move-group-save")).toBeDisabled();
    expect(screen.getByRole("dialog")).toHaveTextContent("API Key 将使用调整后的账号范围");
    save();
    await waitFor(() => expect(props.onCompleted).toHaveBeenCalledWith(["a", "b", "c"], 0));
    expect(move.mock.calls.map((args) => args.slice(0, 3))).toEqual([["a", "g2", ["g1"]], ["b", "g2", ["g2"]], ["c", "g2", ["g1", "g2"]]]);
    expect(move.mock.calls[0][3]).toBeInstanceOf(AbortSignal);
    expect(new Set(move.mock.calls.map((args) => args[3])).size).toBe(1);
    expect(screen.getByTestId("bulk-move-result")).toHaveTextContent("成功 3 / 3");
    expect(screen.getByTestId("bulk-move-group-save")).toBeDisabled();
    expect(vi.mocked(props.onBusyChange).mock.calls).toEqual([[true], [false]]);
    fireEvent.click(screen.getByRole("button", { name: "关闭" }));
    expect(props.onClose).toHaveBeenCalledOnce();
  });

  it("提交再次与可见选择求交，不纳入后来增加的账号", async () => {
    const move = vi.spyOn(groupsApi, "moveCredentialToGroup").mockResolvedValue({ ok: true });
    const { props, view } = mount();
    const added = credential({ id: "new", provider: "miora" });
    view.rerender(<CredentialBulkMoveGroupsDialog {...props} credentials={[rows[0], added]} />);
    expect(screen.getByTestId("bulk-move-group-save")).toHaveTextContent("确认调整 1 个账号");
    save();
    await waitFor(() => expect(move).toHaveBeenCalledExactlyOnceWith("a", "g2", ["g1"], expect.any(AbortSignal)));
  });

  it("全部消失或取消选择后禁止提交，混渠道也不能强行提交", async () => {
    const move = vi.spyOn(groupsApi, "moveCredentialToGroup").mockResolvedValue({ ok: true });
    const { props, view } = mount({ credentials: [] });
    save();
    expect(move).not.toHaveBeenCalled();
    fireEvent.submit(screen.getByTestId("bulk-move-group-save").closest("form")!);
    expect(screen.getByText(/当前没有仍可见且选中的待调整账号/)).toBeInTheDocument();
    view.rerender(<CredentialBulkMoveGroupsDialog {...props} credentials={[credential({ id: "a", provider: "codearts" })]} />);
    expect(screen.getByTestId("bulk-move-group-save")).toBeDisabled();
    fireEvent.submit(screen.getByTestId("bulk-move-group-save").closest("form")!);
    expect(move).not.toHaveBeenCalled();
    expect(screen.getAllByText(/不能跨渠道调整分组/).length).toBeGreaterThan(0);
  });

  it("移回未分组只移出选中账号，空分组列表也允许明确清空", async () => {
    const move = vi.spyOn(groupsApi, "moveCredentialToGroup").mockResolvedValue({ ok: true });
    const { props, view } = mount();
    save("clear");
    await waitFor(() => expect(props.onCompleted).toHaveBeenCalledOnce());
    expect(move.mock.calls.map((args) => args.slice(0, 3))).toEqual([["a", null, ["g1"]], ["b", null, ["g2"]], ["c", null, ["g1", "g2"]]]);
    view.unmount();
    move.mockClear();
    mount({ groups: [], credentials: [rows[0]], ids: ["a"] });
    save("clear");
    await waitFor(() => expect(move).toHaveBeenCalledExactlyOnceWith("a", null, [], expect.any(AbortSignal)));
  });

  it("部分成功逐条显示失败，只重试失败项且不扩选", async () => {
    const move = vi.spyOn(groupsApi, "moveCredentialToGroup").mockImplementation(async (id) => {
      if (id === "b") throw new ApiError(404, "not_found", "凭证不存在（可能已删除）");
      return { ok: true };
    });
    const { props } = mount();
    save();
    await waitFor(() => expect(props.onCompleted).toHaveBeenCalledWith(["a", "c"], 1));
    expect(screen.getByTestId("bulk-move-failure")).toHaveTextContent("账号b：凭证不存在");
    expect(screen.getByTestId("bulk-move-group-save")).toHaveTextContent("仅重试失败的 1 个账号");
    move.mockResolvedValue({ ok: true });
    fireEvent.click(screen.getByTestId("bulk-move-group-save"));
    await waitFor(() => expect(props.onCompleted).toHaveBeenCalledWith(["b"], 0));
    expect(move.mock.calls.map(([id]) => id)).toEqual(["a", "b", "c", "b"]);
    expect(screen.queryByTestId("bulk-move-failure")).not.toBeInTheDocument();
  });

  it("409保留失败，重新载入后用新成员快照仅重试冲突账号", async () => {
    const move = vi.spyOn(groupsApi, "moveCredentialToGroup").mockImplementation(async (id) => {
      if (id === "b") throw new ApiError(409, "conflict", "changed");
      return { ok: true };
    });
    const latest = groups.map((group) => ({ ...group, credential_ids: group.id === "g1" ? ["b"] : [] }));
    const retry = vi.fn(async () => latest);
    const { props } = mount({ onRetry: retry });
    save();
    await waitFor(() => expect(props.onCompleted).toHaveBeenCalledWith(["a", "c"], 1));
    expect(screen.getByTestId("bulk-move-group-save")).toBeDisabled();
    fireEvent.submit(screen.getByTestId("bulk-move-group-save").closest("form")!);
    expect(move).toHaveBeenCalledTimes(3);
    fireEvent.click(screen.getByRole("button", { name: "重新载入分组" }));
    await waitFor(() => expect(screen.getByTestId("bulk-move-group-save")).toBeEnabled());
    expect(retry).toHaveBeenCalledOnce();
    move.mockResolvedValue({ ok: true });
    fireEvent.click(screen.getByTestId("bulk-move-group-save"));
    await waitFor(() => expect(move).toHaveBeenLastCalledWith("b", "g2", ["g1"], expect.any(AbortSignal)));
  });

  it("重新载入失败不解锁冲突，目标消失必须重选", async () => {
    vi.spyOn(groupsApi, "moveCredentialToGroup").mockRejectedValue(new ApiError(409, "conflict", "changed"));
    const retry = vi.fn<() => Promise<CredentialGroup[] | undefined>>().mockResolvedValueOnce(undefined).mockResolvedValueOnce([groups[0]]);
    mount({ onRetry: retry });
    save();
    await screen.findByTestId("bulk-move-result");
    fireEvent.click(screen.getByRole("button", { name: "重新载入分组" }));
    await screen.findByText("重新载入分组失败，请稍后重试。");
    expect(screen.getByTestId("bulk-move-group-save")).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "重新载入分组" }));
    await waitFor(() => expect(screen.queryByTestId("bulk-move-group-g2")).not.toBeInTheDocument());
    expect(screen.getByTestId("bulk-move-group-save")).toBeDisabled();
    fireEvent.click(screen.getByTestId("bulk-move-group-g1"));
    expect(screen.getByTestId("bulk-move-group-save")).toBeEnabled();
  });

  it("成员列表不可读时不执行，载入失败提供局部重试", async () => {
    const move = vi.spyOn(groupsApi, "moveCredentialToGroup").mockResolvedValue({ ok: true });
    const { props, view } = mount({ groups: undefined });
    expect(screen.getByText("账号分组加载失败。")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重试分组列表" }));
    await screen.findByTestId("bulk-move-group-g2");
    expect(props.onRetry).toHaveBeenCalledOnce();
    view.unmount();
    mount({ groups: groups.map((group) => ({ ...group, credential_ids: undefined })) });
    save();
    expect(move).not.toHaveBeenCalled();
    expect(screen.getByText(/目标分组或组成员不可用/)).toBeInTheDocument();
  });

  it("同步锁防双击及重复submit，忙时不能关闭", async () => {
    const pending = deferred<{ ok: boolean }>();
    const move = vi.spyOn(groupsApi, "moveCredentialToGroup").mockReturnValue(pending.promise);
    const { props } = mount();
    save();
    fireEvent.submit(screen.getByTestId("bulk-move-group-save").closest("form")!);
    fireEvent.click(screen.getByRole("dialog").parentElement!);
    expect(props.onClose).not.toHaveBeenCalled();
    expect(move).toHaveBeenCalledTimes(3);
    expect(screen.getByTestId("bulk-move-group-save")).toBeDisabled();
    await act(async () => pending.resolve({ ok: true }));
    expect(props.onCompleted).toHaveBeenCalledOnce();
  });

  it("超过200个账号使用至多4个worker，不截断也不传批量200端点", async () => {
    let active = 0;
    let maximum = 0;
    const move = vi.spyOn(groupsApi, "moveCredentialToGroup").mockImplementation(async () => {
      maximum = Math.max(maximum, ++active);
      await Promise.resolve();
      active--;
      return { ok: true };
    });
    const many = Array.from({ length: 205 }, (_, i) => credential({ id: `many${i}`, provider: "miora" }));
    const { props } = mount({ credentials: many, ids: many.map((row) => row.id) });
    save();
    await waitFor(() => expect(props.onCompleted).toHaveBeenCalledOnce());
    expect(move).toHaveBeenCalledTimes(205);
    expect(maximum).toBe(4);
    expect(new Set(move.mock.calls.map(([id]) => id)).size).toBe(205);
    expect(screen.getByTestId("bulk-move-result")).toHaveTextContent("成功 205 / 205");
  });

  it.each(["unmount", "session"])("%s stops queued requests and ignores old results/UI callbacks", async (leave) => {
    const pending = deferred<{ ok: boolean }>();
    const move = vi.spyOn(groupsApi, "moveCredentialToGroup").mockReturnValue(pending.promise);
    const many = Array.from({ length: 8 }, (_, i) => credential({ id: `many${i}`, provider: "miora" }));
    const { props, view } = mount({ credentials: many, ids: many.map((row) => row.id) });
    save();
    expect(move).toHaveBeenCalledTimes(4);
    const signals = move.mock.calls.map((args) => args[3]!);
    expect(signals.every((signal) => !signal.aborted)).toBe(true);
    if (leave === "unmount") view.unmount();
    else view.rerender(<CredentialBulkMoveGroupsDialog {...props} isCurrent={() => false} />);
    expect(signals.every((signal) => signal.aborted)).toBe(true);
    await act(async () => pending.resolve({ ok: true }));
    expect(move).toHaveBeenCalledTimes(4);
    expect(props.onCompleted).not.toHaveBeenCalled();
    expect(vi.mocked(props.onBusyChange).mock.calls).toEqual([[true]]);
    expect(screen.queryByTestId("bulk-move-result")).not.toBeInTheDocument();
  });

  it("服务端没有确认ok也按失败汇报，重载完成后旧会话不更新UI", async () => {
    vi.spyOn(groupsApi, "moveCredentialToGroup").mockResolvedValue({ ok: false });
    const { props, view } = mount();
    save();
    await waitFor(() => expect(props.onCompleted).toHaveBeenCalledWith([], 3));
    expect(screen.getAllByTestId("bulk-move-failure")[0]).toHaveTextContent("服务端未确认调整成功");
    view.unmount();
    const pending = deferred<CredentialGroup[] | undefined>();
    const loading = mount({ groups: undefined, onRetry: () => pending.promise });
    fireEvent.click(screen.getByRole("button", { name: "重试分组列表" }));
    loading.view.unmount();
    await act(async () => pending.resolve(groups));
    expect(vi.mocked(loading.props.onBusyChange).mock.calls).toEqual([[true]]);
  });
});
