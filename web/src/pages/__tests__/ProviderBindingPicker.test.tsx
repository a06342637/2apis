import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import { ProviderBindingPicker } from "../apikeys/binding";
import { bindingAllows, bindingSelection, providerBindingLabel } from "../apikeys/meta";

function Harness({ initial = "" }: { initial?: string }) {
  const [value, setValue] = useState(initial);
  return (
    <div>
      <ProviderBindingPicker value={value} onChange={setValue} idPrefix="picker" />
      <output data-testid="picker-value">{value}</output>
    </div>
  );
}

describe("ProviderBindingPicker & binding helpers", () => {
  it("支持多选保序、取消勾选、全选与清空", async () => {
    render(<Harness />);
    expect(screen.getByTestId("picker-value")).toHaveTextContent("");

    await userEvent.click(screen.getByTestId("picker-codearts"));
    await userEvent.click(screen.getByTestId("picker-miora"));
    expect(screen.getByTestId("picker-value")).toHaveTextContent("codearts,miora");

    await userEvent.click(screen.getByTestId("picker-codearts"));
    expect(screen.getByTestId("picker-value")).toHaveTextContent("miora");

    await userEvent.click(screen.getByTestId("picker-select-all"));
    expect(screen.getByTestId("picker-value").textContent).toContain("miora");
    expect(screen.getByTestId("picker-value").textContent).toContain("codearts");

    await userEvent.click(screen.getByTestId("picker-clear"));
    expect(screen.getByTestId("picker-value")).toHaveTextContent("");
  });

  it("bindingSelection / bindingAllows / providerBindingLabel 兼容空值、单值与多选", () => {
    expect(bindingSelection("")).toEqual([]);
    expect(bindingSelection(" Miora , codearts , miora ")).toEqual(["miora", "codearts"]);
    expect(bindingAllows("", "miora")).toBe(true);
    expect(bindingAllows("miora,codearts", "codearts")).toBe(true);
    expect(bindingAllows("miora,codearts", "raccoon")).toBe(false);
    expect(providerBindingLabel("")).toBe("自动");
    expect(providerBindingLabel("miora,codearts")).toBe("Miora、CodeArts");
  });
});
