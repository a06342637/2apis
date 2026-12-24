import { screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { StatsPage } from "../StatsPage";
import { mockFetch, MockEventSource, renderPage, settle, userEvent } from "@/test-utils";
import {
  ADMIN,
  CREDENTIALS,
  EVENTS_EMPTY,
  EVENTS_PAGE1,
  MODEL_TIMELINE,
  MODELS,
  OVERVIEW,
  PROVIDERS,
  USERS,
} from "@/test-utils/stats";

const FILTER_OPTIONS = {
  providers: ["codearts", "miora", "raccoon"],
  models: ["deepseek-v4.1-flash", "deepseek-v4.1-flash-1214"],
  error_types: ["rate_limit", "upstream_first_event_timeout"],
  api_keys: [
    { id: "key_miora", name: "CC-Miora", preview: "sk-…9PdQ" },
    { id: "key_raccoon", name: "小浣熊", preview: "sk-…sMH4" },
  ],
  groups: [
    { id: "grp_miora", name: "C-Miora" },
    { id: "grp_raccoon", name: "小浣熊1" },
  ],
};

const FILTERED_EVENTS = {
  ...EVENTS_PAGE1,
  summary: {
    requests: 12,
    ok_count: 10,
    failed_count: 2,
    success_rate: 0.8333,
    input_tokens: 50000,
    output_tokens: 1200,
    cached_tokens: 45000,
    cost_cny: 0.1234,
    avg_latency_ms: 4200,
    avg_ttfb_ms: 1100,
  },
};

function statsRoutes(events: unknown = FILTERED_EVENTS) {
  return {
    "/api/stats/overview": OVERVIEW,
    "/api/stats/by-provider": PROVIDERS,
    "/api/stats/by-model": MODELS,
    "/api/stats/by-user": USERS,
    "/api/stats/by-credential": CREDENTIALS,
    "/api/stats/model-timeline": MODEL_TIMELINE,
    "/api/stats/filter-options": FILTER_OPTIONS,
    "/api/stats/events": events,
  };
}

describe("StatsPage 请求明细表头上方专业筛选栏", () => {
  beforeEach(() => {
    MockEventSource.reset();
  });

  it("支持按渠道、API Key、分组、状态（正常/错误）与错误类型组合筛选并同步实时流", async () => {
    const fetchSpy = mockFetch(statsRoutes());
    renderPage(<StatsPage />, ADMIN);
    await settle();

    // 筛选栏位于明细面板内，展示状态分段 + 渠道/Key/分组/模型/错误类型下拉
    expect(screen.getByTestId("events-filter-bar")).toBeInTheDocument();

    await userEvent.selectOptions(screen.getByTestId("events-filter-provider"), "miora");
    await userEvent.selectOptions(screen.getByTestId("events-filter-key"), "key_miora");
    await userEvent.selectOptions(screen.getByTestId("events-filter-group"), "grp_miora");
    await userEvent.click(screen.getByTestId("events-filter-status-err"));
    await userEvent.selectOptions(screen.getByTestId("events-filter-error-type"), "rate_limit");

    await waitFor(() => {
      const urls = fetchSpy.mock.calls.map(([url]) => String(url));
      expect(urls.some((url) =>
        url.includes("/api/stats/events")
        && url.includes("provider=miora")
        && url.includes("api_key_id=key_miora")
        && url.includes("group_id=grp_miora")
        && url.includes("ok=0")
        && url.includes("error_type=rate_limit"),
      )).toBe(true);
    });

    // 命中汇总条展示筛选范围内的总量/成功率/Token/耗时
    const summary = screen.getByTestId("events-filtered-summary");
    expect(summary).toHaveTextContent("命中 12 条");
    expect(summary).toHaveTextContent("83.3%");

    // 开启实时流时同样带上组合筛选条件
    await userEvent.click(screen.getByTestId("events-live-toggle"));
    const liveUrl = MockEventSource.last().url;
    expect(liveUrl).toContain("provider=miora");
    expect(liveUrl).toContain("api_key_id=key_miora");
    expect(liveUrl).toContain("group_id=grp_miora");
    expect(liveUrl).toContain("ok=0");
    expect(liveUrl).toContain("error_type=rate_limit");

    // 切到「正常」自动清掉 error_type 且带上 ok=1
    await userEvent.click(screen.getByTestId("events-filter-status-ok"));
    await waitFor(() => {
      const last = fetchSpy.mock.calls.map(([url]) => String(url))
        .filter((url) => url.includes("/api/stats/events")).at(-1)!;
      expect(last).toContain("ok=1");
      expect(last).not.toContain("error_type=");
    });

    // 一键重置恢复全部
    await userEvent.click(screen.getByTestId("events-filter-reset"));
    await waitFor(() => {
      expect(screen.queryByTestId("drill-filters")).not.toBeInTheDocument();
    });
  });

  it("筛选无命中时展示空态并提供重置按钮", async () => {
    mockFetch(statsRoutes({ ...EVENTS_EMPTY, summary: { ...FILTERED_EVENTS.summary, requests: 0, ok_count: 0, failed_count: 0, success_rate: null } }));
    renderPage(<StatsPage />, ADMIN);
    await settle();

    await userEvent.selectOptions(screen.getByTestId("events-filter-provider"), "raccoon");
    await waitFor(() => {
      expect(screen.getByTestId("no-events")).toHaveTextContent("当前筛选条件下没有匹配的请求明细");
    });

    const resetBtn = screen.getByTestId("events-filter-reset");
    await userEvent.click(resetBtn);
    await waitFor(() => {
      expect(screen.getByTestId("no-events")).toHaveTextContent("该范围内没有请求明细");
    });
  });
});
