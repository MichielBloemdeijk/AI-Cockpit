/** The model of a task's latest attempt, and the tokens of all of them, for the task page. */
export function modelUsed(attempts: { usage_summary: Record<string, unknown> | null }[]): { model: string; tokens: string | null } | null {
  const usages = attempts.map((attempt) => attempt.usage_summary).filter((usage) => usage != null);
  const latest = usages.findLast((usage) => typeof usage.model === "string");
  if (!latest) return null;
  const total = usages.reduce((sum, usage) => sum + Number((usage.total as { totalTokens?: number } | undefined)?.totalTokens ?? 0), 0);
  const tokens = total >= 1_000_000 ? `${(total / 1_000_000).toFixed(1)}M tokens` : `${Math.round(total / 1000)}k tokens`;
  return { model: [latest.model, latest.reasoning_effort, latest.tier].filter(Boolean).join(" · "), tokens: total ? tokens : null };
}
