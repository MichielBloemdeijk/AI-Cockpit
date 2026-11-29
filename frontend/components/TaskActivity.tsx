"use client";

import { Fragment, useState, type ReactNode } from "react";
import { Ban, CheckCircle2, ChevronRight, CircleHelp, Loader2, XCircle } from "lucide-react";

import { MarkdownContent } from "@/components/chat-message/MarkdownContent";
import type { ActivityGroup, ActivityItem, ActivityNote, TaskActivity as Activity } from "@/lib/task-activity";
import { groupSummary, changeTotals } from "@/lib/task-activity";

function Lines({ added, removed }: { added: number; removed: number }) {
  if (!added && !removed) return null;
  return <span className="shrink-0 font-mono text-[11px]"><span className="text-emerald-400">+{added}</span> <span className="text-red-400">−{removed}</span></span>;
}

/** The step as a short sentence; commands and paths in monospace. */
function StepLabel({ item }: { item: ActivityItem }) {
  const code = (text: string) => <span className="font-mono text-[11px]">{text}</span>;
  if (item.kind === "command") return <>Ran {code(item.label)}</>;
  if (item.kind === "edit") return <>Edited {code(item.label)}</>;
  if (item.kind === "read") return <>Read {code(item.label)}</>;
  if (item.kind === "subagent") return <>Subagent: {item.label}</>;
  return <>{item.label}</>;
}

function Step({ item }: { item: ActivityItem }) {
  const [open, setOpen] = useState(false);
  const totals = changeTotals([item]);
  const detail = item.detail.trim();
  return (
    <li className="relative">
      {/* The bullet sits on the group's left rule. */}
      <span className="absolute -left-[17px] top-[9px] flex h-[9px] w-[9px] items-center justify-center bg-zinc-950">
        {item.running
          ? <Loader2 size={9} className="animate-spin text-sky-400" />
          : <span className={`h-[5px] w-[5px] rounded-full ${item.failed ? "bg-red-400" : "bg-zinc-500"}`} />}
      </span>
      <button type="button" onClick={() => detail && setOpen(!open)} aria-expanded={detail ? open : undefined}
        className={`flex w-full min-w-0 items-center gap-2 py-1 text-left text-xs ${detail ? "hover:text-zinc-100" : "cursor-default"} ${item.failed ? "text-red-300" : "text-zinc-400"}`}>
        <span className="min-w-0 flex-1 truncate"><StepLabel item={item} /></span>
        {item.steps > 0 && <span className="shrink-0 text-[11px] text-zinc-600">{item.steps} steps</span>}
        {item.exitCode !== null && item.exitCode !== 0 && <span className="shrink-0 text-[11px] text-red-400">exit {item.exitCode}</span>}
        <Lines added={totals.added} removed={totals.removed} />
      </button>
      {open && <pre className="mb-1 max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-md bg-zinc-900 p-2 text-[11px] text-zinc-400">{detail}</pre>}
    </li>
  );
}

function Group({ group, live }: { group: ActivityGroup; live: boolean }) {
  const [open, setOpen] = useState(false);
  const totals = changeTotals(group.items);
  const running = group.items.findLast((item) => item.running);
  // While work goes on, only the current step shows under the collapsed line.
  const current = live ? running ?? group.items.at(-1) : running;
  const shown = open ? group.items : current ? [current] : [];
  return (
    <div>
      <button type="button" onClick={() => setOpen(!open)} aria-expanded={open}
        className="flex w-full min-w-0 items-center gap-1.5 py-0.5 text-left text-xs text-zinc-500 hover:text-zinc-300">
        <ChevronRight size={13} className={`shrink-0 transition-transform ${open ? "rotate-90" : ""}`} />
        <span className="min-w-0 flex-1 truncate">{groupSummary(group.items)}</span>
        <Lines added={totals.added} removed={totals.removed} />
      </button>
      {shown.length > 0 && (
        <ul className="ml-[6px] border-l border-zinc-700 pl-3">{shown.map((item) => <Step key={item.id} item={item} />)}</ul>
      )}
    </div>
  );
}

const LONG_MESSAGE = 600;

