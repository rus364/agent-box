"""External adoption edges are best effort, never a reason to rewrite backup.

Only the live graph determines preservation. Journal comparison below avoids
reposting an identical explanation; it never decides whether a relation exists.
Comment failures describe the current apply attempt, not persisted history.
"""
from dataclasses import replace
from functools import cache

from . import vikunja_api as api
from .core import TrackerError, blocking_reasons


AUTOMATIC = {"related", "duplicateof", "duplicates", "precedes", "follows", "blocked"}
REASONS = {
    "parenttask": "Parent and subtask must belong to the same project in agent-box.",
    "subtask": "Parent and subtask must belong to the same project in agent-box.",
    "blocking": "Adding staging as another blocker would change the external task's workflow.",
    "copiedfrom": "Changing historical copy provenance needs a human decision.",
    "copiedto": "Changing historical copy provenance needs a human decision.",
}


def read_task(client, targets, ident):
    """Clone checks share the raw relation data only until the next write."""
    if ident not in targets:
        targets[ident] = client.get(f"/tasks/{ident}")
    return targets[ident]


def contains(task, kind, other):
    return str(other) in {str(t["id"]) for t in (task.get("related_tasks") or {}).get(kind, [])}


def resolution_options(kind):
    if kind in {"parenttask", "subtask"}:
        return ("Agree on the task/project structure, choose a non-hierarchical relation, "
                "or keep the hierarchy only on the original task.")
    if kind == "blocking":
        return ("Agree with the project owners on the impact on the external workflow, "
                "choose another relation type, or keep the blocker only on the original task.")
    if kind in {"copiedfrom", "copiedto"}:
        return "Review the historical provenance with the project owners or keep it only on the original task."
    if kind not in AUTOMATIC:
        return "Review this unsupported relation with the project owners or keep it only on the original task."
    return "Check access and add the relation manually, agree on a suitable relation type, or leave it on the original task."


def preserve(adapter, relations, apply=False, *, targets=None):
    client, results = adapter.client, []
    targets = targets or {}
    get = cache(adapter.get)

    def invalidate():
        # A lost response can still mean both endpoints changed.
        targets.clear()
        get.cache_clear()

    for relation in relations:
        source, target, kind, other = (relation[key] for key in ("task", "staging", "kind", "other"))
        row = {"task": source, "staging": target, "kind": kind, "other": other}
        reason = REASONS.get(kind, "Unsupported relation type.") if kind not in AUTOMATIC else ""
        current = read_task(client, targets, target) if target else None
        if current and contains(current, kind, other):
            row["status"] = "manual" if reason else "preserved"
        elif not target:
            row["status"] = "skipped" if reason else "planned"
        else:
            row["status"] = "skipped" if reason else "missing"
            if not reason:
                try:
                    read_task(client, targets, other)
                except api.APIError as exc:
                    reason = str(exc)
                    client.get(f"/tasks/{target}")
                if not reason and kind == "blocked":
                    task = get(target)
                    proposed = replace(task, blockers=[*task.blockers, other])
                    reasons = blocking_reasons(proposed, get)
                    reason = "; ".join(item for item in reasons if "cycle" in item or "cannot be verified" in item)
                if not reason and apply:
                    confirmed = None
                    try:
                        if kind == "blocked":
                            # The receipt authorizes this staging edge across the normal binding boundary.
                            confirmed = adapter._relate(current, "blocked-by", other, get=get)
                        else:
                            client.post(f"/tasks/{target}/relations",
                                        {"other_task_id": int(other), "relation_kind": kind})
                    except TrackerError as exc:
                        reason = str(exc)
                    invalidate()
                    if confirmed is not None:
                        targets[target] = confirmed.raw
                    # A lost POST response may still have committed. Failure to
                    # read staging is fatal, unlike rejection of one relation.
                    if contains(read_task(client, targets, target), kind, other):
                        row["status"], reason = "preserved", ""
                    elif not reason:
                        reason = "The provider did not confirm the relation."
        if target and row["status"] != "preserved" and apply:
            explanation = reason or "This external relation could not be preserved automatically."
            presence = "The relation is already present on staging and still needs review. " if row["status"] == "manual" else ""
            message = (f"Adoption: source task #{source} has a {kind} relation to task #{other}. "
                       f"{explanation} {presence}The original relation is unchanged. "
                       f"{resolution_options(kind)}")
            try:
                if not any((comment.get("comment") or "").strip() == message for comment in adapter.comments(target)):
                    invalidate()
                    adapter._post_comment(target, message)
            except TrackerError as exc:
                row["comment_warning"] = str(exc)
                client.get(f"/tasks/{target}")
        if row["status"] != "preserved":
            row["warning"] = reason or "External relation is not yet present on staging."
        elif kind in {"blocking", "blocked"}:
            row["warning"] = "External dependency preserved; its completion remains governed by the live tasks."
        elif kind in {"precedes", "follows"}:
            row["warning"] = "Ordering preserved; agent-box does not enforce this relation as a blocker."
        results.append(row)
    return results
