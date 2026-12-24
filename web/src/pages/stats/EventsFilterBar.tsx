/**
 * 请求明细专业筛选栏：位于明细表排序列头正上方，支持按状态（全部/正常/错误）、
 * 渠道、API Key、分组、模型与错误类型组合筛选（AND 语义），并展示命中范围汇总。
 *
 * 状态由 `StatsPage` 统一持有（与分组表/失败归因点击下钻双向同步），本组件只做展示与回传。
 */
import { RotateCcw } from "lucide-react";
import { cn } from "cn";
import {
  formatCacheRate,
  formatCompact,
  formatLatency,
  formatMoney,
  formatNumber,
  usageErrorLabel,
} from "../../api/display";
import { providerLabel } from "../../api/providers";
import type {
  StatsEventsSummary,
  StatsFilterGroupOption,
  StatsFilterKeyOption,
  StatsFilterOptionsResponse,
} from "../../api/types";
import { Button, Select } from "../../ui";
import type { PageDrill } from "./constants";

interface EventsFilterBarProps {
  drill: PageDrill;
  options: StatsFilterOptionsResponse | undefined;
  fallbackProviders: string[];
  summary: StatsEventsSummary | null | undefined;
  hasActiveFilter: boolean;
  onPatch: (patch: Partial<PageDrill>) => void;
  onReset: () => void;
}

function keyOptionLabel(item: StatsFilterKeyOption): string {
  if (item.name && item.preview) return `${item.name} (${item.preview})`;
  return item.name || item.preview || item.id.slice(0, 12);
}

