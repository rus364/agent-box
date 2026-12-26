---
name: ab-normalize
description: Normalize unmarked tasks in an already bound tracker project without cloning or reprocessing the marked backlog.
---

# ab-normalize

Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment.

ab-adopt runs these steps on a staging copy with `--adoption PATH` on every command. Do not invent requirements, implement, decompose, clone or rebind.

1. `agent-box tracker status` gives the bound scope. Mark its Done tasks at once: `tracker normalized --done [--project P] [--recursive]`. Find the rest with `tracker search --exclude-label ab:normalized` with that scope. Select by summaries. None left ends the pass. On a GitHub board first convert every draft (`tracker provider github drafts list`, `tracker provider github drafts convert ITEM`); PRs are not tasks.
2. Read each candidate with `tracker get ID --canonical-id` and skip it if already marked. Write Goal, Context, Acceptance and Validation from existing evidence in the tracker language; keep scope, other text, assignments and progress; add checklist items only when justified. Verify references as `path#heading` with purpose. Keep the existing heading and location, adding a section under Context only for evidenced references. Leave unresolved human decisions explicit, in Backlog for ab-interview.
3. Apply ab-tracker's relation and priority rules. Find candidates with `tracker search QUERY --include-done` (marked tasks included); read full text only for plausible ones. Repair evidenced links including inverse links involving candidates. Do not renormalize marked tasks or reprioritize the marked backlog. Ask before editing outside the tree.
4. Recheck the marker, apply via `tracker update ID --revision REV --description-file FILE`, journal substantial changes and verify fields and relations. Only then run `tracker normalized ID`, even with Backlog questions. Resume from live state without repeating saved edits or comments. Ask about material uncertainty.
5. `ab:normalized` means processed, not Ready or Done; `tracker normalized ID --undo` or removing the label requests another pass. Preserve other labels. Never rename or delete global labels. Report processed tasks and open decisions.
