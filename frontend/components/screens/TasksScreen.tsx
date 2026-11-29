"use client";

import Link from "@/components/CockpitLink";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Ban, CheckCircle2, CircleHelp, ClipboardList, Clock, Loader2, Mic, Pause, Send, XCircle, type LucideIcon } from "lucide-react";

import { controlTaskPool, dispatchTask, getTaskPool, getTaskWorkerHealth, listTasks, type TaskPool, type TaskPoolAction, type TaskSummary } from "@/lib/api/tasks";
import { ACTIVE_TASK_STATUSES, relativeTime, taskLine, taskTitle } from "@/lib/task-status";
import { createUuid } from "@/lib/uuid";
import { TaskToolOverrides } from "@/components/TaskToolOverrides";
import type { ToolOverrides } from "@/lib/api/tasks";

/** The icon says where a task stands; colour only where it needs attention or went wrong. */
function StatusIcon({ status }: { status: TaskSummary["status"] }) {
  if (status === "running") return <Loader2 size={15} className="animate-spin text-sky-400" />;
  const icons: Partial<Record<TaskSummary["status"], [LucideIcon, string]>> = {
    waiting_for_input: [CircleHelp, "text-amber-300"],
    briefing: [ClipboardList, "text-sky-300"],
    completed: [CheckCircle2, "text-zinc-500"],
    failed: [XCircle, "text-red-400"],
    interrupted: [XCircle, "text-red-400"],
    cancelled: [Ban, "text-zinc-600"],
    paused: [Pause, "text-zinc-400"],
  };
  const [Icon, tone] = icons[status] ?? [Clock, "text-zinc-500"];
  return <Icon size={15} className={tone} />;
}

function TaskRow({ task }: { task: TaskSummary }) {
  const line = taskLine(task);
  const attention = task.status === "waiting_for_input" || task.status === "briefing";
  const failed = ["failed", "interrupted"].includes(task.status);
  return (
    <Link href={`/tasks/${task.id}`} className="flex items-start gap-3 rounded-xl px-3 py-2.5 transition-colors hover:bg-zinc-900">
      <span className="mt-0.5 shrink-0"><StatusIcon status={task.status} /></span>
      <span className="min-w-0 flex-1">
        <span className="block truncate text-sm font-medium text-zinc-100">{taskTitle(task)}</span>
        <span className={`mt-0.5 block truncate text-xs ${attention ? "text-amber-300" : failed ? "text-red-300" : "text-zinc-500"}`}>{line}</span>
      </span>
      <span className="flex shrink-0 items-center gap-1.5 pt-0.5 text-xs text-zinc-600">
        {task.origin_surface.startsWith("jarvis") && <Mic size={12} aria-label="Asked by voice" />}
        {relativeTime(task.finished_at ?? task.updated_at)}
      </span>
    </Link>
  );
}

/** Tasks that need the owner first, then running and queued work, then the rest by recency. */
function order(tasks: TaskSummary[]): TaskSummary[] {
  const rank = (task: TaskSummary) => ["waiting_for_input", "briefing"].includes(task.status) ? 0 : ACTIVE_TASK_STATUSES.has(task.status) ? 1 : 2;
  const time = (task: TaskSummary) => Date.parse(task.finished_at ?? task.updated_at) || 0;
  return [...tasks].sort((a, b) => rank(a) - rank(b) || time(b) - time(a));
}

