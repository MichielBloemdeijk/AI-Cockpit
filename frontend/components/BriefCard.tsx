"use client";

import { useState } from "react";
import { Check, Pencil, Play } from "lucide-react";

import { MarkdownContent } from "@/components/chat-message/MarkdownContent";

/** A build's brief while it is worked out: the request, what it will build, then go. */
export function BriefCard({ brief, busy, onSave, onStart }: {
  brief: string;
  busy: boolean;
  onSave: (brief: string) => void;
  onStart: () => void;
}) {
  const [draft, setDraft] = useState<string | null>(null);
  const [request, ...rest] = brief.split("\n");
  const body = rest.join("\n").trim();

  return (
    <section aria-label="Brief" className="rounded-2xl border border-sky-500/25 bg-sky-500/5 p-4">
      <div className="text-xs font-medium uppercase tracking-wider text-sky-300">Brief</div>
      {draft === null ? (
        <>
          <p className="mt-1 text-sm font-medium text-zinc-100">{request}</p>
          {body && <div className="mt-2 text-sm text-zinc-300"><MarkdownContent content={body} /></div>}
          <p className="mt-3 text-xs text-zinc-500">Nothing is built until you start it. Tell Jarvis what to change, or edit it here.</p>
        </>
      ) : (
        <textarea aria-label="Edit brief" value={draft} onChange={(event) => setDraft(event.target.value)} rows={6}
          className="mt-2 w-full resize-y rounded-lg border border-zinc-700 bg-zinc-950 px-3 py-2 text-sm text-zinc-100 outline-none focus:border-sky-500" />
      )}
      <div className="mt-3 flex flex-wrap justify-end gap-2">
        {draft === null ? (
          <button type="button" onClick={() => setDraft(brief)} disabled={busy}
            className="flex items-center gap-1.5 rounded-lg border border-zinc-700 px-3 py-1.5 text-sm text-zinc-300 disabled:opacity-40"><Pencil size={13} /> Edit</button>
        ) : (
          <button type="button" onClick={() => { onSave(draft); setDraft(null); }} disabled={busy || !draft.trim()}
            className="flex items-center gap-1.5 rounded-lg border border-zinc-700 px-3 py-1.5 text-sm text-zinc-300 disabled:opacity-40"><Check size={13} /> Save</button>
        )}
        <button type="button" onClick={onStart} disabled={busy || draft !== null}
          className="flex items-center gap-1.5 rounded-lg bg-sky-600 px-3 py-1.5 text-sm text-white disabled:opacity-40"><Play size={13} /> Start building</button>
      </div>
    </section>
  );
}
