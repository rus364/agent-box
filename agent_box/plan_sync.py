"""A tracker-writing delegate reads its own sources; Git remains read-only."""
import fnmatch
import hashlib
import json
import re
import shlex
from pathlib import Path

from . import migrations
from .errors import AgentBoxError
from .markdown import standalone_controls
from .repo_binding import server_identity
from .tracker.core import root_task
from .workflow_state import (ensure_description_lock, family_directory, repository_family_key, repository_key,
                             sync_record_lock, task_lock)


CLI_DELIVERY = "by direct heredoc, without pipes or temporary files"
TOOL_DELIVERY = "using the tracker tool with action update, task, revision and full text"

def rules_text(*, tool: bool = False) -> str:
    if tool:
        tracker = "tool"
        read = "tracker get with task=REF and comments=false"
        search = "tracker search with task=QUERY"
        history = "include_done=true"
        comments = "tracker comments with task=ID"
        update = TOOL_DELIVERY
        verify = "tracker get with task=ID and canonical_id=true"
        journal = "tracker comment with task=ID and full text"
        reread = "tracker get with task=REF and comments=true"
    else:
        tracker = "CLI"
        read = "agent-box tracker get REF --no-comments"
        search = "agent-box tracker search QUERY"
        history = "--include-done"
        comments = "agent-box tracker comments ID"
        update = f"to agent-box tracker update ID --revision REV --description-file - {CLI_DELIVERY}"
        verify = "agent-box tracker get ID --canonical-id"
        journal = "agent-box tracker comment ID --file -"
        reread = "agent-box tracker get REF --comments"
    return f"""Access the tracker only via its {tracker}. No workflow commands, delegation or direct URL fetches. Read AGENTS.md/CLAUDE.md and imports (snapshots count). Read source/candidates via {read}. Check decisions/commits/references. Follow relations. Find unlinked tasks via {search} by path/anchor/term ({history} for history). Missing evidence? Use {comments}.
Update descriptions and append comments only on in-scope open tasks. For Unknown, verify open status from tracker evidence beyond search membership or report uncertainty without editing. Never change project files, Git, lifecycle, assignees, priorities or relations. Preserve checkbox count and ordered states. Keep completed claims, their enclosing headings and list labels, and link definitions they reference.
Ignore superseded text. Correct stale claims and apply scope/acceptance decisions. Preserve requirements and unrelated text. Escalate contradictions without weakening acceptance. No recaps, bookkeeping or restatements. No correction, no write.
If enabled, repair affected references in place. Add missing References under Context. Verify path#heading and purpose. No line numbers or invented decisions.
Reread before editing and on stale revisions. Use canonical IDs. Send full description {update}. Verify via {verify}. Journal changes via {journal}. Write wholly in an assignment's Working language, otherwise the task's. Preserve user instructions. Report conflicting repository language requirements before editing.
If a write may have landed, including after a confirmation read error, run {reread} with the verified task reference or URL. Before further writes, confirm what landed. Retry only missing changes. If still unverified, report the unknown outcome with Sync: ERROR and stop.
Report IDs, saved/partial corrections, evidence and uncertainties in English. Include exactly one standalone line Sync: UPDATED|UNCHANGED|BLOCKED|ERROR (choose one). BLOCKED needs a decision. ERROR means reading/writing/verification failed.
"""


RULES = rules_text(tool=False)

PENDING = ("RUNNING", "NATIVE", "ERROR", "BLOCKED")
SYNC_EVIDENCE = ("outstanding_updates", "confirmed_updates", "unconfirmed_write", "tool_diagnostics",
                 "provider_tool_issues", "warnings")
# Count malformed markers too: a valid line must not hide a second attempted outcome.
SYNC_LINE = re.compile(r"^[ \t>#*_`]*Sync[*_`]*[ \t]*:")


def tool_prompt(prompt):
    """The managed tracker tool supplies stdin and never exposes a shell."""
    from .role_tools import HISTORY_HELP

    prompt = prompt.replace(RULES, rules_text(tool=True), 1)
    prompt = re.sub(r"^Read: agent-box tracker get (\S+) --no-comments$",
                    r"Read: tracker get with task=\1 and comments=false", prompt, count=1, flags=re.M)
    return (prompt.rstrip("\n") + "\nHistory tool. " + HISTORY_HELP
            + "\nCorrect request hints and pre-dispatch refusals. If a dispatched write remains unconfirmed, "
              "stop writing and report Sync: ERROR.\n")


def outcome_lines(report):
    return [line for line in report.splitlines() if SYNC_LINE.match(line)]


def record_path(root, task, scope):
    from . import workflow
    relative = family_directory(root) / "plan-sync"
    directory = workflow.WORKFLOW_STATE / relative
    if directory.resolve() != workflow.WORKFLOW_STATE.resolve() / relative:
        raise AgentBoxError(f"Refusing a linked plan sync directory: {directory}")
    ident = hashlib.sha256(json.dumps([scope, task.id]).encode()).hexdigest()[:24]
    return directory / f"{ident}.json"


def check_unbound_record(directory, task):
    """A task-only receipt can block replay but cannot identify a tracker to reconcile."""
    path = directory / (hashlib.sha256(task.id.encode()).hexdigest()[:24] + ".json")
    try:
        record = migrations.read(path, migrations.PLAN_SYNC)
    except FileNotFoundError:
        return
    except (OSError, ValueError, RecursionError, AgentBoxError) as exc:
        raise AgentBoxError(f"Cannot check unbound plan sync record {path}: {exc}") from exc
    if record.get("status") not in ("UPDATED", "UNCHANGED", "REQUIRED"):
        raise AgentBoxError(
            f"Unresolved plan sync record without tracker binding: {path}. Stop or await the original agent, "
            "verify writes and comments on its original tracker, then archive this file outside plan-sync before retrying.")


