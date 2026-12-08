import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { groupReleaseNotes, RELEASE_NOTES, type ReleaseNote } from "../../lib/releaseHistory";
import { SystemReleaseHistory } from "../SystemReleaseHistory";

function note(version: string): ReleaseNote {
  return { version, title: version, categories: ["更新"], changes: ["一个改动"] };
}

describe("SystemReleaseHistory", () => {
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
    for (let patch = 1; patch <= 42; patch += 1) expect(versions).toContain(`0.1.${patch}`);
    expect(RELEASE_NOTES.every(({ title, changes, categories }) =>
      title.trim() && changes.length && categories.length)).toBe(true);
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
    const subgroups = within(series).getAllByTestId("release-subgroup");
    expect(subgroups[0]).toHaveTextContent("v0.1.41 – v0.1.42");
    expect(subgroups[1]).toHaveTextContent("v0.1.36 – v0.1.40");
    expect(subgroups[2]).toHaveTextContent("v0.1.31 – v0.1.35");
    expect(subgroups.at(-1)).toHaveTextContent("v0.1.1 – v0.1.5");
    expect(within(subgroupLabel.closest("details")!).getByText("含当前版本")).toBeInTheDocument();

    const rows = within(series).getAllByTestId("release-item");
    expect(rows[0]).toHaveTextContent("v0.1.42");
    expect(rows[0]).toHaveTextContent("修复连接池 PoolTimeout 泄漏、Miora 工具收口与全新 Neon2API README");
    expect(rows[1]).toHaveTextContent("v0.1.41");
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
