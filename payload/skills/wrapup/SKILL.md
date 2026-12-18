---
name: wrapup
description: Save a compact, repository-aware handover for a later session or another coding harness. Use when the user asks to wrap up, pause, preserve context, hand work from Claude Code to Codex or vice versa, or continue later without losing decisions and validation state.
---

# Wrap Up

1. Inspect the current repository state and any active spec. Do not rely only on conversation memory.
2. **Read the previous handover and integrate it.** `save` re-attaches unresolved
   Blockers/Pending you leave out, under an `### Inherited` marker, so nothing is lost
   silently. Every item carries an id (`[h-xxxxxx]`): keep it when you carry or
   reword an item, and the item stays one item.

   ```bash
   python3 <skill-dir>/../agent-handover/scripts/handover.py pending --cwd "$PWD"
   ```

   It prints each item with its id, age and number of automatic carries. Account for
   every one — untouched is not resolved:
   - **Still live and the next session must do it** -> repeat it with its id.
     Repeating is a decision, so it does not count as a carry; it does not reset the
     item's age either.
   - **Done** -> `Completed`, starting with the id or the item, evidence after it:
     `- [h-1a2b3c] rotate the API token: done, verified with curl 200`.
   - **Not for the next session** -> `Decisions`, with its destination after it:
     - Owner actions (log in, pay, decide, check a device) -> an issue or checklist item:
       `- [h-1a2b3c] <item>: moved to owner action <id>`.
     - Technical backlog -> its spec, or a dated `TODO` in the code.
     - Gotchas and environment facts -> the project's `AGENTS.md`.

   A line that only restates the item does not retire it: evidence or destination is
   what lets it out. Read-only; exit 3 means there is nothing to carry.

   **Pending is only what the next session must do.** `save` rejects the handover
   (exit 5, nothing written) when Blockers + Pending exceed 10 items, or when an
   item reaches its third automatic carry (`save` re-attached it because you left it
   out) or is older than 14 days since it was first saved, and lists which ones. Fix
   the payload and save again: close or move those items as above, or, if one is
   within the 14 days and still live, repeat it with its id. Never drop them to pass,
   they come back on their own.
3. Create a temporary Markdown payload with exactly these headings:

   ```markdown
   ## Objective
   ## Completed
   ## Decisions
   ## Files changed
   ## Validation
   ## Blockers
   ## Pending
   ## Next step
   ```

4. Keep the payload concise and operational. Never include credentials, tokens, `.env` values, full transcripts or large diffs.
5. Select `claude` when running in Claude Code, `codex` when running in Codex, and `other` otherwise.
6. Save through the shared backend next to this skill:

   ```bash
   python3 <skill-dir>/../agent-handover/scripts/handover.py save --agent <agent> --input <temporary-markdown> --cwd "$PWD"
   ```

   Keep the temporary payload until `save` succeeds: a rejected save writes nothing.

7. Report the returned path and whether there are blockers. The backend archives the
   previous handover rather than merging it — that is a safety net against overwriting,
   **not** a substitute for step 2, since nothing ever reads the archive back. If `save`
   warns that the archived handover carried more Blockers/Pending than the new one,
   go back to step 2 before reporting done.