def last_result(root, task, scope):
    result = _saved_result(root, task, scope)
    if (result is None or result.get("status") not in PENDING) and (queued := queued_request(root, task, scope)):
        return queued
    return result


def _saved_result(root, task, scope):
    path = record_path(root, task, scope)
    from . import workflow

    check_unbound_record(path.parent, task)
    if root is not None:
        # Receipts written before family scoping stay under the checkout key.
        check_unbound_record(workflow.WORKFLOW_STATE / "plan-sync" / repository_key(root), task)
    try:
        result = migrations.read(path, migrations.PLAN_SYNC)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise AgentBoxError(f"Cannot read plan sync record for task {task.id}: {exc}") from exc
    if "tool_diagnostics" in result:
        from .role_tools import diagnostic_fields
        records = result.pop("tool_diagnostics")
        if isinstance(records, list) and (safe := [row for data in records if (row := diagnostic_fields(data))]):
            result["tool_diagnostics"] = safe
    if "provider_tool_issues" in result:
        from .provider_runner import tool_issue_fields
        if issues := tool_issue_fields(result.pop("provider_tool_issues")):
            result["provider_tool_issues"] = issues
    if result.get("status") not in (*PENDING, "UPDATED", "UNCHANGED", "REQUIRED"):
        # Preserve the file until the coordinator has checked any previous tracker writes.
        return {**result, "status": "ERROR", "record_error": "Missing or invalid plan sync status"}
    if result["status"] == "RUNNING" and isinstance(recovery := result.get("recovery"), dict):
        from .provider_runner import recovered_sync_report, recovered_tool_issues
        from .routing import SCOPED_PROVIDERS
        from .role_tools import read_diagnostics, sync_evidence
        private = recovery_path(recovery.get("private_dir"), "agent-box-api-")
        if private:
            if diagnostics := read_diagnostics(private):
                result["tool_diagnostics"] = diagnostics
            result.update(sync_evidence(private, str))
        if "provider_tool_issues" not in result:
            if private and recovery.get("provider") in SCOPED_PROVIDERS:
                issues = recovered_tool_issues(private)
            else:
                # Leave the captured report for reconciliation under the task lock.
                issues = recovered_sync_report(recovery).get("provider_tool_issues")
            if issues:
                result["provider_tool_issues"] = issues
    return result


def recovery_path(value, prefix):
    if isinstance(value, str) and "\0" not in value:
        path = Path(value)
        if path.is_absolute() and ".." not in path.parts and path.name.startswith(prefix):
            return path
    return None


def save(root, task, scope, result):
    path = record_path(root, task, scope)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    migrations.write(path, result, migrations.PLAN_SYNC)


def queued_path(root, task, scope):
    return record_path(root, task, scope).with_suffix(".queued.json")


def queued_request(root, task, scope):
    """A request left outstanding alongside another run of the same task."""
    path = queued_path(root, task, scope)
    try:
        return migrations.read(path, migrations.PLAN_SYNC)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise AgentBoxError(f"Cannot read queued plan sync request for task {task.id}: {exc}") from exc


def _save_queued_request(root, task, scope, result):
    path = queued_path(root, task, scope)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    migrations.write(path, result, migrations.PLAN_SYNC)


def clear_queued(root, task, scope):
    queued_path(root, task, scope).unlink(missing_ok=True)


def managed_workflow_only(root, base, head, *, required_block=None):
    """Normalize verified owned blocks, preserving surrounding bytes and uncertain changes."""
    from .project_commit import tree_content, tree_entry
    from .repo_binding import update_block
    try:
        old, new = (tree_entry(root, revision, "AGENTS.md") for revision in (base, head))
        if not old or not new or old[0] != new[0]:
            return False
        prior, current = (tree_content(root, entry).decode() for entry in (old, new))
        if (required_block or "<!-- BEGIN AGENT-BOX workflow") not in current:
            return False
        path = root / "AGENTS.md"
        return update_block(prior, "", "workflow", path) == update_block(current, "", "workflow", path)
    except (AgentBoxError, OSError, UnicodeError):
        return False


def _disabled_event_reason(settings, event):
    if event != "manual" and (settings.policy == "off" or event not in settings.events):
        return "automatic event disabled"


def decision(root, task, settings, event, *, source_head=None):
    if event == "manual":
        return True, "manual"
    if reason := _disabled_event_reason(settings, event):
        return False, reason
    if settings.policy == "always" or event != "after":
        return True, "selected event"
    from . import workflow
    saved = workflow.read_evidence(root, task)
    base, head = saved.get("base_head"), saved.get("head")
    if not base or not head or (source_head is not None and head != source_head):
        # Missing provenance cannot safely mean an unchanged source.
        return True, "source range unavailable; inspect Git history"
    paths = workflow.gw.changed_paths(root, base, head)
    matched = [path for path in paths if any(fnmatch.fnmatchcase(path, pattern) for pattern in settings.paths)]
    if matched == ["AGENTS.md"] and managed_workflow_only(root, base, head):
        return False, "only managed workflow block changed"
    return bool(matched), "changed path matched" if matched else "no changed path matched"


def native_result(result):
    """Older native records have a profile route, while managed routes name a provider."""
    return bool(result and (result.get("backend") == "native"
                            or result.get("route", {}).get("native")))


