/**
 * 懒加载 chunk 失效后的自动恢复（COD-88）。
 *
 * 路由页面都是 `lazy()`，发版后旧 chunk 的 hash 路径 404 时 Vite 会派发
 * `vite:preloadError`，这里接住并按 sessionStorage 单次限流整页刷新一次。
 */

export const CHUNK_RELOAD_FLAG = "coding2api:chunk-preload-reloaded";

function alreadyReloaded(): boolean {
  try {
    return window.sessionStorage.getItem(CHUNK_RELOAD_FLAG) === "1";
  } catch {
    return true;
  }
}

function markReloaded(): void {
  try {
    window.sessionStorage.setItem(CHUNK_RELOAD_FLAG, "1");
  } catch {
    // 存不下标记时跳过，避免死循环
  }
}

export function installChunkLoadRecovery(
  target: EventTarget = window,
  reload: () => void = () => window.location.reload(),
): void {
  target.addEventListener("vite:preloadError", () => {
    if (alreadyReloaded()) return;
    markReloaded();
    reload();
  });
}
