import { screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LogsPage, filterLines, formatLogTime } from "../LogsPage";
import { MockEventSource, mockFetch, jsonResponse, renderPage, settle, userEvent } from "@/test-utils";
import type { LogLine } from "@/api/logs";

function line(overrides: Partial<LogLine> = {}): LogLine {
  return {
    seq: 1,
    ts: 1_700_000_000.5,
    level: "INFO",
    logger: "src.api.chat",
    message: "请求完成",
    ...overrides,
  };
}

const SNAPSHOT = {
  capacity: 500,
  limit: 500,
  lines: [
    line({ seq: 1, message: "启动预热完成" }),
    line({ seq: 2, level: "WARNING", logger: "src.provider.trae", message: "上游 500" }),
  ],
};

describe("LogsPage 纯函数", () => {
  it("按级别与关键字过滤（消息或 logger 命中）", () => {
    const lines = [
      line({ seq: 1, level: "INFO", message: "普通行", logger: "src.a" }),
      line({ seq: 2, level: "ERROR", message: "炸了", logger: "src.b" }),
    ];
    expect(filterLines(lines, new Set(["INFO"]), "").map((item) => item.seq)).toEqual([1]);
    expect(filterLines(lines, new Set(["INFO", "ERROR"]), "炸").map((item) => item.seq))
      .toEqual([2]);
    // 关键字也匹配 logger 名；大小写不敏感、两端空白忽略
    expect(filterLines(lines, new Set(["INFO", "ERROR"]), "  SRC.A ").map((item) => item.seq))
      .toEqual([1]);
  });

  it("按 request_id 过滤整条请求链路（支持页面上的 # 前缀）", () => {
    const lines = [
      line({ seq: 1, message: "换号 cred_a", request_id: "ab12cd34ef" }),
      line({ seq: 2, message: "换号 cred_b", request_id: "ab12cd34ef" }),
      line({ seq: 3, message: "另一条请求", request_id: "ff00ff00ff" }),
      line({ seq: 4, message: "后台任务（无请求上下文）" }),
    ];
    expect(filterLines(lines, new Set(["INFO"]), "ab12cd34").map((item) => item.seq))
      .toEqual([1, 2]);
    expect(filterLines(lines, new Set(["INFO"]), "#AB12CD34").map((item) => item.seq))
      .toEqual([1, 2]);
  });

  it("时间戳格式化到毫秒，非法值给破折号", () => {
    expect(formatLogTime(0)).toMatch(/^\d{2}:\d{2}:\d{2}\.\d{3}$/);
    expect(formatLogTime(Number.NaN)).toBe("—");
  });
});

