"use client";

import Link from "@/components/CockpitLink";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { ArrowLeft, Ban, Bot, ChevronDown, ChevronRight, ExternalLink, FileCheck2, Loader2, RefreshCw, Send } from "lucide-react";

import { BriefCard } from "@/components/BriefCard";
import { MarkdownContent } from "@/components/chat-message/MarkdownContent";
import { QuestionCard } from "@/components/QuestionCard";
import { TaskActivity } from "@/components/TaskActivity";
import { TaskToolOverrides } from "@/components/TaskToolOverrides";
import type { ToolOverrides, TaskResultIntent } from "@/lib/api/tasks";
import { acknowledgePushDelivery } from "@/lib/api/push";
import { answerTaskQuestion, continueTask, controlTask, getTask, updateTaskBrief, type QuestionChoice, type TaskArtifact, type TaskDetail } from "@/lib/api/tasks";
import { modelUsed } from "@/lib/model-used";
import { taskActivity } from "@/lib/task-activity";
import { ACTIVE_TASK_STATUSES, RETRYABLE_TASK_STATUSES as RETRYABLE, relativeTime, taskStatusLabel, taskTitle } from "@/lib/task-status";

/** Text reports and app builds share a title and body; an app build also names the installed app. */
function textReport(artifact: TaskArtifact): { title: string; body: string; sources: number[]; app: string | null } | null {
  const envelope = artifact.content_json;
  if (artifact.artifact_type !== "workflow_result" || !envelope || !["text-report.v1", "app-build.v1", "app-review.v1"].includes(String(envelope.schema))) return null;
  const content = envelope.content;
  if (!content || typeof content !== "object" || Array.isArray(content)) return null;
  const value = content as Record<string, unknown>;
  if (typeof value.title !== "string" || typeof value.body !== "string" || !Array.isArray(value.source_event_sequences)) return null;
  const sources = value.source_event_sequences.filter((item): item is number => typeof item === "number" && Number.isInteger(item) && item > 0);
  const app = envelope.schema === "app-build.v1" && typeof value.slug === "string" ? value.slug : null;
  return { title: value.title, body: value.body, sources, app };
}

type Report = NonNullable<ReturnType<typeof textReport>>;

/** A published result as a card: a report, an app build or a linked file. */
function ResultCard({ artifact, report }: { artifact: TaskArtifact; report: Report | null }) {
  return (
    <article className="min-w-0 rounded-2xl border border-emerald-500/20 bg-emerald-500/5 p-4">
      <div className="text-xs font-medium uppercase tracking-wider text-emerald-300">{report ? "Workflow result" : artifact.artifact_type}</div>
      <h3 className="mt-1 text-sm font-medium text-zinc-100 [overflow-wrap:anywhere]">{report?.title || artifact.title || artifact.mime_type}</h3>
      {report && <div className="mt-3 text-sm leading-relaxed text-zinc-300"><MarkdownContent content={report.body} /></div>}
      {report?.app && <Link href={`/apps/${encodeURIComponent(report.app)}`} className="mt-3 inline-flex items-center gap-1 text-sm text-sky-400"><ExternalLink size={14} /> Open app</Link>}
      {report && report.sources.length > 0 && <p className="mt-3 text-xs text-zinc-500">Task evidence: {report.sources.map((source) => `#${source}`).join(", ")}</p>}
      {!report && artifact.content_text && <pre className="mt-3 whitespace-pre-wrap font-sans text-sm text-zinc-300 [overflow-wrap:anywhere]">{artifact.content_text}</pre>}
      {artifact.uri && <a href={artifact.uri} className="mt-2 block break-all text-xs text-blue-400">{artifact.uri}</a>}
    </article>
  );
}

/** An earlier result folds to one line at the end of its turn; it opens to its card. */
function EarlierResult({ artifact, report }: { artifact: TaskArtifact; report: Report | null }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="min-w-0">
      <button type="button" onClick={() => setOpen(!open)} aria-expanded={open}
        className="flex w-full min-w-0 items-center gap-1.5 py-0.5 text-left text-xs text-zinc-500 hover:text-zinc-300">
        <ChevronRight size={13} className={`shrink-0 transition-transform ${open ? "rotate-90" : ""}`} />
        <FileCheck2 size={13} className="shrink-0 text-emerald-400/70" />
        <span className="min-w-0 flex-1 truncate">Result: {report?.title || artifact.title || artifact.mime_type}</span>
        <span className="shrink-0 text-[11px] text-zinc-600">{relativeTime(artifact.created_at)}</span>
      </button>
      {open && <div className="mt-2"><ResultCard artifact={artifact} report={report} /></div>}
    </div>
  );
}

