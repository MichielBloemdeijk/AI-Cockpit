"use client";

import { useEffect, useState } from "react";
import { changeModelTier, getModelTiers, type ModelTierChange, type ModelTiers } from "@/lib/api/tasks";

const PURPOSE: Record<string, string> = {
  small: "Lookups and simple edits",
  normal: "Everyday tasks and builds",
  large: "Builds from a document, reviews, changes to Jarvis",
};

export function ModelTierSettings() {
  const [tiers, setTiers] = useState<ModelTiers | null>(null);
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => { getModelTiers().then(setTiers).catch(() => setStatus("Unable to load the models.")); }, []);

  const change = async (request: ModelTierChange) => {
    if (busy) return;
    setBusy(true);
    try {
      setTiers(await changeModelTier(request));
      setStatus("Saved. Applies to work that starts from now on.");
    } catch (error) { setStatus(error instanceof Error ? error.message : "Unable to save."); }
    finally { setBusy(false); }
  };

  const select = "min-h-10 max-w-full rounded-lg border border-zinc-700 bg-zinc-950 px-2";
  return <section className="space-y-3 rounded-xl border border-zinc-700 bg-zinc-900 p-4 text-sm text-zinc-200">
    <h2 className="font-semibold">Worker models</h2>
    <p className="text-xs text-zinc-400">Jarvis picks small, normal or large by the work. You can also ask for one, for example &quot;use Opus for this&quot;.</p>
    {tiers?.tiers.map(item => <div key={item.tier} className="space-y-2 border-t border-zinc-800 pt-3">
      <div className="flex items-baseline justify-between gap-3">
        <span><span className="capitalize">{item.tier}</span> <span className="text-xs text-zinc-500">{PURPOSE[item.tier]}</span></span>
        {item.changed && <button disabled={busy} onClick={() => void change({ tier: item.tier, reset: true })} className="text-xs text-blue-400">Default</button>}
      </div>
      <div className="flex flex-wrap gap-2">
        {tiers.harnesses.map(harness => <select key={harness} aria-label={`${item.tier} ${harness} model`} disabled={busy} className={select}
          value={item.models[harness]} onChange={event => void change({ tier: item.tier, model: event.target.value })}>
          {[...new Set([item.models[harness], ...(tiers.models[harness] ?? [])])].map(model => <option key={model} value={model}>{model}</option>)}
        </select>)}
        <select aria-label={`${item.tier} effort`} disabled={busy} className={select} value={item.effort}
          onChange={event => void change({ tier: item.tier, effort: event.target.value })}>
          {tiers.efforts.map(effort => <option key={effort} value={effort}>{effort} effort</option>)}
        </select>
      </div>
    </div>)}
    <p role="status" className="text-xs text-zinc-400">{status}</p>
  </section>;
}
