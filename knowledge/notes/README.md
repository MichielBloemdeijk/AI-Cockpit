# Knowledge notes

Facts Jarvis keeps about the owner, their world and Jarvis itself, as plain
Markdown that the owner and Jarvis's workers read and edit (plan 19,
`docs/jarvis-tasks/19-workers-that-keep-going.md`).

- `../owner.md`: the short owner profile every task worker gets in full.
- `notes/<topic>.md`: one topic per note. Workers find notes by searching;
  a task gets the notes whose title or summary matches its request.

Both are personal and ignored by git; only this README is tracked.

## Format

```markdown
---
title: Library in Stein
summary: Bibliotheek Stein, Heerstraat Centrum 38; hours and phone.
---

- Opening hours (checked 2026-11-22): ...
```

Keep the summary to one line: it is what a task sees before opening the note.
Add a date to facts that change.