/** An agent message; a long one (a report, a draft) folds to its start. */
function Message({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const long = text.length > LONG_MESSAGE;
  return (
    <div className="text-sm leading-relaxed text-zinc-200">
      <div className={long && !open ? "relative max-h-40 overflow-hidden" : undefined}>
        <MarkdownContent content={text} />
        {long && !open && <div className="absolute inset-x-0 bottom-0 h-12 bg-gradient-to-t from-zinc-950" />}
      </div>
      {long && <button type="button" onClick={() => setOpen(!open)} className="mt-1 text-xs text-sky-400 hover:text-sky-300">{open ? "Show less" : "Show more"}</button>}
    </div>
  );
}

/** What the owner said: a follow-up or an answer to a question. */
function Said({ text, pending = false }: { text: string; pending?: boolean }) {
  return (
    <div className="ml-auto w-fit max-w-[85%]">
      <div className={`whitespace-pre-wrap rounded-2xl bg-zinc-800 px-3 py-2 text-sm text-zinc-100 [overflow-wrap:anywhere] ${pending ? "opacity-60" : ""}`}>{text}</div>
      {pending && <p className="mt-1 text-right text-xs text-zinc-500">Not read yet</p>}
    </div>
  );
}

const OUTCOME_ICONS = { success: CheckCircle2, warning: Ban, error: XCircle, info: CheckCircle2 };
const OUTCOME_TONES = { success: "text-emerald-400", warning: "text-amber-300", error: "text-red-300", info: "text-zinc-400" };

function Outcome({ note }: { note: ActivityNote }) {
  const Icon = OUTCOME_ICONS[note.tone];
  return <p className={`flex min-w-0 items-start gap-1.5 text-xs [overflow-wrap:anywhere] ${OUTCOME_TONES[note.tone]}`}><Icon size={13} className="mt-px shrink-0" />{note.text}</p>;
}

/** A task's work as messages and collapsible groups of steps, with change totals; `result` draws a published result where its turn ends. */
export function TaskActivity({ activity, running, result }: { activity: Activity; running: boolean; result?: (id: string) => ReactNode }) {
  const { entries, totals, lastTest } = activity;
  const lastGroup = entries.findLastIndex((entry) => entry.type === "group");
  return (
    <section className="space-y-3" aria-label="Activity">
      {(totals.files > 0 || lastTest) && (
        <div className="flex flex-wrap items-center gap-3 text-xs text-zinc-500">
          {totals.files > 0 && <span>{totals.files} {totals.files === 1 ? "file" : "files"} changed <Lines added={totals.added} removed={totals.removed} /></span>}
          {lastTest && <span className={lastTest.passed ? "text-emerald-400" : "text-red-300"} title={lastTest.label}>Tests {lastTest.passed ? "passed" : "failed"}</span>}
        </div>
      )}
      {entries.map((entry, index) => {
        switch (entry.type) {
          case "group": return <Group key={entry.id} group={entry} live={running && index === lastGroup && index === entries.length - 1} />;
          case "message": return <Message key={entry.id} text={entry.text} />;
          case "user":
          case "answer": return <Said key={entry.id} text={entry.text} pending={entry.pending} />;
          case "question": return <p key={entry.id} className="flex min-w-0 items-start gap-1.5 text-sm text-amber-200 [overflow-wrap:anywhere]"><CircleHelp size={15} className="mt-0.5 shrink-0" />{entry.text}</p>;
          case "system": return <p key={entry.id} className={`text-xs [overflow-wrap:anywhere] ${entry.tone === "warning" ? "text-amber-300/80" : "text-zinc-500"}`}>{entry.text}</p>;
          case "outcome": return <Outcome key={entry.id} note={entry} />;
          case "result": return <Fragment key={entry.id}>{result?.(entry.id)}</Fragment>;
        }
      })}
      {running && entries.at(-1)?.type !== "group" && (
        <p className="flex items-center gap-2 text-xs text-zinc-500"><Loader2 size={13} className="animate-spin" /> Working…</p>
      )}
      {!entries.length && !running && <p className="text-sm text-zinc-500">No activity yet.</p>}
    </section>
  );
}
