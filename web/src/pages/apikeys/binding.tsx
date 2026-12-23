import { Button, Checkbox } from "../../ui";
import { bindingSelection, providerBindingChoices } from "./meta";

/**
 * API Key 渠道绑定多选控件（纯白名单语义）。
 *
 * 一个都不勾 = 自动（全部渠道）；勾选后仅所选渠道生效。
 * 受控组件：`value` 为逗号分隔的渠道 id 串，保留已选顺序并去重，取消到零个回传空串。
 */
export function ProviderBindingPicker({
  value,
  onChange,
  idPrefix,
}: {
  value: string;
  onChange: (value: string) => void;
  /** 每个勾选框的 testid 为 `${idPrefix}-${provider}`。 */
  idPrefix: string;
}) {
  const choices = providerBindingChoices();
  const allValues = choices.map((choice) => choice.value);
  const current = bindingSelection(value);
  const selected = new Set(current);

  const emit = (next: Set<string>) => {
    const ordered: string[] = [];
    for (const provider of [...current, ...allValues]) {
      if (next.has(provider) && !ordered.includes(provider)) ordered.push(provider);
    }
    onChange(ordered.join(","));
  };

  const toggle = (provider: string, checked: boolean) => {
    const next = new Set(selected);
    if (checked) next.add(provider);
    else next.delete(provider);
    emit(next);
  };

  return (
    <div className="space-y-2" data-testid={idPrefix}>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-lg border border-input p-3">
        {choices.map((choice) => (
          <label
            key={choice.value}
            className="flex cursor-pointer items-center gap-2 text-xs text-foreground"
          >
            <Checkbox
              checked={selected.has(choice.value)}
              data-testid={`${idPrefix}-${choice.value}`}
              onCheckedChange={(checked) => toggle(choice.value, checked === true)}
            />
            {choice.label}
          </label>
        ))}
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs text-muted-foreground">
          不勾选 = 自动（全部渠道）；勾选后仅这些渠道生效。
        </p>
        <div className="flex gap-2">
          <Button
            type="button"
            size="sm"
            variant="ghost"
            data-testid={`${idPrefix}-select-all`}
            onClick={() => emit(new Set(allValues))}
          >
            全选
          </Button>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            data-testid={`${idPrefix}-clear`}
            onClick={() => onChange("")}
          >
            清空
          </Button>
        </div>
      </div>
    </div>
  );
}
