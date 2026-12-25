---
name: ab-normalize
description: Normalize unmarked tasks in an already bound tracker project without cloning or reprocessing the marked backlog.
---

# ab-normalize

Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment.

ab-adopt runs these steps on a staging copy with `--adoption PATH` on every command. Do not invent requirements, implement, decompose, clone or rebind.

1. `tracker status` gives the bound scope. Mark its Done tasks at once: `tracker normalized --done [--project P] [--recursive]`. Find the rest with `tracker search --exclude-label ab:normalized` in that scope; none left ends the pass. On a GitHub board first convert every draft (`tracker provider github drafts list`, `drafts convert ITEM`); PRs are not tasks.
2. Read each candidate with `tracker get ID` and skip it if already marked. Write Goal, Context, Acceptance and Validation from existing evidence in the tracker language; keep scope, other text, assignments and progress; add checklist items only when justified. Keep evidenced reference documents as `path#heading` with purpose. Leave unresolved human decisions explicit, in Backlog for ab-interview.
3. Apply ab-tracker's relation and priority rules. Find candidates with `tracker search QUERY --include-done` (marked tasks included); read full text only for plausible ones. Do not renormalize marked tasks or reprioritize the marked backlog. Ask before editing outside the tree.
4. Journal substantial changes, read back the fields and relations, then run `tracker normalized ID` last, so a failed pass stays unmarked. Ask about material uncertainty.
5. `ab:normalized` means processed, not Ready or Done; `tracker normalized ID --undo` or removing the label requests another pass. Never rename or delete global labels. Report processed tasks and open decisions.