/** The task list, dispatch and the worker pool; shared by the full app and the static companion. */
export function TasksScreen() {
  const [tasks, setTasks] = useState<TaskSummary[]>([]);
  const [goal, setGoal] = useState("");
  const [toolOverrides, setToolOverrides] = useState<ToolOverrides>();
  const [filter, setFilter] = useState<"active" | "all">("all");
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [workerStatus, setWorkerStatus] = useState("offline");
  const [pool, setPool] = useState<TaskPool | null>(null);
  const [poolActionPending, setPoolActionPending] = useState(false);

  const refresh = useCallback(async () => {
    try {
      const [nextTasks, worker, nextPool] = await Promise.all([listTasks(), getTaskWorkerHealth(), getTaskPool()]);
      setTasks(nextTasks);
      setWorkerStatus(worker.status);
      setPool(nextPool);
      setError(null);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Unable to load tasks");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), 4000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const active = useMemo(() => order(tasks.filter((task) => ACTIVE_TASK_STATUSES.has(task.status))), [tasks]);
  const finished = useMemo(() => order(tasks.filter((task) => !ACTIVE_TASK_STATUSES.has(task.status))), [tasks]);

  const create = async () => {
    const normalized = goal.trim();
    if (!normalized || submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      await dispatchTask({ goal: normalized, idempotency_key: createUuid(), origin_surface: "tasks_ui",
        ...(toolOverrides ? { execution_config: { tools: toolOverrides } } : {}) });
      setGoal("");
      setToolOverrides(undefined);
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Unable to dispatch task");
    } finally {
      setSubmitting(false);
    }
  };

  const controlPool = async (action: TaskPoolAction, workerId?: string) => {
    if (poolActionPending) return;
    if (action !== "repair_capacity" && !window.confirm(
      action === "restart_pool"
        ? "Restart all pool workers? Running tasks may be interrupted."
        : "Replace this worker? Its current task may be interrupted.",
    )) return;
    setPoolActionPending(true);
    setError(null);
    try {
      await controlTaskPool(action, `Requested from Tasks UI: ${action}`, workerId);
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Unable to control task pool");
    } finally {
      setPoolActionPending(false);
    }
  };

  const online = workerStatus === "online";
  const filterButton = (value: typeof filter, label: string) => (
    <button type="button" onClick={() => setFilter(value)} aria-pressed={filter === value}
      className={`rounded-md px-2.5 py-1 ${filter === value ? "bg-zinc-800 text-zinc-100" : "text-zinc-500 hover:text-zinc-300"}`}>{label}</button>
  );

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-col bg-zinc-950">
      <main className="min-h-0 min-w-0 flex-1 overflow-y-auto overflow-x-hidden px-4 py-5 md:px-6">
        <div className="mx-auto max-w-3xl space-y-5">
          <header className="flex items-center gap-3">
            <h1 className="text-lg font-semibold text-zinc-100">Tasks</h1>
            <div className="flex rounded-lg border border-zinc-800 p-0.5 text-xs">{filterButton("all", "All")}{filterButton("active", `Active${active.length ? ` · ${active.length}` : ""}`)}</div>
            {/* Worker pool details stay one click away; they are for fixing Jarvis, not for daily use. */}
            <details className="relative ml-auto text-xs">
              <summary className={`flex cursor-pointer list-none items-center gap-1.5 ${online ? "text-zinc-500" : "text-amber-300"}`}>
                <span className={`h-2 w-2 rounded-full ${online ? "bg-emerald-400" : "bg-amber-400"}`} />
                {online ? "Workers ready" : `Workers ${workerStatus}`}
              </summary>
              <div className="absolute right-0 z-10 mt-2 w-72 max-w-[calc(100vw-2rem)] space-y-2 rounded-xl border border-zinc-800 bg-zinc-900 p-3 text-zinc-400 shadow-xl">
                {pool && <p>{pool.enabled ? `${pool.busy}/${pool.max_busy} busy · ${pool.standby} standby · ${pool.starting} starting · ${pool.stale} stale · ${pool.queue_depth} queued${pool.saturated ? " · saturated" : ""}` : "Pool disabled"}</p>}
                {pool?.enabled && <div className="flex flex-wrap gap-2">
                  <button type="button" disabled={poolActionPending} onClick={() => void controlPool("repair_capacity")} className="rounded-lg border border-zinc-700 px-2 py-1 text-zinc-300 disabled:opacity-40">Repair capacity</button>
                  <button type="button" disabled={poolActionPending} onClick={() => void controlPool("restart_pool")} className="rounded-lg border border-amber-700/60 px-2 py-1 text-amber-200 disabled:opacity-40">Restart pool</button>
                </div>}
                {pool?.workers.map((worker) => <div key={worker.id} className="flex items-center justify-between gap-2">
                  <span>{worker.id.slice(0, 8)} · {worker.state}</span>
                  <button type="button" disabled={poolActionPending || worker.state === "retiring"} onClick={() => void controlPool("replace_worker", worker.id)} className="text-amber-300 disabled:opacity-40">Replace</button>
                </div>)}
              </div>
            </details>
          </header>

          <section className="space-y-2">
            <div className="flex items-end gap-2 rounded-2xl border border-zinc-800 bg-zinc-900 p-2 focus-within:border-zinc-600">
              <textarea value={goal} onChange={(event) => setGoal(event.target.value)} rows={1}
                onKeyDown={(event) => { if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); void create(); } }}
                placeholder="New task…"
                className="max-h-40 min-w-0 flex-1 resize-none bg-transparent px-2 py-1.5 text-sm text-zinc-100 outline-none [field-sizing:content]" />
              <button type="button" aria-label="Start task" onClick={() => void create()} disabled={!goal.trim() || submitting}
                className="rounded-xl bg-blue-600 p-2 text-white disabled:opacity-40">
                {submitting ? <Loader2 size={15} className="animate-spin" /> : <Send size={15} />}
              </button>
            </div>
            <div className="px-1 text-xs text-zinc-500"><TaskToolOverrides value={toolOverrides} onChange={setToolOverrides} /></div>
          </section>

          {error && <div className="rounded-xl border border-red-500/30 bg-red-500/10 px-4 py-3 text-sm text-red-200">{error}</div>}
          {loading ? (
            <div className="flex justify-center py-16 text-zinc-500"><Loader2 className="animate-spin" /></div>
          ) : (
            <div className="space-y-5">
              {active.length > 0 && <section>
                <h2 className="px-3 pb-1 text-xs font-medium text-zinc-500">Active</h2>
                {active.map((task) => <TaskRow key={task.id} task={task} />)}
              </section>}
              {filter === "all" && finished.length > 0 && <section>
                <h2 className="px-3 pb-1 text-xs font-medium text-zinc-500">Earlier</h2>
                {finished.map((task) => <TaskRow key={task.id} task={task} />)}
              </section>}
              {!active.length && (filter === "active" || !finished.length) && (
                <p className="py-16 text-center text-sm text-zinc-500">{tasks.length ? "Nothing running." : "No tasks yet."}</p>
              )}
            </div>
          )}
        </div>
      </main>
    </div>
  );
}
