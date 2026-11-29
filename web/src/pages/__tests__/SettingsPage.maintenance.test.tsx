import { act, fireEvent, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { MaintenanceQueueStatus, SettingsResponse } from "@/api/types";
import { jsonResponse, mockFetch, renderPage, userEvent } from "@/test-utils";
import { body, tasksBody } from "@/test-utils/settings";
import { SettingsPage } from "../SettingsPage";

const limits = [
  ["maintenance_concurrency", "全局并发", 2, 3],
  ["maintenance_per_channel", "单渠道并发", 1, 4],
  ["maintenance_backlog", "等待容量", 1024, 256],
] as const;

function maintenanceSettings(): SettingsResponse {
  const settings: SettingsResponse = body();
  settings.groups.push({ value: "maintenance_queue", label: "队列设置" });
  for (const [key, label, value] of limits) {
    settings.settings.push({ key, env_name: key.toUpperCase(), label, description: "",
      kind: "int", value, default: value, overridden: false, task: null,
      group: "maintenance_queue", section: null });
  }
  return settings;
}

function queueStatus(overrides: Partial<MaintenanceQueueStatus> = {}): MaintenanceQueueStatus {
  return { waiting: 0, running: 0, capacity: 1024, concurrency: 2, per_channel: 1,
    pending_probes: 0, released: 0, rejected: 0, cancelled: 0, by_kind: {}, ...overrides };
}

it("在运维与数据后显示队列状态，保存三个上限并显示生效值", async () => {
  const settings = maintenanceSettings();
  const status = queueStatus({ waiting: 498, running: 2, pending_probes: 20,
    by_kind: { refresh: { waiting: 498, running: 2 } } });
  const values = Object.fromEntries(limits.map(([key, , , value]) => [key, value]));
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "PUT") {
      expect(String(input)).toBe("/api/settings");
      expect(JSON.parse(String(init.body))).toEqual({ values });
      for (const setting of settings.settings) {
        if (setting.group !== "maintenance_queue") continue;
        setting.value = values[setting.key];
        setting.overridden = true;
      }
      Object.assign(status, { concurrency: 3, per_channel: 4, capacity: 256 });
    }
    if (String(input) === "/api/tasks") return jsonResponse({ ...tasksBody(), maintenance_queue: status });
    return jsonResponse(String(input) === "/api/settings" ? settings : {});
  });
  vi.stubGlobal("fetch", fetch);
  try {
    renderPage(<SettingsPage />);
    const tab = await screen.findByRole("tab", { name: "队列设置" });
    expect(screen.getByRole("tab", { name: "运维与数据" }).nextElementSibling).toBe(tab);
    await userEvent.click(tab);
    const panel = within(screen.getByTestId("maintenance-queue-panel"));
    expect(panel.getByText("498 / 1024")).toBeVisible();
    expect(panel.getByText("20 / 1024")).toBeVisible();
    expect(panel.getByText("Token 预刷新")).toBeVisible();
    for (const [, label, , value] of limits) {
      fireEvent.change(panel.getByRole("textbox", { name: `${label} 生效值` }), { target: { value: String(value) } });
    }
    await userEvent.click(screen.getByTestId("save-settings"));
    await panel.findByText("2 / 3");
    expect(panel.getByText("498 / 256")).toBeVisible();
    expect(panel.getByText("20 / 256")).toBeVisible();
    expect(panel.getByText("单渠道并发上限").nextElementSibling).toHaveTextContent(/^3$/);
    expect(panel.getByRole("textbox", { name: "单渠道并发 生效值" })).toHaveValue("4");
    expect(screen.getByTestId("dirty-count")).toHaveTextContent("无改动");
  } finally {
    vi.unstubAllGlobals();
  }
});

it("即时探测待办未清空时不显示空态，轮询更新状态但保留未保存的上限", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const status = queueStatus({ pending_probes: 5 });
  const tasks = { ...tasksBody(), maintenance_queue: status };
  mockFetch({ "/api/tasks": tasks, "/api/settings": maintenanceSettings() });
  const view = renderPage(<SettingsPage />);
  try {
    const tab = await screen.findByRole("tab", { name: "队列设置" });
    fireEvent.click(tab);
    const panel = within(screen.getByTestId("maintenance-queue-panel"));
    expect(panel.queryByText("暂无排队或执行中的任务。")).not.toBeInTheDocument();
    expect(panel.getByText("5 / 1024")).toBeVisible();
    const input = panel.getByRole("textbox", { name: "全局并发 生效值" });
    fireEvent.change(input, { target: { value: "3" } });

    status.pending_probes = 0;
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(await panel.findByText("暂无排队或执行中的任务。")).toBeVisible();
    expect(input).toHaveValue("3");
    expect(panel.getByText("0 / 2")).toBeVisible();
    expect(screen.getByTestId("dirty-count")).toHaveTextContent("1 项待保存");
  } finally {
    view.unmount();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});

it("状态轮询失败时标记旧快照，恢复后更新数据并移除提示", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const status = queueStatus({ pending_probes: 5 });
  const tasks = { ...tasksBody(), maintenance_queue: status };
  let fail = false;
  mockFetch({
    "/api/settings": maintenanceSettings(),
    "/api/tasks": () => fail ? jsonResponse({ error: { message: "暂时不可用" } }, 503) : jsonResponse(tasks),
  });
  const view = renderPage(<SettingsPage />);
  try {
    fireEvent.click(await screen.findByRole("tab", { name: "队列设置" }));
    const panel = within(screen.getByTestId("maintenance-queue-panel"));
    expect(panel.getByText("5 / 1024")).toBeVisible();
    expect(panel.queryByRole("status")).not.toBeInTheDocument();

    fail = true;
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(await panel.findByRole("status")).toHaveTextContent("队列状态刷新失败，当前显示上次成功获取的快照");
    expect(panel.getByText("5 / 1024")).toBeVisible();
    expect(panel.getByRole("textbox", { name: "全局并发 生效值" })).toBeEnabled();

    fail = false;
    status.pending_probes = 8;
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(await panel.findByText("8 / 1024")).toBeVisible();
    expect(panel.queryByRole("status")).not.toBeInTheDocument();
  } finally {
    view.unmount();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});
