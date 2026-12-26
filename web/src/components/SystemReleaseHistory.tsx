import { ArrowUpRight, ChevronRight } from "lucide-react";
import { groupReleaseNotes, RELEASE_NOTES } from "../lib/releaseHistory";
import { Panel } from "../ui";

const GROUPS = groupReleaseNotes(RELEASE_NOTES);
const RELEASES_URL = "https://github.com/a06342637/2apis/releases/tag";
const SUMMARY = "flex cursor-pointer list-none items-center gap-2.5 rounded-lg px-3 py-2.5 " +
  "hover:bg-muted/50 focus-visible:outline-2 focus-visible:-outline-offset-2 " +
  "focus-visible:outline-ring [&::-webkit-details-marker]:hidden";

export function SystemReleaseHistory({ currentVersion }: { currentVersion?: string }) {
  return (
    <Panel className="mt-4" title="版本历史">
      <p className="mb-3 text-xs leading-relaxed text-muted-foreground">
        Neon2API 官方更新简介，从 v0.1.1 开始收录。展开版本系列和具体版本，查看每次更新。
      </p>
      <div className="space-y-2">
        {GROUPS.map(({ series, releases, subgroups }) => (
          <details key={series} className="group/series rounded-lg border border-border">
            <summary className={SUMMARY}>
              <ChevronRight className="size-4 shrink-0 text-muted-foreground group-open/series:rotate-90"
                aria-hidden="true" />
              <span className="min-w-0 flex-1 text-sm font-medium">{series} 系列</span>
              <span className="shrink-0 rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
                {releases.length} 个版本
              </span>
            </summary>
            <div className="space-y-1.5 border-t border-border px-2 py-2 sm:px-3">
              {subgroups.map(({ key, label, releases: subReleases }) => {
                const hasCurrent = Boolean(
                  currentVersion && subReleases.some(item => item.version === currentVersion),
                );
                return (
                  <details
                    key={key}
                    data-testid="release-subgroup"
                    className="group/subgroup rounded-lg border border-border/70 bg-muted/15"
                  >
                    <summary className={SUMMARY}>
                      <ChevronRight
                        className="size-3.5 shrink-0 text-muted-foreground group-open/subgroup:rotate-90"
                        aria-hidden="true"
                      />
                      <span className="flex min-w-0 flex-1 flex-wrap items-center gap-2 text-xs font-medium sm:text-sm">
                        <span className="font-mono font-semibold">{label}</span>
                        {hasCurrent && (
                          <span className="rounded-full bg-primary/10 px-2 py-0.5 text-[11px] text-primary group-open/subgroup:hidden">
                            含当前版本
                          </span>
                        )}
                      </span>
                      <span className="shrink-0 rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
                        {subReleases.length} 个版本
                      </span>
                    </summary>
                    <div className="space-y-1 border-t border-border/60 px-1.5 py-1.5 sm:px-2.5">
                      {subReleases.map(({ version, published, title, categories, changes }) => (
                        <details
                          key={version}
                          data-testid="release-item"
                          className="group/release rounded-lg open:bg-muted/30"
                        >
                          <summary className={SUMMARY}>
                            <ChevronRight className="size-3.5 shrink-0 text-muted-foreground group-open/release:rotate-90"
                              aria-hidden="true" />
                            <span className="flex min-w-0 flex-1 flex-wrap items-baseline gap-x-2.5 gap-y-1 text-sm">
                              <span className="shrink-0 font-mono text-xs font-semibold">v{version}</span>
                              <span className="min-w-0 [overflow-wrap:anywhere]">{title}</span>
                              {version === currentVersion && <span className="rounded-full bg-primary/10 px-2 py-0.5 text-xs text-primary">
                                当前版本
                              </span>}
                            </span>
                          </summary>
                          <div className="space-y-2.5 px-4 pb-3 pl-8 text-xs sm:text-sm">
                            <ul aria-label="更新分类" className="flex flex-wrap gap-1.5">
                              {categories.map(category => <li key={category}
                                className="rounded-full border border-border bg-background px-2 py-0.5 text-xs text-muted-foreground">
                                {category}
                              </li>)}
                            </ul>
                            <ul className="list-disc space-y-1.5 pl-4 leading-relaxed text-muted-foreground">
                              {changes.map(change => <li key={change}>{change}</li>)}
                            </ul>
                            {published === false ? <p className="text-xs text-muted-foreground">
                              {version === "0.1.57"
                                ? "未独立发布，改动合并至 v0.1.58"
                                : "源码版本已更新，尚未创建正式发布标签"}
                            </p> : <a className="inline-flex items-center gap-1 text-xs font-medium text-primary hover:underline"
                              href={`${RELEASES_URL}/v${version}`} target="_blank" rel="noopener noreferrer">
                              查看 GitHub 发布说明 <ArrowUpRight className="size-3.5" aria-hidden="true" />
                            </a>}
                          </div>
                        </details>
                      ))}
                    </div>
                  </details>
                );
              })}
            </div>
          </details>
        ))}
      </div>
    </Panel>
  );
}