export function EventsFilterBar(props: EventsFilterBarProps) {
  const {
    drill, options, fallbackProviders, summary, hasActiveFilter, onPatch, onReset,
  } = props;

  const providerSet = new Set<string>(options?.providers ?? fallbackProviders);
  if (drill.provider) providerSet.add(drill.provider);
  const providers = Array.from(providerSet).sort();

  const apiKeys: StatsFilterKeyOption[] = [...(options?.api_keys ?? [])];
  if (drill.api_key_id && !apiKeys.some((item) => item.id === drill.api_key_id)) {
    apiKeys.push({ id: drill.api_key_id, name: "", preview: drill.api_key_id.slice(0, 12) });
  }

  const groups: StatsFilterGroupOption[] = [...(options?.groups ?? [])];
  if (drill.group_id && !groups.some((item) => item.id === drill.group_id)) {
    groups.push({ id: drill.group_id, name: drill.group_id.slice(0, 12) });
  }

  const modelSet = new Set<string>(options?.models ?? []);
  if (drill.model) modelSet.add(drill.model);
  const models = Array.from(modelSet).sort();

  const errorTypeSet = new Set<string>(options?.error_types ?? []);
  if (drill.error_type) errorTypeSet.add(drill.error_type);
  const errorTypes = Array.from(errorTypeSet).sort();

  const statusValue = drill.ok === 1 ? "ok" : drill.ok === 0 ? "err" : "all";

  const setStatus = (next: "all" | "ok" | "err") => {
    if (next === "all") {
      onPatch({ ok: undefined, error_type: undefined });
    } else if (next === "ok") {
      onPatch({ ok: 1, error_type: undefined });
    } else {
      onPatch({ ok: 0 });
    }
  };

  return (
    <div className="mb-3 space-y-2" data-testid="events-filter-area">
      <div className="flex flex-wrap items-center gap-2" data-testid="events-filter-bar">
        {/* 状态快捷分段切换：一键切 全部 / 正常 / 错误 */}
        <div
          role="group"
          aria-label="按请求状态筛选"
          className="inline-flex h-8 items-center rounded-md border border-input bg-muted/40 p-0.5 text-xs"
        >
          <button
            type="button"
            data-testid="events-filter-status-all"
            aria-pressed={statusValue === "all"}
            onClick={() => setStatus("all")}
            className={cn(
              "h-7 rounded-sm px-2.5 font-medium transition-colors",
              statusValue === "all"
                ? "bg-background text-foreground shadow-xs"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            全部
          </button>
          <button
            type="button"
            data-testid="events-filter-status-ok"
            aria-pressed={statusValue === "ok"}
            onClick={() => setStatus("ok")}
            className={cn(
              "inline-flex h-7 items-center gap-1.5 rounded-sm px-2.5 font-medium transition-colors",
              statusValue === "ok"
                ? "bg-background text-foreground shadow-xs"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            <span aria-hidden className="size-1.5 rounded-full bg-ok" />
            正常
          </button>
          <button
            type="button"
            data-testid="events-filter-status-err"
            aria-pressed={statusValue === "err"}
            onClick={() => setStatus("err")}
            className={cn(
              "inline-flex h-7 items-center gap-1.5 rounded-sm px-2.5 font-medium transition-colors",
              statusValue === "err"
                ? "bg-background text-danger-ink shadow-xs"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            <span aria-hidden className="size-1.5 rounded-full bg-destructive" />
            错误
          </button>
        </div>

        <Select
          value={drill.provider ?? ""}
          data-testid="events-filter-provider"
          aria-label="按渠道筛选"
          className="h-8 w-36 text-xs"
          onChange={(event) => onPatch({ provider: event.target.value || undefined })}
        >
          <option value="">全部渠道</option>
          {providers.map((provider) => (
            <option key={provider} value={provider}>
              {providerLabel(provider)}
            </option>
          ))}
        </Select>

        <Select
          value={drill.api_key_id ?? ""}
          data-testid="events-filter-key"
          aria-label="按 API Key 筛选"
          className="h-8 w-44 text-xs"
          onChange={(event) => onPatch({ api_key_id: event.target.value || undefined })}
        >
          <option value="">全部 Key</option>
          {apiKeys.map((item) => (
            <option key={item.id} value={item.id}>
              {keyOptionLabel(item)}
            </option>
          ))}
        </Select>

        {groups.length > 0 && (
          <Select
            value={drill.group_id ?? ""}
            data-testid="events-filter-group"
            aria-label="按分组筛选"
            className="h-8 w-36 text-xs"
            onChange={(event) => onPatch({ group_id: event.target.value || undefined })}
          >
            <option value="">全部分组</option>
            {groups.map((item) => (
              <option key={item.id} value={item.id}>
                {item.name}
              </option>
            ))}
          </Select>
        )}

        {models.length > 0 && (
          <Select
            value={drill.model ?? ""}
            data-testid="events-filter-model"
            aria-label="按模型筛选"
            className="h-8 w-44 text-xs"
            onChange={(event) => onPatch({ model: event.target.value || undefined })}
          >
            <option value="">全部模型</option>
            {models.map((model) => (
              <option key={model} value={model}>
                {model}
              </option>
            ))}
          </Select>
        )}

        {drill.ok !== 1 && errorTypes.length > 0 && (
          <Select
            value={drill.error_type ?? ""}
            data-testid="events-filter-error-type"
            aria-label="按错误类型筛选"
            className="h-8 w-40 text-xs"
            onChange={(event) => {
              const value = event.target.value || undefined;
              onPatch(value ? { ok: 0, error_type: value } : { error_type: undefined });
            }}
          >
            <option value="">全部错误类型</option>
            {errorTypes.map((err) => (
              <option key={err} value={err}>
                {usageErrorLabel(err)}
              </option>
            ))}
          </Select>
        )}

        {hasActiveFilter && (
          <Button
            size="sm"
            variant="ghost"
            data-testid="events-filter-reset"
            className="h-8 px-2.5 text-xs text-muted-foreground hover:text-foreground"
            onClick={onReset}
          >
            <RotateCcw className="size-3.5" />
            重置筛选
          </Button>
        )}
      </div>

      {summary && (
        <div
          data-testid="events-filtered-summary"
          className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-md border border-border/60 bg-muted/30 px-3 py-1.5 text-xs text-muted-foreground"
        >
          <span>
            命中 <strong className="tabular-nums text-foreground">{formatNumber(summary.requests)}</strong> 条
            （成功 <span className="tabular-nums text-foreground">{formatNumber(summary.ok_count)}</span>
            {" / "}
            失败 <span className={cn("tabular-nums", summary.failed_count > 0 && "text-danger-ink")}>
              {formatNumber(summary.failed_count)}
            </span>
            {summary.success_rate != null && (
              <> · 成功率 <span className="tabular-nums text-foreground">{(summary.success_rate * 100).toFixed(1)}%</span></>
            )}
            ）
          </span>
          <span className="tabular-nums">
            Token {formatCompact(summary.input_tokens)} / {formatCompact(summary.output_tokens)}
            {" · 命中率 "}
            {formatCacheRate(summary.cached_tokens, summary.input_tokens)}
          </span>
          {summary.cost_cny != null && (
            <span className="tabular-nums">
              成本 {formatMoney(summary.cost_cny, "CNY")}
            </span>
          )}
          <span className="tabular-nums">
            平均耗时 {formatLatency(summary.avg_latency_ms)} / 首字 {formatLatency(summary.avg_ttfb_ms)}
          </span>
        </div>
      )}
    </div>
  );
}