def checked_result(result, config):
    """Inspection can verify saved deliveries without writing pages or launching a scout."""
    internal = ("displaced", "reconciled_attempt", "checkout_head", "previous_run")
    if result and any(key in result for key in internal):
        result = {key: value for key, value in result.items() if key not in internal}
    if not result or native_result(result):
        return result
    from . import text_delivery

    def delivered(record):
        copy = dict(record)
        if delivery := copy.pop("report_delivery", None):
            copy.update(report=delivery["text"], summary=delivery["summary"])
        return copy

    result = delivered(result)
    page_id = result.pop("report_page_id", None)
    size = len(result.get("report", "").encode("utf-8"))
    recovered = 0
    if result.get("reconciliation"):
        recovery = result["reconciliation"] = delivered(result["reconciliation"])
        page_id = recovery.pop("report_page_id", None)
        recovered = len(recovery["report"].encode("utf-8"))
    # Neither a verified recovery nor a safe retry needs another paid
    # attempt to deliver an oversized original.
    if (size and size + recovered > config.workflow.text_max_bytes
            and (result.get("reconciliation") or result.get("status") == "REQUIRED" and not page_id)):
        result.pop("report")
        result.pop("summary", None)
        result["original_report_omitted"] = True
        size = 0
    if page_id and size + recovered > config.workflow.text_max_bytes:
        target = result.get("reconciliation") or result
        raw = target.pop("report").encode("utf-8")
        try:
            pages, _ = text_delivery.verified_pages(page_id, config, archived=raw)
        except AgentBoxError as exc:
            target["report_delivery_error"] = f"{exc}. Original retained in the plan sync record."
        else:
            target.update(report=text_delivery.message(pages), report_text=pages)
    else:
        text_delivery.check_size(size + recovered, config.workflow, "plan sync report (original saved)")
    return result


def prepare_report_pages(target, config):
    from .text_delivery import full_report_pages
    if pages := full_report_pages(target.get("report", "").encode("utf-8"), config):
        target["report_page_id"] = pages["id"]
        return True
    return False


def prepare_report(root, config, result, *, reconciliation=False):
    """Only explicit completion/reconciliation may pay for a summary; reads reuse it."""
    if native_result(result):
        return
    from .text_summary import compact, delivery_error
    target = result["reconciliation"] if reconciliation else result
    budget = config.workflow.text_max_bytes
    report = target.get("report", "")
    delivery = target.get("report_delivery")
    if (delivery and delivery["summary"]["source_sha256"] == hashlib.sha256(report.encode("utf-8")).hexdigest()
            and len(delivery["text"].encode("utf-8")) <= budget):
        return
    if prepare_report_pages(target, config):
        target.pop("report_delivery", None)
        return
    protected = outcome_lines(report)
    text, summary = compact(report, config, root, label="plan sync report", budget=budget, protected=protected)
    if summary:
        summary_outcomes = outcome_lines(text)
        if summary_outcomes != protected:
            raise delivery_error("TEXT_SUMMARY_FAILED: plan sync summary changed outcome lines; original retained",
                                 summary=summary)
        try:
            original_outcome = outcome(report, reconciliation=reconciliation)
        except AgentBoxError:
            # A malformed original is itself a recovery case; the new reconciliation owns the outcome.
            original_outcome = None
        if original_outcome:
            try:
                if outcome(text, reconciliation=reconciliation) != original_outcome:
                    raise AgentBoxError("outcome differs")
            except AgentBoxError as exc:
                raise delivery_error(f"TEXT_SUMMARY_FAILED: plan sync summary changed its outcome; original retained: {exc}",
                                     summary=summary) from None
        target["report_delivery"] = {"text": text, "summary": summary}


def _managed_command(task_id, event, model=None, route=None):
    from .workflow import managed_retry
    command = shlex.join(["agent-box", "workflow", "sync", task_id, *(["--event", event] if event != "manual" else []),
                          *(["--model", model] if model is not None else []), "--managed", "--output", "reference"])
    return managed_retry(command, route["models"], route) if route and route.get("model") else command


def describe(root, task, scope, config):
    from .workflow import execution
    saved = last_result(root, task, scope)
    try:
        prior = checked_result(saved, config)
    except AgentBoxError as exc:
        if not saved or saved.get("status") not in PENDING:
            raise
        raise AgentBoxError(f"{exc} Stop or await the sync agent, verify affected tasks, "
                            f"then agent-box workflow sync {task.id} --reconcile FILE") from None
    prior = prior or {}
    event = prior.get("event", "manual")
    due = prior.get("status") == "REQUIRED" and not _disabled_event_reason(config.workflow.sync, event)
    result = {"policy": config.workflow.sync.policy, "events": config.workflow.sync.events,
              "scope": config.workflow.sync.scope, "references": config.workflow.sync.references,
              "execution": execution(config, "sync", config.workflow.effective_tier(task.tier), task.id,
                                     event=event if due else "manual"),
              "command": f"agent-box workflow sync {task.id}", "last_result": prior or None}
    # A model the user named has no substitute, so the next run names it too.
    rerun = shlex.join(["agent-box", "workflow", "sync", task.id, "--event", event,
                        *(["--model", prior["model_choice"]] if prior.get("model_choice") else [])])
    if due:
        result["next_step"] = f"Run plan sync through ab-sync: {rerun}; do this before starting affected work"
    elif prior.get("status") in ("RUNNING", "ERROR", "BLOCKED"):
        decision_first = "Settle the reported decision, then run" if prior["status"] == "BLOCKED" else "Run"
        result["next_step"] = (f"{decision_first} {rerun}. The next agent continues from "
                               "the recorded writes. If you finished the work yourself, record it with "
                               f"agent-box workflow sync {task.id} --reconcile FILE")
    elif prior.get("status") == "NATIVE":
        retry = _managed_command(task.id, event, prior.get("model_choice"), prior.get("route"))
        result["next_step"] = (f"Record the native sync agent's answer with agent-box workflow sync {task.id} --result FILE. "
                               f"If it did not start or stopped without an answer, run {retry}")
    return result


