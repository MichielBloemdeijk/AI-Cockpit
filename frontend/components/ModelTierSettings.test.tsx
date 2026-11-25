// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({ getModelTiers: vi.fn(), changeModelTier: vi.fn() }));
vi.mock("@/lib/api/tasks", () => api);
import { ModelTierSettings } from "./ModelTierSettings";
import { modelUsed } from "@/lib/model-used";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const tiers = {
  tiers: [{ tier: "large", effort: "medium", models: { claude: "claude-opus-5-5" }, changed: false }],
  efforts: ["low", "medium", "high"], harnesses: ["claude"], models: { claude: ["claude-opus-5-5", "claude-sonnet-5-5"] },
};

it("shows a tier and saves a change at once", async () => {
  api.getModelTiers.mockResolvedValue(tiers);
  api.changeModelTier.mockResolvedValue({ ...tiers, tiers: [{ ...tiers.tiers[0], effort: "high", changed: true }] });
  const container = document.createElement("div");
  const root = createRoot(container);
  await act(async () => { root.render(<ModelTierSettings />); });
  const effort = container.querySelector<HTMLSelectElement>('[aria-label="large effort"]')!;
  expect(container.querySelector<HTMLSelectElement>('[aria-label="large claude model"]')!.value).toBe("claude-opus-5-5");
  await act(async () => { effort.value = "high"; effort.dispatchEvent(new Event("change", { bubbles: true })); });
  expect(api.changeModelTier).toHaveBeenCalledWith({ tier: "large", effort: "high" });
  expect(container.textContent).toContain("Default");
  expect(container.textContent).toContain("from now on");
  await act(async () => { root.unmount(); });
});

it("says which model a task used and how much", () => {
  expect(modelUsed([{ usage_summary: null }])).toBeNull();
  expect(modelUsed([
    { usage_summary: { tier: "large", model: "claude-opus-5-5", reasoning_effort: "medium", total: { totalTokens: 700_000 } } },
    { usage_summary: { tier: "normal", model: "claude-sonnet-5-5", reasoning_effort: "medium", total: { totalTokens: 20_000 } } },
  ])).toEqual({ model: "claude-sonnet-5-5 · medium · normal", tokens: "720k tokens" });
  expect(modelUsed([{ usage_summary: { tier: "large", model: "m", reasoning_effort: "high" } }])?.tokens).toBeNull();
});
