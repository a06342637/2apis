import { beforeEach, describe, expect, it, vi } from "vitest";
import { CHUNK_RELOAD_FLAG, installChunkLoadRecovery } from "../chunkReload";

describe("installChunkLoadRecovery", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
  });

  it("首次收到 vite:preloadError 时写标记并刷新，第二次不再死循环刷新", () => {
    const target = new EventTarget();
    const reload = vi.fn();
    installChunkLoadRecovery(target, reload);

    target.dispatchEvent(new Event("vite:preloadError"));
    expect(reload).toHaveBeenCalledTimes(1);
    expect(window.sessionStorage.getItem(CHUNK_RELOAD_FLAG)).toBe("1");

    target.dispatchEvent(new Event("vite:preloadError"));
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("sessionStorage 读取抛错时视为已刷新，拒绝盲刷", () => {
    const target = new EventTarget();
    const reload = vi.fn();
    const getSpy = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });
    try {
      installChunkLoadRecovery(target, reload);
      target.dispatchEvent(new Event("vite:preloadError"));
      expect(reload).not.toHaveBeenCalled();
    } finally {
      getSpy.mockRestore();
    }
  });

  it("sessionStorage 写入抛错时仍完成本次刷新", () => {
    const target = new EventTarget();
    const reload = vi.fn();
    const setSpy = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota exceeded");
    });
    try {
      installChunkLoadRecovery(target, reload);
      target.dispatchEvent(new Event("vite:preloadError"));
      expect(reload).toHaveBeenCalledTimes(1);
    } finally {
      setSpy.mockRestore();
    }
  });
});