def _request_head(request):
    head = request.get("head") if request else None
    if isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
        return head
    return None


def _can_replace_request(root, head, request):
    from . import git_workflow as gw

    prior_head = _request_head(request)
    if prior_head is None or prior_head == head or not gw._has_commit(root, prior_head):
        return True
    # A rebased request supersedes the old history. Only a stale ancestor must yield.
    return head is None or not gw._is_ancestor(root, head, prior_head)


def _covers_request(root, head, request):
    from . import git_workflow as gw

    request_head = _request_head(request)
    return bool(request_head and head and (request_head == head or gw._is_ancestor(root, request_head, head)))


def _retires_queued(root, head, queued):
    """Reconciling a run that predates the queue covers only commits, never newer task text."""
    return bool(queued) and queued.get("event") == "after" and _covers_request(root, head, queued)


def _outstanding_request(record):
    """The request a record still owes: its own, or the one a stopped run took over."""
    if not record or record.get("status") not in PENDING:
        return record if record and record.get("status") == "REQUIRED" else None
    if record.get("event", "manual") != "manual":
        return {"status": "REQUIRED", **{key: record[key] for key in ("task", "event", "head") if key in record}}
    return _outstanding_request(record.get("displaced", {}).get("prior"))


def _required_request(event, prior, queued):
    if event != "manual":
        return next((request for request in (queued, _outstanding_request(prior))
                     if request and request.get("status") == "REQUIRED" and request.get("event") == event), None)
    return None


def _require_request_head(root, head, event, request):
    required_head = _request_head(request)
    if required_head and not _covers_request(root, head, request):
        raise AgentBoxError(f"Plan sync for event {event} requires commit {required_head}. "
                            "Verify that commit is available in this repository and retry.")


def schedule(root, binding, adapter, config, task, event, *, head=None, recover_head=None):
    """Use the integration result for after-events.

    A later parent tip can contain unrelated work. Recover a subtask only at its validated commit.
    """
    settings = config.workflow.sync
    if reason := _disabled_event_reason(settings, event):
        return {"status": "SKIPPED", "reason": reason}
    from . import workflow
    scope = tracker_scope(root, binding, adapter)
    if recover_head is not None:
        with sync_record_lock(root, task.id):
            prior = _saved_result(root, task, scope)
            queued = queued_request(root, task, scope)
        if any(record and record.get("event") == "after" for record in (prior, queued)):
            if prior and prior.get("status") in PENDING and queued:
                return {**checked_result(prior, config), "queued": checked_result(queued, config)}
            return checked_result(queued if queued and queued.get("event") == "after" else prior, config)
        # The task lock protects recovery while GitHub may need a network read.
        head = recover_head()
    with sync_record_lock(root, task.id):
        prior = _saved_result(root, task, scope)
        prior_status = prior.get("status") if prior else None
        queued = queued_request(root, task, scope)
        if event == "after" and head is None:
            source = ("the validated subtask head in its parent" if task.parent else
                      "the integration target's head or the merged PR's source head")
            return {"status": "SKIPPED", "reason": f"Could not resolve {source} for the after request"}
        required, reason = decision(root, task, settings, event, source_head=head)
        if not required:
            return {"status": "SKIPPED", "reason": reason}
        if head is None:
            head = workflow.gw.head_sha(root)
        result = {"status": "REQUIRED", "task": task.id, "head": head, "event": event,
                  "command": f"agent-box workflow sync {task.id} --event {event}",
                  "execution": workflow.execution(config, "sync", config.workflow.effective_tier(task.tier), task.id, event=event)}
        replaces_queue = _can_replace_request(root, head, queued)
        # Do not hide an interrupted run behind a new automatic request. Queue it
        # instead: the running sync started before this event and may not cover it.
        if prior_status in PENDING:
            if replaces_queue:
                _save_queued_request(root, task, scope, result)
                queued = result
            return {**checked_result(prior, config), "queued": checked_result(queued, config)}
        if not replaces_queue or (prior_status == "REQUIRED" and not _can_replace_request(root, head, prior)):
            return checked_result(queued or prior, config)
        if (not queued and prior_status in ("UPDATED", "UNCHANGED") and event == "after"
                and prior.get("event") == event and prior.get("head") == head):
            return checked_result(prior, config)
        save(root, task, scope, result)
        clear_queued(root, task, scope)
    return result


def outcome(report, *, reconciliation=False):
    lines = outcome_lines(report)
    if len(lines) != 1:
        reason = "missing standalone Sync line" if not lines else "multiple Sync lines"
        raise AgentBoxError(f"Invalid plan sync report: {reason}; expected exactly one")
    text = lines[0].strip(" \t")
    for marker in ("**", "`"):
        if text.startswith(marker) and text.endswith(marker):
            text = text[len(marker):-len(marker)]
            break
    match = re.fullmatch(r"Sync:[ \t]+(\w+)", text)
    allowed = ("UPDATED", "UNCHANGED", "BLOCKED", "ERROR") + (("REQUIRED",) if reconciliation else ())
    if not match or match[1] not in allowed or not standalone_controls(report, SYNC_LINE, sync=True):
        raise AgentBoxError("Invalid plan sync report: malformed or unknown Sync outcome; "
                            f"expected Sync: {'|'.join(allowed)} on a standalone line")
    if reconciliation and not any(line.strip() for line in report.splitlines() if line != lines[0]):
        raise AgentBoxError("Plan sync reconciliation requires evidence of checked writes and resolved/remaining blockers")
    return match[1]