/** One task's history, controls and follow-ups; shared by the full app and the static companion. */
export function TaskDetailScreen({ taskId }: { taskId: string }) {
  const [task, setTask] = useState<TaskDetail | null>(null);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [linkedQuestionId, setLinkedQuestionId] = useState<string | null>(null);
  const [followup, setFollowup] = useState("");
  const [toolOverrides, setToolOverrides] = useState<ToolOverrides>();
  const [resultMode, setResultMode] = useState<"answer" | "update" | "new">("answer");
  const [selectedResultId, setSelectedResultId] = useState("");
  const [immediateStop, setImmediateStop] = useState(false);
  const [detailsOpen, setDetailsOpen] = useState(false);
  const lastSequence = useRef(0);

  useEffect(() => {
    const query = new URLSearchParams(window.location.search);
    setLinkedQuestionId(query.get("question"));
    const deliveryId = query.get("delivery");
    if (deliveryId) void acknowledgePushDelivery(deliveryId, "opened");
  }, []);

  useEffect(() => {
    if (!task || !linkedQuestionId) return;
    document.getElementById(`question-${linkedQuestionId}`)?.scrollIntoView({
      behavior: "smooth",
      block: "center",
    });
  }, [linkedQuestionId, task]);

  const refresh = useCallback(async () => {
    try {
      // After the first load only new events come back; they extend the ones already shown.
      const next = await getTask(taskId, lastSequence.current);
      setTask((previous) => {
        const known = new Set(previous?.events.map((event) => event.id));
        const events = [...(previous?.events ?? []), ...next.events.filter((event) => !known.has(event.id))];
        return { ...next, events };
      });
      lastSequence.current = Math.max(lastSequence.current, ...next.events.map((event) => event.sequence));
      setError(null);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Unable to load task");
    } finally {
      setLoading(false);
    }
  }, [taskId]);

  const active = task ? ACTIVE_TASK_STATUSES.has(task.status) : true;
  useEffect(() => {
    void refresh();
  }, [refresh]);
  useEffect(() => {
    // Running work is followed closely; finished tasks are only checked now and then.
    const timer = window.setInterval(() => void refresh(), active ? 1000 : 5000);
    return () => window.clearInterval(timer);
  }, [refresh, active]);

  const events = task?.events;
  const turns = task?.turns;
  const questions = task?.questions;
  const artifacts = task?.artifacts;
  const openQuestions = useMemo(() => (questions ?? []).filter((question) => question.state === "asked"), [questions]);
  // The agent's messages already say what a plain result says; only show it when it said nothing.
  const answered = useMemo(() => (events ?? []).some((event) => {
    const item = event.payload?.item as { type?: unknown; text?: unknown } | undefined;
    return event.event_type === "agent.native.item" && item?.type === "agentMessage" && typeof item.text === "string" && Boolean(item.text.trim());
  }), [events]);
  // Published records are linked at the top; reports, files and an unsaid plain answer close the turn that made them.
  const results = useMemo(() => (artifacts ?? []).flatMap((artifact) => {
    const report = textReport(artifact);
    const shown = report || artifact.uri || (artifact.artifact_type === "result" && !answered && artifact.content_text);
    return shown ? [{ artifact, report }] : [];
  }), [artifacts, answered]);
  const activity = useMemo(() => {
    const sequences = new Map((events ?? []).map((event) => [event.id, event.sequence]));
    const placed = results.map(({ artifact }) => ({ id: artifact.id,
      sequence: (artifact.source_task_event_id && sequences.get(artifact.source_task_event_id)) || null }));
    const all = taskActivity(events ?? [], turns ?? [], placed);
    // An open question shows as its answer card below, not also as a line in the stream.
    const open = new Set(openQuestions.map((question) => question.source_task_event_id));
    return { ...all, entries: all.entries.filter((entry) => entry.type !== "question" || !open.has(entry.id)) };
  }, [events, turns, results, openQuestions]);
  // Only the latest result is open; earlier ones (often older versions of it) fold to a line.
  const latestResult = results.findLast(({ artifact, report }) => report || artifact.uri)?.artifact.id;
  const renderResult = (id: string) => {
    const shown = results.find(({ artifact }) => artifact.id === id);
    if (!shown) return null;
    const { artifact, report } = shown;
    if (!report && !artifact.uri) return <p className="whitespace-pre-wrap text-sm leading-relaxed text-zinc-200 [overflow-wrap:anywhere]">{artifact.content_text}</p>;
    return id === latestResult ? <ResultCard artifact={artifact} report={report} /> : <EarlierResult artifact={artifact} report={report} />;
  };
  const harness = task?.attempts.findLast((attempt) => attempt.agent_runtime_reference)?.agent_runtime_reference?.split(":")[0];
  const used = modelUsed(task?.attempts ?? []);
  const supportsAnswer = task?.follow_up_answer_supported ?? true;
  const effectiveResultMode = resultMode === "answer" && !supportsAnswer ? "update" : resultMode;

  const act = async (action: string, parameters: Record<string, unknown> = {}) => {
    if (busy || !task) return;
    let reason: string | undefined;
    if (action === "retry" && task.retry_requires_change_acknowledgement) {
      reason = window.prompt(
        "A shared directory changed while this task was paused. Review its current state, then explain why retrying is safe:",
      )?.trim();
      if (!reason) return;
      parameters = { ...parameters, accept_resource_changes: true };
    }
    if (["cancel", "restart_from_beginning"].includes(action) && !window.confirm(
      action === "cancel" ? "Cancel this task?" : "Restart from the beginning in a new workspace generation?",
    )) return;
    setBusy(true);
    setError(null);
    try {
      await controlTask(taskId, action, parameters, task.current_run_id, task.control_revision, reason);
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : `Unable to ${action} task`);
    } finally {
      setBusy(false);
    }
  };

  const submitFollowup = async () => {
    const content = followup.trim();
    if (!content || busy) return;
    setBusy(true);
    setError(null);
    try {
      // While it works, a plain message reaches the running turn.
      const selected = active ? undefined : task?.results?.find(result => result.result_id === selectedResultId) || task?.results?.[0];
        // An update applies to the record as it is when the follow-up is admitted.
        const result: TaskResultIntent | undefined = selected ? (effectiveResultMode === "new" ? { mode: "new" } : effectiveResultMode === "answer" ?
            { mode: "answer", result_id: selected.result_id } :
            { mode: "update", result_id: selected.result_id }) : undefined;
        if (toolOverrides && !active) await continueTask(taskId, content, result, { tools: toolOverrides });
        else if (result) await continueTask(taskId, content, result);
        else await continueTask(taskId, content);
        setFollowup("");
        setToolOverrides(undefined);
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Unable to continue task");
    } finally {
      setBusy(false);
    }
  };

  const changeBrief = async (change: { brief?: string; start?: boolean }) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await updateTaskBrief(taskId, change);
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Unable to change the brief");
    } finally {
      setBusy(false);
    }
  };

  const answer = async (questionId: string, content: string | QuestionChoice[]) => {
    if ((typeof content === "string" && !content.trim()) || busy) return;
    setBusy(true);
    try {
      await answerTaskQuestion(taskId, questionId, content);
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Unable to answer question");
    } finally {
      setBusy(false);
    }
  };

  if (loading) return <div className="flex h-full items-center justify-center text-zinc-500"><Loader2 className="animate-spin" /></div>;

  const controlPending = busy || Boolean(task?.pending_control_id);
  // What needs the owner's attention stays in view; the rest is behind Details.
  const notices = task ? [
    task.cancellation_requested_at && task.status === "running" ? "Cancellation requested; waiting for the worker to exit safely." : null,
    task.worker_health.status !== "online" && ACTIVE_TASK_STATUSES.has(task.status) ? `Worker ${task.worker_health.status}` : null,
    task.status_reason,
  ].filter((notice): notice is string => Boolean(notice)) : [];
  const fact = (label: string, value: ReactNode) => (
    <div className="flex min-w-0 items-baseline gap-1.5"><dt className="text-zinc-500">{label}</dt><dd className="min-w-0 text-zinc-200 [overflow-wrap:anywhere]">{value}</dd></div>
  );

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-col bg-zinc-950">
      <header className="border-b border-zinc-800 bg-zinc-900 px-2 py-2 md:px-6 md:py-3">
        <div className="mx-auto flex max-w-4xl items-center gap-2 md:gap-3">
          <Link href="/tasks" aria-label="Back to tasks" className="shrink-0 rounded-lg p-2 text-zinc-400 hover:bg-zinc-800 hover:text-white"><ArrowLeft size={17} /></Link>
          <Bot size={18} className="hidden shrink-0 text-blue-400 sm:block" />
          <div className="min-w-0 flex-1">
            <h1 className="truncate text-sm font-semibold text-zinc-100" title={task?.id}>{task ? taskTitle(task) : "Task"}</h1>
            {task && (
              <button type="button" onClick={() => setDetailsOpen(!detailsOpen)} aria-expanded={detailsOpen} aria-controls="task-details"
                className="mt-0.5 flex max-w-full items-center gap-1 text-xs text-zinc-500 hover:text-zinc-300">
                <span className="truncate first-letter:uppercase">
                  {taskStatusLabel(task)}{task.queue_position ? ` · #${task.queue_position} in queue` : ""} · {relativeTime(task.created_at)}
                </span>
                <span className="shrink-0">· Details</span>
                <ChevronDown size={12} className={`shrink-0 transition-transform ${detailsOpen ? "rotate-180" : ""}`} />
              </button>
            )}
          </div>
          {task && task.status === "paused" && <button onClick={() => void act("resume")} disabled={busy} className="shrink-0 rounded-xl bg-blue-600 px-3 py-2 text-xs text-white disabled:opacity-40">Resume</button>}
          {task && ACTIVE_TASK_STATUSES.has(task.status) && (
            <button onClick={() => void act("cancel", { immediate: true })} disabled={controlPending} className="flex shrink-0 items-center gap-1.5 rounded-xl border border-red-500/30 px-3 py-2 text-xs text-red-300 disabled:opacity-40"><Ban size={13} /> Cancel</button>
          )}
          {task && RETRYABLE.has(task.status) && (
            <button onClick={() => void act("retry")} disabled={busy} className="flex shrink-0 items-center gap-1.5 rounded-xl bg-blue-600 px-3 py-2 text-xs text-white disabled:opacity-40"><RefreshCw size={13} /> Retry</button>
          )}
        </div>
        {task && detailsOpen && (
          <section id="task-details" aria-label="Task details" className="mx-auto mt-2 max-w-4xl space-y-2.5 border-t border-zinc-800 px-2 pt-2.5 text-xs">
            <dl className="flex flex-wrap gap-x-5 gap-y-1.5">
              {harness && fact("Agent", <><span className="capitalize">{harness}</span>{task.attempts.length > 1 ? ` · ${task.attempts.length} attempts` : ""}</>)}
              {used && fact("Model", <>{used.model}{used.tokens && <span className="text-zinc-500"> · {used.tokens}</span>}</>)}
              {fact("Importance", <select value={task.importance} disabled={busy} onChange={(event) => void act("set_importance", { importance: event.target.value })} className="rounded bg-transparent text-zinc-200"><option value="low">Low</option><option value="normal">Normal</option><option value="high">High</option></select>)}
            </dl>
            {(task.status === "running" || RETRYABLE.has(task.status) || task.origin_conversation_id) && (
              <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
                {task.status === "running" && <>
                  <button onClick={() => void act("yield", { immediate: immediateStop })} disabled={controlPending} className="rounded-lg border border-zinc-700 px-2.5 py-1 text-zinc-200 disabled:opacity-40">Yield</button>
                  <button onClick={() => void act("suspend", { immediate: immediateStop })} disabled={controlPending} className="rounded-lg border border-zinc-700 px-2.5 py-1 text-zinc-200 disabled:opacity-40">Suspend</button>
                  <label className="flex items-center gap-1.5 text-zinc-400"><input type="checkbox" checked={immediateStop} onChange={(event) => setImmediateStop(event.target.checked)} />Stop immediately</label>
                </>}
                {(task.status === "running" || RETRYABLE.has(task.status)) && <button onClick={() => void act("restart_from_beginning", { immediate: true })} disabled={controlPending} className="flex items-center gap-1.5 text-amber-300 disabled:opacity-40"><RefreshCw size={13} /> Restart from beginning</button>}
                {task.origin_conversation_id && (
                  <Link href={`/chat?conversation=${task.origin_conversation_id}`} className="inline-flex items-center gap-1.5 text-blue-400 hover:text-blue-300">
                    Open related conversation <ExternalLink size={12} />
                  </Link>
                )}
              </div>
            )}
            {task.targets.length > 0 && (
              <div className="space-y-1 break-all text-zinc-400">
                <div className="text-zinc-500">Targets</div>
                {task.targets.map((target) => <div key={target.id}><span className="text-zinc-500">{target.resource_type}</span> · {target.resource_key} {target.mutable ? "(mutable)" : ""}</div>)}
              </div>
            )}
          </section>
        )}
      </header>

      <main className="min-h-0 min-w-0 flex-1 overflow-y-auto overflow-x-hidden p-4 md:p-6">
        <section className="mx-auto min-w-0 max-w-4xl space-y-3">
          {notices.map((notice) => <p key={notice} className="rounded-lg bg-amber-500/10 px-3 py-2 text-xs text-amber-200 [overflow-wrap:anywhere]">{notice}</p>)}
          {Boolean(task?.results?.length) && <div className="flex min-w-0 flex-wrap gap-2">
            {task?.results?.map(result => <Link key={result.result_id} href={result.url} className="inline-flex min-w-0 max-w-full items-center gap-1.5 rounded-full border border-sky-500/30 bg-sky-500/10 px-3 py-1 text-sm text-sky-300 hover:bg-sky-500/20"><ExternalLink size={13} className="shrink-0" /> <span className="truncate">{result.title}</span></Link>)}
          </div>}
          {/* While briefing nothing runs yet: the brief is the whole page, and changes go through it. */}
          {task?.status === "briefing"
            ? <BriefCard brief={task.goal} busy={busy} onSave={(brief) => void changeBrief({ brief })} onStart={() => void changeBrief({ start: true })} />
            : <TaskActivity activity={activity} running={task?.status === "running"} result={renderResult} />}
          {openQuestions.map((question) => (
            <QuestionCard key={question.id} question={question} busy={busy} highlighted={linkedQuestionId === question.id}
              onAnswer={(content) => void answer(question.id, content)} />
          ))}
          {task?.terminal_summary && !activity.entries.some((entry) => entry.type === "outcome") && (
            <p className="text-sm text-zinc-300 [overflow-wrap:anywhere]">{task.terminal_summary}</p>
          )}
          <section className={`space-y-2 pt-2 ${task?.status === "briefing" ? "hidden" : ""}`}>
            <div className="flex items-end gap-2 rounded-2xl border border-zinc-800 bg-zinc-900 p-2 focus-within:border-zinc-600">
              <textarea value={followup} onChange={(event) => setFollowup(event.target.value)} rows={1}
                onKeyDown={(event) => { if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); void submitFollowup(); } }}
                className="max-h-40 min-w-0 flex-1 resize-none bg-transparent px-2 py-1.5 text-sm text-zinc-100 outline-none [field-sizing:content]" placeholder={active ? "Message the agent…" : "Add a follow-up…"} />
              <button aria-label="Send follow-up" onClick={() => void submitFollowup()} disabled={busy || !followup.trim()} className="rounded-xl bg-blue-600 p-2 text-white disabled:opacity-40"><Send size={15} /></button>
            </div>
            <div className="flex min-w-0 flex-wrap items-center gap-x-4 gap-y-2 px-1 text-xs text-zinc-500">
              {/* While it works a message goes into the running turn; result and tool choices start a run of their own. */}
              {!active && Boolean(task?.results?.length) && <>
                <select aria-label="Follow-up result intent" value={effectiveResultMode} onChange={event => setResultMode(event.target.value as typeof resultMode)} className="bg-transparent text-zinc-400">
                  {supportsAnswer && <option value="answer">Answer only</option>}
                  <option value="update">Edit result</option>
                  <option value="new">New result</option>
                </select>
                {effectiveResultMode !== "new" && (task?.results?.length ?? 0) > 1 && <select aria-label="Selected result" value={selectedResultId || task?.results?.[0]?.result_id} onChange={event => setSelectedResultId(event.target.value)} className="min-w-0 max-w-full bg-transparent text-zinc-400">
                  {task?.results?.map(result => <option key={result.result_id} value={result.result_id}>{result.title}</option>)}
                </select>}
              </>}
              {!active && <TaskToolOverrides value={toolOverrides} onChange={setToolOverrides} />}
            </div>
          </section>
          {error && <div className="rounded-xl border border-red-500/30 bg-red-500/10 px-4 py-3 text-sm text-red-200">{error}</div>}
        </section>
      </main>
    </div>
  );
}
