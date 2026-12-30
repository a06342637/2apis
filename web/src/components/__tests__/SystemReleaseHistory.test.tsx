import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { groupReleaseNotes, RELEASE_NOTES, type ReleaseNote } from "../../lib/releaseHistory";
import { SystemReleaseHistory } from "../SystemReleaseHistory";

function note(version: string): ReleaseNote {
  return { version, title: version, categories: ["更新"], changes: ["一个改动"] };
}

describe("SystemReleaseHistory", () => {
  it("v0.1.91展示 CodeBuddy _meta 拒答诊断与 cloud-tool 日志一致性", () => {
    render(<SystemReleaseHistory currentVersion="0.1.91" />);
    const release = screen.getAllByTestId("release-item")
      .find((row) => row.textContent?.includes("v0.1.91"))!;
    expect(within(release).getByText("当前版本")).toBeInTheDocument();
    expect(within(release).getByRole("link", { hidden: true }))
      .toHaveAttribute("href", "https://github.com/a06342637/2apis/releases/tag/v0.1.91");
    expect(release).toHaveTextContent("CodeBuddy _meta");
    expect(release).toHaveTextContent("upstream_tool_blocked");
  });

  it("v0.1.90展示 Miora 零输出拒答单次恢复、白名单诊断与紧凑 JSON 序列化", () => {
    render(<SystemReleaseHistory currentVersion="0.1.90" />);
    const release = screen.getByText("v0.1.90").closest("details")!;
    expect(within(release).getByText("当前版本")).toBeInTheDocument();
    expect(within(release).getByRole("link", { hidden: true }))
      .toHaveAttribute("href", "https://github.com/a06342637/2apis/releases/tag/v0.1.90");
    expect(release).toHaveTextContent("miora_refusal_retry_enabled");
    expect(release).toHaveTextContent("_ACP_META_KEYS");
    expect(release).toHaveTextContent("紧凑 JSON");
  });

  it("v0.1.89展示 Miora 免审内置工具防护与旧思考精简", () => {
    render(<SystemReleaseHistory currentVersion="0.1.89" />);
    const release = screen.getByText("v0.1.89").closest("details")!;
    expect(within(release).getByText("当前版本")).toBeInTheDocument();
    expect(within(release).getByRole("link", { hidden: true }))
      .toHaveAttribute("href", "https://github.com/a06342637/2apis/releases/tag/v0.1.89");
    expect(release).toHaveTextContent("ToolSearch");
    expect(release).toHaveTextContent("assistant.reasoning_content");
    expect(release).toHaveTextContent("invalid_native_start");
    expect(release).toHaveTextContent("静默纠偏重试 1 次");
  });

  it("v0.1.88展示普通答复兼容与超时归因修复", () => {
    render(<SystemReleaseHistory currentVersion="0.1.88" />);
    const release = screen.getByText("v0.1.88").closest("details")!;
    expect(within(release).getByText("当前版本")).toBeInTheDocument();
    expect(within(release).getByRole("link", { hidden: true }))
      .toHaveAttribute("href", "https://github.com/a06342637/2apis/releases/tag/v0.1.88");
    expect(release).toHaveTextContent("普通 JSON 标量");
    expect(release).toHaveTextContent("上游首事件超时");
    expect(release).toHaveTextContent("必选函数和参数校验继续生效");
    expect(release).toHaveTextContent("HTTP 500 的具体原因仍待确认");
  });

  it("v0.1.87展示 ACP 来源、观察时限和拒绝处理", () => {
    render(<SystemReleaseHistory currentVersion="0.1.87" />);
    const release = screen.getByText("v0.1.87").closest("details")!;
    expect(within(release).getByText("当前版本")).toBeInTheDocument();
    expect(within(release).getByRole("link", { hidden: true }))
      .toHaveAttribute("href", "https://github.com/a06342637/2apis/releases/tag/v0.1.87");
    expect(release).toHaveTextContent("GET 和 POST");
    expect(release).toHaveTextContent("250 毫秒");
    expect(release).toHaveTextContent("不自动重放");
    expect(release).toHaveTextContent("单个 Key 和 24 小时");
  });

  it("v0.1.86展示预算回退、默认关闭的按 Key 脱敏诊断和拒绝边界", () => {
    render(<SystemReleaseHistory currentVersion="0.1.86" />);
    const release = screen.getAllByTestId("release-item")
      .find((row) => row.textContent?.includes("v0.1.86"))!;
    expect(within(release).getByText("当前版本")).toBeInTheDocument();
    expect(within(release).getByRole("link", { hidden: true }))
      .toHaveAttribute("href", "https://github.com/a06342637/2apis/releases/tag/v0.1.86");
    expect(release).toHaveTextContent("max_completion_tokens 优先，否则回退 max_tokens");
    expect(release).toHaveTextContent("显式零值仍拒绝");
    expect(release).toHaveTextContent("默认关闭、按单 Key");
    expect(release).toHaveTextContent("ACP 终态诊断");
    expect(release).toHaveTextContent("不自动重放");
    expect(release).toHaveTextContent("不宣称已解决首次拒绝");
  });
  it("v0.1.83展示参数对象兼容与安全边界", () => {
    render(<SystemReleaseHistory currentVersion="0.1.83" />);
    const release = screen.getAllByTestId("release-item")
      .find((row) => row.textContent?.includes("v0.1.83"))!;
    expect(within(release).getByText("当前版本")).toBeInTheDocument();
    expect(within(release).getByRole("link", { hidden: true }))
      .toHaveAttribute("href", "https://github.com/a06342637/2apis/releases/tag/v0.1.83");
    expect(release).toHaveTextContent("function.arguments");
    expect(release).toHaveTextContent("53 工具首轮");
    expect(release).toHaveTextContent("不宣称上游拒绝全部恢复");
  });
  it("v0.1.82展示止损与有界恢复，保留官方故障边界", () => {
    render(<SystemReleaseHistory currentVersion="0.1.82" />);
    const release = screen.getAllByTestId("release-item")
      .find((row) => row.textContent?.includes("v0.1.82"))!;
    expect(within(release).getByText("当前版本")).toBeInTheDocument();
    expect(within(release).getByRole("link", { hidden: true }))
      .toHaveAttribute("href", "https://github.com/a06342637/2apis/releases/tag/v0.1.82");
    expect(release).toHaveTextContent("最大截止");
    expect(release).toHaveTextContent("单次准入");
    expect(release).toHaveTextContent("5 分钟");
    expect(release).toHaveTextContent("不宣称官方故障全部恢复");
  });
  it("v0.1.81展示修复说明与当前版本，保留发布入口", () => {
    render(<SystemReleaseHistory currentVersion="0.1.81" />);
    const release = screen.getAllByTestId("release-item")
      .find((row) => row.textContent?.includes("v0.1.81"))!;
    expect(within(release).getByText("当前版本")).toBeInTheDocument();
    expect(within(release).getByRole("link", { hidden: true }))
      .toHaveAttribute("href", "https://github.com/a06342637/2apis/releases/tag/v0.1.81");
    expect(release).toHaveTextContent("不静默降档");
    expect(release).toHaveTextContent("三端新人积分");
    expect(release).toHaveTextContent("不静默直连");
  });
  it("已发布v0.1.80不再标记为未创建标签", () => {
    render(<SystemReleaseHistory currentVersion="0.1.80" />);
    const release = screen.getAllByTestId("release-item")
      .find((row) => row.textContent?.includes("v0.1.80"))!;
    expect(within(release).getByText("当前版本")).toBeInTheDocument();
    expect(within(release).queryByText("源码版本已更新，尚未创建正式发布标签"))
      .not.toBeInTheDocument();
    expect(within(release).getByRole("link", { hidden: true }))
      .toHaveAttribute("href", "https://github.com/a06342637/2apis/releases/tag/v0.1.80");
    expect(release).toHaveTextContent("筛选批量分组");
  });
  it("按系列及每 5 个补丁一段倒序细分，不改动原始列表", () => {
    const original = [
      note("0.1.1"), note("0.1.5"), note("0.1.6"), note("0.1.9"), note("0.1.10"),
      note("0.3.0"), note("0.2.7"), note("0.10.0"), note("1.0.0"),
    ];
    const groups = groupReleaseNotes(Object.freeze(original));
    expect(groups.map(({ series }) => series)).toEqual(["1.0", "0.10", "0.3", "0.2", "0.1"]);
    expect(groups.at(-1)?.releases.map(({ version }) => version)).toEqual([
      "0.1.10", "0.1.9", "0.1.6", "0.1.5", "0.1.1",
    ]);
    expect(groups.at(-1)?.subgroups.map(({ label }) => label)).toEqual([
      "v0.1.6 – v0.1.10",
      "v0.1.1 – v0.1.5",
    ]);
    expect(groups[0].subgroups.map(({ label }) => label)).toEqual(["v1.0.0"]);
    expect(original[0].version).toBe("0.1.1");
    expect(groupReleaseNotes([])).toEqual([]);
  });

  it("包含 v0.1.1 起每次发布，且不重复或留空", () => {
    const versions = RELEASE_NOTES.map(({ version }) => version);
    expect(new Set(versions).size).toBe(versions.length);
    for (let patch = 1; patch <= 74; patch += 1) {
      if (patch !== 47) expect(versions).toContain(`0.1.${patch}`);
    }
    expect(versions).not.toContain("0.1.47");
    expect(versions).toContain("0.1.80");
    expect(versions).toContain("0.1.81");
    expect(versions).toContain("0.1.82");
    expect(versions).toContain("0.1.83");
    expect(versions).toContain("0.1.84");
    expect(versions).toContain("0.1.85");
    expect(versions).toContain("0.1.86");
    expect(versions).toContain("0.1.87");
    expect(versions).toContain("0.1.88");
    expect(versions).toContain("0.1.89");
    expect(versions).toContain("0.1.90");
    expect(versions[0]).toBe("0.1.91");
    expect(versions).toHaveLength(85);
    expect(RELEASE_NOTES.filter(({ published }) => published === false).map(({ version }) => version))
      .toEqual(["0.1.57"]);
    expect(RELEASE_NOTES.every(({ title, changes, categories }) =>
      title.trim() && changes.length && categories.length)).toBe(true);
  });

  it("未独立发布的改动显示合并版本，不显示不存在的 GitHub 发布链接", () => {
    render(<SystemReleaseHistory currentVersion="0.1.57" />);
    const release = screen.getByText("v0.1.57").closest("details")!;
    expect(within(release).getByText("未独立发布，改动合并至 v0.1.58")).toBeInTheDocument();
    expect(within(release).queryByRole("link", { hidden: true })).not.toBeInTheDocument();
    expect(within(release).getByText("当前版本")).toBeInTheDocument();
  });

  it("系列、5 版本分段和详情默认折叠，逐级展开后查看分类、说明和已安装标记", async () => {
    const user = userEvent.setup();
    render(<SystemReleaseHistory currentVersion="0.1.14" />);
    const seriesLabel = screen.getByText("0.1 系列");
    const subgroupLabel = screen.getByText("v0.1.11 – v0.1.15");
    const versionLabel = screen.getByText("v0.1.14");
    expect(seriesLabel.closest("details")).not.toHaveAttribute("open");
    expect(subgroupLabel.closest("details")).not.toHaveAttribute("open");
    expect(versionLabel.closest("details")).not.toHaveAttribute("open");
    await user.click(seriesLabel);
    const series = seriesLabel.closest("details")!;
    expect(series).toHaveAttribute("open");
    const subgroups = within(series).getAllByTestId("release-subgroup")
      .filter((row) => !row.textContent?.includes("v0.1.80")
        && !row.textContent?.includes("v0.1.81")
        && !row.textContent?.includes("v0.1.82")
        && !row.textContent?.includes("v0.1.83")
        && !row.textContent?.includes("v0.1.84")
        && !row.textContent?.includes("v0.1.85")
        && !row.textContent?.includes("v0.1.86")
        && !row.textContent?.includes("v0.1.87")
        && !row.textContent?.includes("v0.1.88")
        && !row.textContent?.includes("v0.1.91")
        && !row.textContent?.includes("v0.1.90")
        && !row.textContent?.includes("v0.1.89"));
    expect(subgroups[0]).toHaveTextContent("v0.1.71 – v0.1.74");
    expect(subgroups[1]).toHaveTextContent("v0.1.66 – v0.1.70");
    expect(subgroups[2]).toHaveTextContent("v0.1.61 – v0.1.65");
    expect(subgroups[3]).toHaveTextContent("v0.1.56 – v0.1.60");
    expect(subgroups[4]).toHaveTextContent("v0.1.51 – v0.1.55");
    expect(subgroups[5]).toHaveTextContent("v0.1.46 – v0.1.50");
    expect(subgroups.at(-1)).toHaveTextContent("v0.1.1 – v0.1.5");
    expect(within(subgroupLabel.closest("details")!).getByText("含当前版本")).toBeInTheDocument();

    const rows = within(series).getAllByTestId("release-item")
      .filter((row) => !row.textContent?.includes("v0.1.80")
        && !row.textContent?.includes("v0.1.81")
        && !row.textContent?.includes("v0.1.82")
        && !row.textContent?.includes("v0.1.83")
        && !row.textContent?.includes("v0.1.84")
        && !row.textContent?.includes("v0.1.85")
        && !row.textContent?.includes("v0.1.86")
        && !row.textContent?.includes("v0.1.87")
        && !row.textContent?.includes("v0.1.88")
        && !row.textContent?.includes("v0.1.91")
        && !row.textContent?.includes("v0.1.90")
        && !row.textContent?.includes("v0.1.89"));
    expect(rows[0]).toHaveTextContent("v0.1.74");
    expect(rows[0]).toHaveTextContent("SQLite 进程内写锁、中文上下文压缩校准、按模型空闲超时与到期积分告警");
    expect(rows[1]).toHaveTextContent("v0.1.73");
    expect(rows[1]).toHaveTextContent("P2 运维告警去重展示、日志增强、前端恢复与 CORS 白名单");
    expect(rows[2]).toHaveTextContent("v0.1.72");
    expect(rows[2]).toHaveTextContent("P1 全渠道上游 Bug 修复与防误杀");
    expect(rows[3]).toHaveTextContent("v0.1.71");
    expect(rows[3]).toHaveTextContent("P1 核心引擎、流式收尾、协议清洗与错误分类修复");
    expect(rows[4]).toHaveTextContent("v0.1.70");
    expect(rows[4]).toHaveTextContent("P0 稳定性与安全修复");
    expect(rows[5]).toHaveTextContent("v0.1.69");
    expect(rows[5]).toHaveTextContent("API Key 多选渠道白名单与 Key 级模型别名");
    expect(rows[6]).toHaveTextContent("v0.1.68");
    expect(rows[6]).toHaveTextContent("小浣熊三端新人积分、F12 提取、自动命名与双轨续签");
    expect(rows[7]).toHaveTextContent("v0.1.67");
    expect(rows[7]).toHaveTextContent("小浣熊新模型命名归一与上下文窗口解析");
    expect(rows[8]).toHaveTextContent("v0.1.66");
    expect(rows[8]).toHaveTextContent("跨重试未出帧预算与失败首字记录修复");
    expect(rows[9]).toHaveTextContent("v0.1.65");
    expect(rows[9]).toHaveTextContent("Miora 沙箱生命周期冲突与目录错误诊断修复");
    expect(rows[10]).toHaveTextContent("v0.1.64");
    expect(rows[10]).toHaveTextContent("目录拉取与后台额度探测跳过已过期不可续签账号");
    expect(rows[11]).toHaveTextContent("v0.1.63");
    expect(rows[11]).toHaveTextContent("到期优先 LRU 均衡分摊、跳过已过期不可续签号与 Miora 预热锁争用修复");
    expect(rows[12]).toHaveTextContent("v0.1.62");
    expect(rows[12]).toHaveTextContent("全渠道到期优先与均衡调度热配置、Miora 冷启动目录并发防扎堆优化");
    expect(rows[13]).toHaveTextContent("v0.1.61");
    expect(rows[13]).toHaveTextContent("Miora GET 拒单换号补齐、连接池宽限回收与账号维护 Token 到期频控");
    expect(rows[14]).toHaveTextContent("v0.1.60");
    expect(rows[14]).toHaveTextContent("Miora 未出帧拒单换号、重试首字超时重置与空终态自愈");
    expect(rows[15]).toHaveTextContent("v0.1.59");
    expect(rows[15]).toHaveTextContent("Miora 重试漏洞修复、错误归因修正与删除禁用账号");
    expect(rows[16]).toHaveTextContent("v0.1.58");
    expect(rows[16]).toHaveTextContent("告警全部删除、十条分页与阅读确认");
    expect(rows[17]).toHaveTextContent("v0.1.57");
    expect(rows[17]).toHaveTextContent("未独立发布，合并至 v0.1.58");
    expect(rows[18]).toHaveTextContent("v0.1.56");
    expect(rows.at(-1)).toHaveTextContent("v0.1.1");

    await user.click(subgroupLabel);
    expect(subgroupLabel.closest("details")).toHaveAttribute("open");
    expect(versionLabel.closest("details")).not.toHaveAttribute("open");

    await user.click(versionLabel);
    const release = versionLabel.closest("details")!;
    expect(release).toHaveAttribute("open");
    expect(within(release).getByText("当前版本")).toBeInTheDocument();
    expect(within(release).getByLabelText("更新分类")).toHaveTextContent("系统更新");
    expect(within(release).getByText(/退出码 102/)).toBeVisible();
    expect(within(release).getByRole("link", { name: "查看 GitHub 发布说明" }))
      .toHaveAttribute("href", "https://github.com/a06342637/2apis/releases/tag/v0.1.14");
    await user.click(versionLabel);
    expect(release).not.toHaveAttribute("open");
    await user.click(subgroupLabel);
    expect(subgroupLabel.closest("details")).not.toHaveAttribute("open");
    await user.click(seriesLabel);
    expect(series).not.toHaveAttribute("open");
  });
});