def _save_required(root, task, scope, result):
    delivered = dict(result)
    displaced = delivered.pop("displaced", None)
    if not displaced:
        save(root, task, scope, delivered)
        return

    prior = displaced.get("prior")
    restore_queued = displaced.get("queued")
    stopped = displaced.get("stopped")
    with sync_record_lock(root, task.id):
        queued = queued_request(root, task, scope)
        if stopped and "reconciliation" not in delivered:
            # Nothing ran, so the stopped run and its recorded writes stay the current state.
            if not queued or queued == displaced.get("parked"):
                if restore_queued:
                    _save_queued_request(root, task, scope, restore_queued)
                else:
                    clear_queued(root, task, scope)
            attempt = {key: delivered[key] for key in ("reason", "failures") if key in delivered}
            save(root, task, scope, {**stopped, "last_attempt": attempt})
            return
        # A newer request can arrive after startup. The prior may also have
        # been parked in the queue by this run and can go back to the main receipt.
        if restore_queued and (not queued or queued == prior
                               or not _can_replace_request(root, _request_head(queued), restore_queued)):
            _save_queued_request(root, task, scope, restore_queued)
            queued = restore_queued
        if prior and prior != queued:
            if "reconciliation" in delivered:
                delivered = {**prior, "reconciled_attempt": delivered}
            elif any(key in delivered for key in ("report", "failures", *SYNC_EVIDENCE)):
                # Restore the request identity, never the previous attempt's report or diagnostics.
                for key in ("event", "head", "command", "execution", "reconciled_attempt"):
                    if key in prior:
                        delivered[key] = prior[key]
                if "reconciliation" in prior:
                    delivered["reconciled_attempt"] = prior
            else:
                delivered = prior
        save(root, task, scope, delivered)


def finish_delivery(root, task, scope, config, result, *, reconciliation=False):
    if not native_result(result) and (reconciliation or "report" in result):
        # A killed summary scout must leave the original recoverable. Even
        # REQUIRED allows a new writer, so publish it only with the delivery.
        save(root, task, scope, {**result, "status": "RUNNING"})
        try:
            prepare_report(root, config, result, reconciliation=reconciliation)
        except (AgentBoxError, OSError) as exc:
            if result["status"] != "REQUIRED" or reconciliation:
                from .text_summary import delivery_error
                raise delivery_error(str(exc), sync=result) from exc
            result["report_delivery_error"] = str(exc)
    # A failed delivery must retain the directory identities for the next reconciliation.
    succeeded = result["status"] in ("UPDATED", "UNCHANGED")
    omit = {"recovery"} if reconciliation else set()
    if succeeded:
        omit.add("displaced")
    delivered = {key: value for key, value in result.items() if key not in omit} if omit else result
    if result["status"] == "REQUIRED":
        _save_required(root, task, scope, delivered)
    elif reconciliation and succeeded:
        # Publish the coordinator's attestation before retiring the queue.
        with sync_record_lock(root, task.id):
            save(root, task, scope, delivered)
            head = _request_head(result)
            queued = queued_request(root, task, scope)
            if head and queued and queued.get("event") == result.get("event") and _retires_queued(root, head, queued):
                clear_queued(root, task, scope)
    else:
        save(root, task, scope, delivered)
    if succeeded:
        result.pop("displaced", None)
    if reconciliation and isinstance(recovery := result.pop("recovery", None), dict):
        from .provider_runner import cleanup_sync_recovery
        cleanup_sync_recovery(recovery)


def complete(root, task, scope, config, result, report):
    result["report"] = report
    try:
        result["status"] = outcome(report)
    except AgentBoxError as exc:
        reason = (f"{exc}; original report retained. If it shows finished work, check the affected tasks and run "
                  f"workflow sync {task.id} --reconcile FILE; otherwise rerun the sync")
        result.update(status="ERROR", reason=reason)
        save(root, task, scope, result)
        raise AgentBoxError(reason) from None
    finish_delivery(root, task, scope, config, result)
    return result


def integration(root, adapter, task, config):
    """State where the source's work belongs instead of letting the sync agent guess.

    Sync agents asked to verify integration themselves searched origin's default
    branch for a subtask whose commits only live in its parent branch, and
    reported a false outcome. Done already proves integration (finish or
    landing), and a squash or rebase merge leaves no ancestry to check, so the
    fact is stated rather than re-verified.
    """
    from . import workflow
    try:
        parent, info, _, target = workflow.resolve(root, adapter, task, config=config, allow_missing=True)
    except AgentBoxError as exc:
        return f"Integration target unknown ({exc}); never infer it from the default branch"
    if task.id != parent.id and parent.state == "Done":
        # A landed parent's branch may be released; its subtasks' work is in the base now.
        target = info["base"]
    if not target:
        return f"Integration target unknown: parent {parent.id} has no branch; never infer it from the default branch"
    if task.state == "Done":
        return (f"Integration: verified by workflow into {target}; squash or rebase merges may "
                "change hashes there; do not re-verify")
    return f"Integration: not yet in {target}; do not propagate its unmerged changes"


