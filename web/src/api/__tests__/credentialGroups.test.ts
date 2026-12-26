import { afterEach, describe, expect, it, vi } from "vitest";
import { jsonResponse } from "@/test-utils";
import * as client from "../client";
import { createCredentialGroup, deleteCredentialGroup, listCredentialGroups, moveCredentialToGroup, updateCredentialGroup } from "../credentialGroups";

describe("credentialGroups API contract", () => {
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it("读取遵守服务端readonly成员裁剪，不生成或猜测成员", async () => {
    const body = { groups: [{ id: "g", provider: "miora", name: "Name", member_count: 2 }], is_operator: false };
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse(body)));
    expect(await listCredentialGroups()).toEqual(body);
    expect(fetch).toHaveBeenCalledWith("/api/credential-groups", expect.objectContaining({ credentials: "same-origin" }));
  });

  it("坏列表不能悄悄当成零分组", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({})));
    await expect(listCredentialGroups()).rejects.toMatchObject({ code: "invalid_response" });
  });

  it("create/rename/delete使用稳定id和CSRF自定义头，PUT不改provider", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({ ok: true })));
    await createCredentialGroup({ provider: "miora", name: "new", credential_ids: ["a"] });
    await updateCredentialGroup("id/name?", { name: "renamed", credential_ids: [], expected_updated_at: 42 });
    await deleteCredentialGroup("id/name?");
    const calls = vi.mocked(fetch).mock.calls;
    expect(calls[0][0]).toBe("/api/credential-groups");
    expect(calls[1][0]).toBe("/api/credential-groups/id%2Fname%3F");
    expect(calls[2][0]).toBe(calls[1][0]);
    expect(JSON.parse(String(calls[1][1]?.body))).toEqual({ name: "renamed", credential_ids: [], expected_updated_at: 42 });
    for (const [, init] of calls) expect(init).toMatchObject({
      credentials: "same-origin", headers: { "X-Requested-With": "XMLHttpRequest" },
    });
    expect(calls[2][1]?.method).toBe("DELETE");
  });

  it("move透传可选signal，单条旧调用不增加signal属性", async () => {
    const request = vi.spyOn(client, "request").mockResolvedValue({ ok: true });
    const controller = new AbortController();
    await moveCredentialToGroup("id/name?", "g2", ["g1"], controller.signal);
    expect(request).toHaveBeenLastCalledWith("/api/credentials/id%2Fname%3F/group", {
      method: "PUT", body: JSON.stringify({ group_id: "g2", expected_group_ids: ["g1"] }), signal: controller.signal,
    });
    await moveCredentialToGroup("single", null, []);
    expect(request).toHaveBeenLastCalledWith("/api/credentials/single/group", {
      method: "PUT", body: JSON.stringify({ group_id: null, expected_group_ids: [] }),
    });
    expect(request.mock.calls[1][1]).not.toHaveProperty("signal");
  });

  it("move取消会立即中止native fetch的合成signal", async () => {
    let signal!: AbortSignal;
    vi.stubGlobal("fetch", vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
      signal = init!.signal!;
      return new Promise<Response>((_resolve, reject) => {
        signal.addEventListener("abort", () => reject(new DOMException("已取消", "AbortError")), { once: true });
      });
    }));
    const controller = new AbortController();
    const pending = moveCredentialToGroup("a", "g2", ["g1"], controller.signal);
    const rejected = expect(pending).rejects.toMatchObject({ name: "AbortError" });
    expect(signal.aborted).toBe(false);
    controller.abort();
    expect(signal.aborted).toBe(true);
    await rejected;
    expect(fetch).toHaveBeenCalledOnce();
  });

  it("已取消的move不进入request，不发起新的PUT", async () => {
    const request = vi.spyOn(client, "request").mockResolvedValue({ ok: true });
    const controller = new AbortController();
    controller.abort();
    await expect(moveCredentialToGroup("a", "g2", [], controller.signal)).rejects.toMatchObject({ name: "AbortError" });
    expect(request).not.toHaveBeenCalled();
  });

  it("模拟request等待CSRF/renew预处理后取消，signal阻止后续mutating fetch", async () => {
    let resume!: () => void;
    const preflight = new Promise<void>((resolve) => { resume = resolve; });
    const fetch = vi.fn(async () => jsonResponse({ ok: true }));
    vi.stubGlobal("fetch", fetch);
    // Current request goes directly to fetch; this wrapper models a future async CSRF/renew preflight.
    vi.spyOn(client, "request").mockImplementation(async <T,>(path: string, init: RequestInit = {}): Promise<T> => {
      await preflight;
      if (init.signal?.aborted) throw new DOMException("已取消", "AbortError");
      return await (await globalThis.fetch(path, init)).json() as T;
    });
    const controller = new AbortController();
    const pending = moveCredentialToGroup("a", "g2", ["g1"], controller.signal);
    const rejected = expect(pending).rejects.toMatchObject({ name: "AbortError" });
    controller.abort();
    resume();
    await rejected;
    expect(fetch).not.toHaveBeenCalled();
  });

  it("409乐观锁错误保留可识别状态，不自动重试写入", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({ error: { code: "conflict", message: "changed" } }, 409)));
    await expect(updateCredentialGroup("id", { name: "Name", expected_updated_at: 1 }))
      .rejects.toMatchObject({ status: 409, code: "conflict" });
    expect(fetch).toHaveBeenCalledOnce();
  });
});
