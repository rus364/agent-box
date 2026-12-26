---
name: ab-interview
description: Resolve material ambiguity in a tracked task and save implementation-ready acceptance in the tracker.
---

# ab-interview

Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment.

1. Read the task, relevant comments, relations and code. Search older decisions or libraries only when they can answer an open question.
2. Ask one material question at a time, in dependency order. Offer only viable options and a recommendation; with one reasonable option, record it as an assumption. Use the user's language for question text, option explanations and recommendations. Test uncertain assumptions against facts and scenarios; do not interrogate obvious work.
3. Set priority from evidence (ab-tracker). Stop when the rest can safely be decided during implementation.
4. Update Goal, Context, Acceptance and Validation in the tracker language, preserving other text; summarize important decisions in a comment and explain changed scope and relations. Verify each reference `path#heading` and state its purpose. Preserve the reference heading and location, else add a section under Context. Never invent links.
5. Keep the plan in the tracker, not a repository database. After an accepted decision, propagate it with ab-sync (`agent-box workflow sync ID --event plan`). Approved work needs no second approval.