describe("LogsPage", () => {
  beforeEach(() => {
    MockEventSource.reset();
  });

  it("首次加载拉快照并建 SSE，实时行追加", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();

    expect(screen.getByTestId("logs-list")).toHaveTextContent("启动预热完成");
    expect(screen.getAllByTestId("log-row")).toHaveLength(2);

    const source = MockEventSource.last();
    expect(source.url).toContain("/api/logs/stream");
    source.emit(line({ seq: 3, message: "新的一条" }));
    await waitFor(() => {
      expect(screen.getAllByTestId("log-row")).toHaveLength(3);
    });
    // 最新在上渲染（seq 大的在顶部）
    expect(screen.getAllByTestId("log-row")[0]).toHaveTextContent("新的一条");
  });

  it("备份分类查询历史并保留同序号的实时行，过滤其他类别", async () => {
    const historic = line({ seq: 1, logger: "src.remote_backup.service", message: "远端备份开始" });
    const spy = mockFetch({ "/api/logs": { capacity: 500, limit: 500, lines: [historic] } });
    renderPage(<LogsPage />, { username: "root", is_admin: true }, "/logs?category=backup");
    await screen.findByText("远端备份开始");
    expect(spy.mock.calls.some(([url]) => String(url).includes("category=backup"))).toBe(true);
    const source = MockEventSource.last();
    source.emit(historic);
    source.emit(line({ seq: 1, ts: historic.ts + 1, logger: "src.remote_backup.service", message: "远端备份已上传" }));
    source.emit(line({ seq: 2, message: "普通请求" }));
    await screen.findByText("远端备份已上传");
    expect(screen.getAllByTestId("log-row")).toHaveLength(2);
    expect(screen.queryByText("普通请求")).not.toBeInTheDocument();
  });

  it("账号维护队列分类不混入其他实时日志", async () => {
    const historical = line({ seq: 1, logger: "src.tasks.maintenance", message: "维护任务排队" });
    const spy = mockFetch({ "/api/logs": { ...SNAPSHOT, lines: [historical] } });
    renderPage(<LogsPage />, { username: "root", is_admin: true }, "/logs?category=maintenance-queue");
    await screen.findByText("维护任务排队");
    expect(spy.mock.calls.some(([url]) => String(url).includes("category=maintenance-queue"))).toBe(true);
    expect(screen.getByRole("combobox", { name: "日志分类" })).toHaveValue("maintenance-queue");
    const source = MockEventSource.last();
    source.emit(line({ seq: 2, logger: "src.tasks.refresh", message: "其他任务日志" }));
    source.emit(line({ seq: 3, logger: "src.tasks.maintenance", message: "维护队列已清空" }));
    await screen.findByText("维护队列已清空");
    expect(screen.queryByText("其他任务日志")).not.toBeInTheDocument();
  });

  it("重复 seq 去重，坏帧丢弃但连接继续", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const source = MockEventSource.last();
    source.emit(SNAPSHOT.lines[0]);          // 与快照重复
    source.emitRaw("{ half json");
    source.emit({ message: "没有 seq" });     // 形状不对
    source.emit(line({ seq: 4, message: "有效行" }));
    await waitFor(() => {
      expect(screen.getAllByTestId("log-row")).toHaveLength(3);
    });
    expect(screen.getByTestId("logs-list")).toHaveTextContent("有效行");
  });

  it("级别筛选与关键字过滤都在客户端完成（不再请求接口）", async () => {
    const spy = mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const callsBefore = spy.mock.calls.length;

    await userEvent.click(screen.getByTestId("logs-level-INFO"));
    expect(screen.getAllByTestId("log-row")).toHaveLength(1);
    expect(screen.getByTestId("logs-list")).toHaveTextContent("上游 500");

    await userEvent.type(screen.getByTestId("logs-keyword"), "不存在");
    expect(screen.getByTestId("logs-empty")).toHaveTextContent("没有符合筛选条件的行");

    // 筛选只改本地状态：除首次快照外没有新请求
    expect(spy.mock.calls.length).toBe(callsBefore);
  });

  it("暂停断开连接，继续后重连并回读快照", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const first = MockEventSource.last();
    expect(screen.getByTestId("logs-status")).toHaveTextContent("实时");

    await userEvent.click(screen.getByTestId("logs-pause"));
    expect(first.closed).toBe(true);
    expect(screen.getByTestId("logs-status")).toHaveTextContent("已暂停");

    await userEvent.click(screen.getByTestId("logs-pause"));
    await waitFor(() => {
      expect(MockEventSource.instances.length).toBeGreaterThan(1);
    });
    expect(screen.getByTestId("logs-status")).toHaveTextContent("实时");
  });

  it("清空后显示空态，新行照常追加", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();

    await userEvent.click(screen.getByTestId("logs-clear"));
    expect(screen.getByTestId("logs-empty")).toHaveTextContent("还没有日志");

    MockEventSource.last().emit(line({ seq: 9, message: "清空后的新行" }));
    await waitFor(() => {
      expect(screen.getByTestId("logs-list")).toHaveTextContent("清空后的新行");
    });
  });

  it("断线（浏览器放弃重连）时给出明确提示", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    MockEventSource.last().fail(MockEventSource.CLOSED);
    await waitFor(() => {
      expect(screen.getByTestId("logs-status")).toHaveTextContent("实时连接已断开");
    });
  });

  it("后端关闭（404）时提示开关位置，而不是报错", async () => {
    mockFetch({
      "/api/logs": () => jsonResponse(
        { error: { code: "not_found", message: "log page disabled" } }, 404),
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await waitFor(() => {
      expect(screen.getByTestId("logs-disabled")).toHaveTextContent("log_buffer_lines");
    });
    expect(screen.queryByTestId("logs-error")).not.toBeInTheDocument();
    expect(MockEventSource.instances).toHaveLength(0);
  });

  it("其它读取失败显示错误提示", async () => {
    mockFetch({
      "/api/logs": () => jsonResponse({ error: { code: "boom", message: "炸" } }, 500),
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await waitFor(() => {
      expect(screen.getByTestId("logs-error")).toBeInTheDocument();
    });
  });

  it("request_id 以短前缀展示（完整值在 title 里）", async () => {
    mockFetch({
      "/api/logs": {
        capacity: 10, limit: 10,
        lines: [line({ seq: 1, request_id: "abcdef0123456789" })],
      },
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const chip = screen.getByTestId("log-request-id");
    expect(chip).toHaveTextContent("#abcdef01");
    expect(chip).toHaveAttribute(
      "title", "只看这条请求的全部日志（request_id=abcdef0123456789）");
  });

  it("点 request_id 徽标即筛出该请求的整条链路", async () => {
    mockFetch({
      "/api/logs": {
        capacity: 10, limit: 10,
        lines: [
          line({ seq: 1, message: "换号 cred_a", request_id: "abcdef0123456789" }),
          line({ seq: 2, message: "另一条请求", request_id: "1234567890abcdef" }),
        ],
      },
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    expect(screen.getAllByTestId("log-row")).toHaveLength(2);

    // 最新在上：seq=2（1234567890abcdef）在首位，seq=1（abcdef0123456789）在第二位
    await userEvent.click(screen.getAllByTestId("log-request-id")[1]);
    expect(screen.getByTestId("logs-keyword")).toHaveValue("abcdef0123456789");
    await waitFor(() => {
      expect(screen.getAllByTestId("log-row")).toHaveLength(1);
    });
  });

  it("跟随最新可关闭（不改变已渲染内容）", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const follow = screen.getByTestId("logs-follow");
    await userEvent.click(follow);
    expect(follow).not.toBeChecked();
    expect(screen.getAllByTestId("log-row")).toHaveLength(2);
  });

  it("超过缓冲容量后丢弃最旧的行（长连 SSE 不会无限增长）", async () => {
    mockFetch({
      "/api/logs": {
        capacity: 3, limit: 3,
        lines: [
          line({ seq: 1, message: "第一行" }),
          line({ seq: 2, message: "第二行" }),
          line({ seq: 3, message: "第三行" }),
        ],
      },
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    expect(screen.getAllByTestId("log-row")).toHaveLength(3);

    MockEventSource.last().emit(line({ seq: 4, message: "第四行" }));
    await waitFor(() => {
      expect(screen.getAllByTestId("log-row")).toHaveLength(3);
    });
    const rows = screen.getAllByTestId("log-row");
    expect(rows[0]).toHaveTextContent("第四行");
    // 最旧的 seq=1 已被丢弃
    expect(screen.getByTestId("logs-list")).not.toHaveTextContent("第一行");
  });

  it("乱序到达的行仍按 seq 降序展示（最新在上且同样受容量截断）", async () => {
    mockFetch({
      "/api/logs": { capacity: 10, limit: 10, lines: [line({ seq: 2 })] },
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const source = MockEventSource.last();
    source.emit(line({ seq: 5, message: "后到的更大序号" }));
    source.emit(line({ seq: 3, message: "中间序号" }));
    await waitFor(() => {
      expect(screen.getAllByTestId("log-row")).toHaveLength(3);
    });
    const rendered = screen.getAllByTestId("log-row").map((row) => row.textContent ?? "");
    expect(rendered[0]).toContain("后到的更大序号");
    expect(rendered[1]).toContain("中间序号");
    expect(rendered[2]).toContain("请求完成");
  });

  it("向下翻看旧日志时有新日志提示「回到顶部」，点击后吸附顶部", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();

    const list = screen.getByTestId("logs-list");
    Object.defineProperty(list, "scrollTop", { value: 120, writable: true, configurable: true });
    list.dispatchEvent(new Event("scroll"));

    MockEventSource.last().emit(line({ seq: 3, ts: 1_700_000_005, message: "顶部新日志" }));
    const jumpBtn = await screen.findByTestId("logs-new-lines");
    expect(jumpBtn).toHaveTextContent("有新日志，回到顶部");

    await userEvent.click(jumpBtn);
    expect(list.scrollTop).toBe(0);
    expect(screen.queryByTestId("logs-new-lines")).not.toBeInTheDocument();
  });

  it("展示渠道与账号昵称标签，支持仅复制账号并筛选该账号日志（整秒与浮点秒去重）", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    mockFetch({
      "/api/logs": {
        capacity: 100,
        limit: 100,
        lines: [
          line({
            seq: 1,
            ts: 1_700_000_010,
            level: "WARNING",
            logger: "src.api.account_models",
            message: "绑定账号目录拉取失败",
            provider: "miora",
            credential_id: "cred_aaaaaaaaaaaaaaaa",
            credential_name: "nancy@mexta.vip",
          }),
          line({
            seq: 2,
            ts: 1_700_000_020,
            level: "WARNING",
            logger: "src.engine.executor",
            message: "选不到号 deepseek-v4.1-flash",
            provider: "raccoon",
          }),
        ],
      },
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();

    // SSE 推送同一秒浮点时间戳的相同日志，按整秒去重不重复显示
    MockEventSource.last().emit(
      line({
        seq: 99,
        ts: 1_700_000_010.758,
        level: "WARNING",
        logger: "src.api.account_models",
        message: "绑定账号目录拉取失败",
        provider: "miora",
        credential_id: "cred_aaaaaaaaaaaaaaaa",
        credential_name: "nancy@mexta.vip",
      }),
    );
    await settle();

    // 最新在上：ts=1_700_000_020（小浣熊）在首位，ts=1_700_000_010（Miora）在第二位
    const badges = screen.getAllByTestId("log-attribution");
    expect(badges).toHaveLength(2);
    expect(badges[0]).toHaveTextContent("小浣熊");
    expect(badges[1]).toHaveTextContent("Miora · nancy@mexta.vip");

    await userEvent.selectOptions(screen.getByTestId("logs-provider"), "miora");
    expect(screen.getAllByTestId("log-row")).toHaveLength(1);
    expect(screen.getByTestId("logs-list")).toHaveTextContent("nancy@mexta.vip");

    await userEvent.selectOptions(screen.getByTestId("logs-provider"), "");
    // 点击仅含渠道（无账号）的标签：按渠道关键字过滤，不写剪贴板
    await userEvent.click(screen.getAllByTestId("log-attribution")[0]);
    expect(screen.getByTestId("logs-keyword")).toHaveValue("raccoon");
    expect(writeText).not.toHaveBeenCalled();

    await userEvent.clear(screen.getByTestId("logs-keyword"));
    // 点击带账号的标签：仅复制账号（不含渠道前缀），并过滤出该账号日志
    await userEvent.click(screen.getAllByTestId("log-attribution")[1]);
    expect(writeText).toHaveBeenCalledWith("nancy@mexta.vip");
    expect(screen.getByLabelText("已复制账号")).toBeInTheDocument();
    expect(screen.getByTestId("logs-keyword")).toHaveValue("nancy@mexta.vip");
    expect(screen.getAllByTestId("log-row")).toHaveLength(1);
  });
});
