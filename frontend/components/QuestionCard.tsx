"use client";

import { useState } from "react";
import { Check, CircleHelp, Send, ShieldQuestion } from "lucide-react";

import type { QuestionChoice, QuestionItem, TaskQuestion } from "@/lib/api/tasks";

type Answer = string | QuestionChoice[];

/** The worker's open question, answered in place: one tap for a single choice, otherwise pick and send. */
export function QuestionCard({ question, busy, highlighted, onAnswer }: {
  question: TaskQuestion;
  busy: boolean;
  highlighted: boolean;
  onAnswer: (answer: Answer) => void;
}) {
  const items: QuestionItem[] = question.questions?.length ? question.questions : [{ question: question.question }];
  const [choices, setChoices] = useState<QuestionChoice[]>(() => items.map(() => ({ selected: [] })));
  const frame = `rounded-2xl border p-4 ${highlighted ? "border-amber-300 ring-2 ring-amber-300/30" : "border-amber-500/30"} bg-amber-500/5`;

  if (question.permission) return (
    <section id={`question-${question.id}`} className={frame}>
      <p className="flex min-w-0 items-center gap-1.5 text-sm text-zinc-100 [overflow-wrap:anywhere]"><ShieldQuestion size={16} className="shrink-0 text-amber-300" /><span className="min-w-0">{question.question}</span></p>
      <pre className="mt-3 max-h-72 overflow-auto whitespace-pre-wrap rounded-lg bg-zinc-950 p-3 text-xs text-zinc-300">{JSON.stringify(question.permission.arguments, null, 2)}</pre>
      <div className="mt-3 flex flex-wrap gap-2">
        <button onClick={() => onAnswer("approve")} disabled={busy} className="rounded-lg bg-amber-500 px-4 py-2 text-sm text-zinc-950 disabled:opacity-40">Approve this action</button>
        {question.permission.kind === "browser_submit" && <button onClick={() => onAnswer("Always for this site")} disabled={busy} className="rounded-lg border border-amber-500/60 px-4 py-2 text-sm text-amber-200 disabled:opacity-40">Always for this site</button>}
        <button onClick={() => onAnswer("deny")} disabled={busy} className="rounded-lg border border-zinc-600 px-4 py-2 text-sm disabled:opacity-40">Deny</button>
      </div>
    </section>
  );

  const oneTap = items.length === 1 && Boolean(items[0].options?.length) && !items[0].multi_select;
  const set = (index: number, change: (choice: QuestionChoice) => QuestionChoice) =>
    setChoices((current) => current.map((choice, at) => at === index ? change(choice) : choice));
  const pick = (index: number, item: QuestionItem, label: string) => {
    if (oneTap) return onAnswer([{ selected: [label] }]);
    set(index, (choice) => ({
      ...choice,
      selected: item.multi_select
        ? (choice.selected.includes(label) ? choice.selected.filter((value) => value !== label) : [...choice.selected, label])
        : (choice.selected[0] === label ? [] : [label]),
    }));
  };
  const complete = choices.every((choice) => choice.selected.length || choice.other?.trim());
  // A question without options is answered in words, which keeps the agent's reading unchanged.
  const send = () => items.length === 1 && !items[0].options?.length ? onAnswer(choices[0].other?.trim() ?? "") : onAnswer(choices);

  return (
    <section id={`question-${question.id}`} className={frame}>
      {!question.blocking && <p className="mb-3 text-xs text-zinc-500">It continues with its recommendation until you answer.</p>}
      <div className="space-y-4">
        {items.map((item, index) => (
          <div key={index}>
            <p className="flex min-w-0 items-start gap-1.5 text-sm text-zinc-100 [overflow-wrap:anywhere]">
              <CircleHelp size={16} className="mt-0.5 shrink-0 text-amber-300" />
              <span className="min-w-0">{item.header && items.length > 1 && <span className="mr-1.5 text-xs font-medium uppercase tracking-wide text-amber-300/80">{item.header}</span>}{item.question}</span>
            </p>
            {item.options?.length ? (
              <div className="mt-2 grid gap-1.5 sm:grid-cols-2">
                {item.options.map((option, at) => {
                  const chosen = choices[index].selected.includes(option.label);
                  return (
                    <button key={option.label} type="button" disabled={busy} onClick={() => pick(index, item, option.label)} aria-pressed={chosen}
                      className={`flex items-start gap-2 rounded-xl border px-3 py-2 text-left text-sm disabled:opacity-40 ${chosen ? "border-amber-400 bg-amber-500/15" : "border-zinc-700 hover:border-zinc-500"}`}>
                      <span className={`mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center ${item.multi_select ? "rounded" : "rounded-full"} border ${chosen ? "border-amber-400 bg-amber-400 text-zinc-950" : "border-zinc-600"}`}>{chosen && <Check size={11} />}</span>
                      <span className="min-w-0">
                        <span className="text-zinc-100">{option.label}</span>{at === 0 && <span className="ml-1.5 text-xs text-zinc-500">recommended</span>}
                        {option.description && <span className="block text-xs text-zinc-500">{option.description}</span>}
                      </span>
                    </button>
                  );
                })}
              </div>
            ) : null}
            {!oneTap && (
              <input value={choices[index].other ?? ""} placeholder={item.options?.length ? "Or say something else…" : "Your answer…"}
                onChange={(event) => set(index, (choice) => ({ ...choice, other: event.target.value }))}
                onKeyDown={(event) => { if (event.key === "Enter" && complete && !busy) send(); }}
                className="mt-2 w-full rounded-lg border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-100 outline-none focus:border-amber-500" />
            )}
          </div>
        ))}
      </div>
      {oneTap
        ? <OwnWords busy={busy} onSend={(text) => onAnswer(text)} />
        : <div className="mt-3 flex justify-end"><button type="button" aria-label="Answer task question" onClick={send} disabled={busy || !complete} className="flex items-center gap-1.5 rounded-lg bg-amber-500 px-3 py-1.5 text-sm text-zinc-950 disabled:opacity-40"><Send size={14} /> Answer</button></div>}
    </section>
  );
}

/** For a one-tap question: the owner can still answer in their own words. */
function OwnWords({ busy, onSend }: { busy: boolean; onSend: (text: string) => void }) {
  const [text, setText] = useState("");
  return (
    <div className="mt-2 flex gap-2">
      <input value={text} onChange={(event) => setText(event.target.value)} placeholder="Or say something else…"
        onKeyDown={(event) => { if (event.key === "Enter" && text.trim() && !busy) onSend(text.trim()); }}
        className="min-w-0 flex-1 rounded-lg border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-100 outline-none focus:border-amber-500" />
      {text.trim() && <button type="button" aria-label="Answer task question" onClick={() => onSend(text.trim())} disabled={busy} className="rounded-lg bg-amber-500 px-3 text-zinc-950 disabled:opacity-40"><Send size={14} /></button>}
    </div>
  );
}