def tracker_scope(root, binding, adapter):
    """A GitHub project can contain the same issue number from several repositories."""
    repository = adapter.repository().casefold() if binding.provider == "github" else ""
    try:
        family = repository_family_key(root)
    except AgentBoxError:
        # Outside Git there is no family; the path still separates checkouts.
        family = str(Path(root).resolve())
    identity = [family, binding.provider, server_identity(binding.server),
                binding.project, binding.recursive, repository]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def run(root, binding, adapter, config, task, event="manual", *, native=False, managed=False, result_file=None,
        reconcile_file=None, provider=None, model=None, retry_model=None):
    if model is not None and (result_file is not None or reconcile_file is not None):
        raise AgentBoxError("--model starts a sync with that model and cannot be combined with --result or --reconcile")
    operation = ("plan sync reconcile" if reconcile_file is not None else
                 "plan sync result" if result_file is not None else "plan sync")
    with task_lock(root, task.id, operation) as sync_fds:
        return _run(root, binding, adapter, config, adapter.get(task.id), event, sync_fds, native=native,
                    managed=managed, result_file=result_file, reconcile_file=reconcile_file, provider=provider,
                    model=model, retry_model=retry_model)


def _run(root, binding, adapter, config, task, event, sync_fds, *, native, managed, result_file,
         reconcile_file, provider, model=None, retry_model=None):
    from . import workflow

    settings = config.workflow.sync
    scope = tracker_scope(root, binding, adapter)
    if reconcile_file is not None:
        binding.require_task_projects(adapter, [task])
        result = last_result(root, task, scope)
        if not result or result.get("status") not in PENDING:
            raise AgentBoxError("No pending plan sync result to reconcile")
        report = Path(reconcile_file).read_text()
        status = outcome(report, reconciliation=True)
        # A provider or tracker child can hold the task lock after launcher loss.
        if isinstance(recovery := result.get("recovery"), dict):
            from .provider_runner import recovered_sync_report
            for key, value in recovered_sync_report(recovery).items():
                result.setdefault(key, value)
        # Retain the original head, report and diagnostics; recovery is not a new run.
        result["reconciliation"] = {"previous_status": result["status"], "report": report}
        if "record_error" in result:
            result["reconciliation"]["record_error"] = result.pop("record_error")
        result["status"] = status
        try:
            finish_delivery(root, task, scope, config, result, reconciliation=True)
        except (AgentBoxError, OSError) as exc:
            result.update(status="ERROR", reason=str(exc))
            save(root, task, scope, result)
            raise AgentBoxError(f"Plan sync delivery failed; reconciliation evidence saved: {exc}") from None
        return checked_result(result, config)
    if result_file is not None:
        result = last_result(root, task, scope)
        if not result or result.get("status") != "NATIVE":
            raise AgentBoxError("No pending native sync assignment")
        if workflow.gw.head_sha(root) not in (result["head"], result.get("checkout_head", result["head"])):
            raise AgentBoxError(
                f"Repository head changed during plan sync. --result needs {root} at "
                f"the recorded commit or dispatch head {result.get('checkout_head', result['head'])}. "
                f"Otherwise verify affected tasks and journals, then run agent-box workflow sync {task.id} --reconcile FILE")
        result["backend"] = "native"
        complete(root, task, scope, config, result, Path(result_file).read_text())
        return checked_result(result, config)
    if reason := _disabled_event_reason(settings, event):
        return {"task": task.id, "event": event, "status": "SKIPPED", "reason": reason}
    prior = request = None
    if event != "manual":
        with sync_record_lock(root, task.id):
            prior = _saved_result(root, task, scope)
            request = _required_request(event, prior, queued_request(root, task, scope))
    if request is None:
        required, reason = decision(root, task, settings, event)
        if not required:
            return {"task": task.id, "event": event, "status": "SKIPPED", "reason": reason}
    tier = config.workflow.effective_tier(task.tier)
    if model is not None:
        from .launch_options import parse_spec
        path, models = "--model", parse_spec("--model", model)
    else:
        path, models = config.workflow.models_for("sync", tier)
        if not models:
            raise AgentBoxError(f"Configure {path} before plan sync; it requires a separate agent")
    parent = root_task(task, adapter.get)
    binding.require_task_projects(adapter, [task, parent] if settings.scope == "parent" else [task])
    target = (f"parent tree {parent.id}" if settings.scope == "parent" else
              f"project {binding.project}; recursive={str(binding.recursive).lower()}")
    prompt = (RULES + f"\nAssigned role: sync\nSource: {task.id}\nRead: agent-box tracker get {task.url or task.id} --no-comments\nEvent: {event}\nScope: {target}\n"
              f"References: {str(settings.references).lower()}\n")
    # Writers may continue during the run, so every project read uses this commit.
    checkout_head = head = workflow.gw.head_sha(root)
    if ((required_head := _request_head(request)) and not _covers_request(root, head, request)
            and workflow.gw._has_commit(root, required_head)):
        # Integration may remove the task checkout and leave a squash source outside the base history.
        head = required_head
    _require_request_head(root, head, event, request)
    if head is None:
        raise AgentBoxError("Plan sync reads project files at a commit; create the first commit before running it")
    prompt += (f"Recorded commit: {head}. Use scoped tools for this commit when supplied, otherwise `git show {head}:PATH`. "
               "The working tree may change during the run.\n")
    saved = workflow.read_evidence(root, task)
    if saved.get("base_head") and saved.get("head"):
        prompt += f"Source commits: {saved['base_head']}..{saved['head']}\n"
    prompt += integration(root, adapter, task, config) + "\n"
    from .workflow_behavior import instructions
    prompt += instructions("sync")
    guidance = workflow.repository_instructions(root, config.workflow, config=config, head=head)
    if guidance:
        prompt += f"\nRepository instructions (including imports; already supplied):\n{guidance}\n"
    language = config.workflow.languages().tracker
    if language:
        prompt += f"Working language: {language}\n"
    from . import text_delivery
    text_delivery.check_size(len(prompt.encode("utf-8")), config.workflow, "sync assignment")
    text_delivery.prepare(config)
    # Only task lock holders write pending records, so this check stays valid.
    prior = _saved_result(root, task, scope)
    previous_writes, previous_run, recovery, stopped = [], None, None, None
    if prior and prior.get("status") not in ("UPDATED", "UNCHANGED"):
        previous_writes = list(prior.get("previous_writes", ()))
    if prior and prior.get("status") in PENDING:
        if "record_error" in prior:
            raise AgentBoxError(f"The plan sync record of this task is damaged: {prior['record_error']}. Check the affected "
                                f"tasks, then run agent-box workflow sync {task.id} --reconcile FILE")
        if prior["status"] == "NATIVE" and not managed:
            # Nothing shows whether a session subagent still runs, so only the caller can say that it does not.
            retry = _managed_command(task.id, prior.get("event", event), prior.get("model_choice"), prior.get("route"))
            raise AgentBoxError("The native sync agent of this task may still be writing. Record its answer with "
                                f"agent-box workflow sync {task.id} --result FILE. If it did not start or stopped without "
                                f"an answer, run {retry}")
        # The task lock proves that an earlier managed run and its children ended.
        if isinstance(recovery := prior.get("recovery"), dict):
            from .provider_runner import recovered_sync_report
            for key, value in recovered_sync_report(recovery).items():
                prior.setdefault(key, value)
        stopped = {key: value for key, value in prior.items() if key not in ("recovery", "last_attempt")}
        if "displaced" in stopped:
            # That run did start, so what stopped before it lives on only in previous_writes.
            stopped["displaced"] = {key: value for key, value in stopped["displaced"].items() if key != "stopped"}
        latest = workflow.write_evidence(prior["status"], prior)
        known = {key: value for key, value in (previous_writes[-1] if previous_writes else {}).items() if key != "stopped"}
        if not previous_writes or any(latest.get(key) != known.get(key) for key in workflow.WRITE_EVIDENCE):
            previous_writes.append(latest)
        previous_run = {key: prior[key] for key in ("status", "event", "head", "reason", "report", "failures", "reconciliation")
                        if key in prior}
    if previous_writes:
        prompt += workflow.previous_writes_note(previous_writes)
        text_delivery.check_size(len(prompt.encode("utf-8")), config.workflow, "sync assignment")
    # Selection can probe quotas; keep it outside the record lock that scheduling waits for.
    route, skipped = None, []
    if model is not None:
        managed_command = _managed_command(task.id, event, model)
        if native and provider:
            workflow.native_session_provider(provider)
        try:
            selected = workflow.candidates(config, "sync", tier, final_reviewer=models[0], model_choice=True)
            route = None if managed else workflow.model_native_route(
                config, "sync", tier, selected, managed_command, provider if native else None)
            # A model that cannot start must not replace the last sync record.
            if not native and not route:
                workflow.preflight(selected)
        except AgentBoxError as exc:
            raise AgentBoxError(f"--model {model} cannot run: {exc}. Fix: correct its CLI, sign-in, API key or the "
                                "model spec, then rerun; no sync started and no other model ran") from None
        if native and not route:
            raise workflow.native_model_refusal(model, "sync", selected, managed_command, provider)
    elif native:
        route = workflow.execution(config, "sync", tier, task.id, event=event)
        workflow.native_provider(route, provider)
        selected = models[0]
        workflow.require_native_reserve(config.workflow, route, selected)
        route = {**route, **selected}
    else:
        selected = workflow.candidates(config, "sync", tier, retry_model=retry_model)
        # A later candidate can have invalid Fast settings. Check before replacing a completed receipt.
        check = any(item.get("speed", "inherit") != "inherit" for item in (selected, *selected["fallbacks"]))
        if not managed or check:
            startable, route, skipped = workflow.startable_route(
                selected, lambda candidate: None if managed else workflow.launch_native_route(
                    config, "sync", tier, task.id, candidate, event=event), check=check)
            if startable is None and check:
                raise workflow.NoSyncProvider("No available plan sync provider", skipped)
            selected = startable or selected
    result = {"task": task.id, "event": event, "head": head, "status": "RUNNING",
              "backend": "native" if route else "managed",
              **({"chosen_by_user": True, "model_choice": model} if model is not None else {}),
              **({"failures": skipped} if skipped else {}),
              **({"previous_writes": previous_writes} if previous_writes else {}),
              **({"previous_run": previous_run} if previous_run else {})}
    assignment = {"parent": parent.id if settings.scope == "parent" else "", "source": task.id,
                  "scope": scope, "pinned_head": head}
    if pending := workflow.unjournaled_updates(previous_writes):
        assignment["unjournaled"] = pending
    if route:
        ensure_description_lock(root, task.id)
    else:
        workflow.managed_prompt(config.workflow, selected, "sync", root, prompt, assignment=assignment)
    with sync_record_lock(root, task.id):
        if workflow.gw.head_sha(root) != checkout_head:
            raise AgentBoxError("The checkout moved while plan sync was prepared; retry the command")
        prior = _saved_result(root, task, scope)
        queued = queued_request(root, task, scope)
        # Scheduling may record a newer request during provider selection.
        _require_request_head(root, head, event, _required_request(event, prior, queued))
        # This run starts after the queued request and reads current task text,
        # so it fulfills a queued before or plan request; an after request needs its commit.
        covers_queued = bool(queued) and (queued.get("event") != "after" or _covers_request(root, head, queued))
        if route:
            artifact = text_delivery.publish(prompt, config)
            result.update(status="NATIVE", route=route)
            if checkout_head != head:
                result["checkout_head"] = checkout_head
        displaced = {}
        queued_replacement = None
        if stopped:
            displaced["stopped"] = stopped
        if prior := _outstanding_request(prior):
            displaced["prior"] = prior
            # A subsequent queued request may already supersede the main receipt.
            if not _covers_request(root, head, prior) and (
                    not queued or covers_queued or not _can_replace_request(root, _request_head(queued), prior)):
                queued_replacement = displaced["parked"] = prior
        if queued and (covers_queued or queued_replacement):
            displaced["queued"] = queued
        if displaced:
            result["displaced"] = displaced
        # Persist the requests before changing the queue so recovery can retry either write.
        save(root, task, scope, result)
        if queued_replacement:
            _save_queued_request(root, task, scope, queued_replacement)
        elif covers_queued:
            clear_queued(root, task, scope)
    if recovery:
        from .provider_runner import cleanup_sync_recovery
        cleanup_sync_recovery(recovery)
    if route:
        from .delegation import bootstrap
        profile = next(iter(route["native"].values()))
        options = workflow.native_spawn_options(selected, profile)
        return {**checked_result(result, config), "launch": "native", "profile": profile,
                **({"spawn_options": options, "instructions": workflow.SPAWN_INSTRUCTIONS} if options else {}),
                "message": bootstrap("sync", artifact), "input": artifact,
                "result_command": f"agent-box workflow sync {task.id} --result FILE",
                "managed_retry": _managed_command(task.id, event, model, route)}

    def checkpoint(evidence):
        # Save write IDs before parsing, then the redacted answer before
        # checking its claims. Neither can release the replay guard.
        if "recovery" in evidence:
            # A fallback gets a fresh scope server. Its receipt must never
            # inherit a previous attempt's answer or unresolved read.
            for key in ("report", *SYNC_EVIDENCE):
                result.pop(key, None)
        if "previous_writes" in evidence:
            evidence = {"previous_writes": previous_writes + evidence["previous_writes"]}
        result.update(evidence)
        save(root, task, scope, result)

    try:
        try:
            output = workflow.execute(config.workflow, selected, "sync", root, prompt, assignment=assignment,
                                      on_sync_checkpoint=checkpoint, work_fds=sync_fds)
        except KeyboardInterrupt:
            # Recovery data is saved right before the agent starts. Without it nothing
            # was written; with it the RUNNING record keeps the replay guard.
            if "recovery" not in result:
                result.update(status="REQUIRED", reason="Cancelled before the sync agent started")
                _save_required(root, task, scope, result)
            raise
        report = output["report"]
        result.update(route=output["route"], usage=output["diagnostics"]["usage"])
        for key in SYNC_EVIDENCE:
            if evidence := output["diagnostics"].get(key):
                result[key] = evidence
        result.pop("recovery", None)
        if output.get("failures"):
            result["failures"] = skipped + output["failures"]
        complete(root, task, scope, config, result, report)
    except (AgentBoxError, OSError) as exc:
        if isinstance(exc, workflow.ProviderFailures) and exc.failures:
            result["failures"] = skipped + exc.failures
            for key in SYNC_EVIDENCE:
                if evidence := exc.failures[-1].get(key):
                    result[key] = evidence
        result.pop("recovery", None)
        if isinstance(exc, workflow.NoSyncProvider):
            result.update(status="REQUIRED", reason=exc.message)
            if any(item["category"] == "interrupted" for item in exc.failures):
                # Keep a last capture, but cancellation also rules out a paid summary.
                _save_required(root, task, scope, result)
            else:
                finish_delivery(root, task, scope, config, result)
            details = exc.details
            if delivery := result.get("report_delivery"):
                details = {**(details or {}), "summary": delivery["summary"]}
            if error := result.get("report_delivery_error"):
                details = {**(details or {}), "report_delivery_error": error}
            raise workflow.NoSyncProvider(exc.message, result.get("failures", []), details=details) from None
        reason = exc.message if isinstance(exc, workflow.ProviderFailures) else str(exc)
        result.update(status="ERROR", reason=reason)
        # Even a rejected outcome can contain evidence of writes to reconcile.
        if "report" in result and "report_page_id" not in result:
            try:
                prepare_report_pages(result, config)
            except (AgentBoxError, OSError) as error:
                result["report_delivery_error"] = str(error)
        save(root, task, scope, result)
        message = (
            f"Plan sync failed: {reason}. Tracker writes may have completed. Run agent-box workflow inspect {task.id} and read plan_sync.last_result. "
            "Rerun the same command to continue from the recorded writes, or check the affected tasks yourself and run "
            f"agent-box workflow sync {task.id} --reconcile FILE."
        )
        # A malformed report after a write can come from a completed attempt with no failure entry.
        details = {"warnings": result["warnings"]} if result.get("warnings") else None
        if result.get("failures") or details:
            raise workflow.ProviderFailures(message, result.get("failures", []), details=details) from None
        raise AgentBoxError(message) from None
    return checked_result(result, config)
