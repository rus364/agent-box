"""Maintained engineering guidance for each workflow role."""
from .errors import AgentBoxError

ROLES = ("coordinator", "worker", "reviewer", "scout", "sync")

# Only for the roles that propose or change an implementation.
TRACE = "Before proposing or changing an implementation, trace the callers, consumers and contracts it affects: interfaces, configuration, stored data, generated files, tests and documentation, including what becomes obsolete. Bound the search by impact and risk.\n"
REUSE = "Reuse existing code when its responsibility fits. Avoid duplicated logic, forced abstractions and speculative generality; a broad refactor needs a concrete benefit that a smaller change cannot give. Keep required error, safety and compatibility checks.\n"
ASSESS = "Check the requested approach against the user's goal. Raise material contradictions, harm, simpler alternatives or disproportionate effort with evidence, impact and a recommendation. Do not weaken requirements or reopen settled choices without new facts.\n"
CHOICES = "Offer only options a competent engineer could pick, each with its real cost and the case where it wins, described as fairly as your recommendation. With one reasonable option, state it as a decision.\n"
EVIDENCE = "Separate facts, hypotheses and assumptions, and use the cheapest check that settles one. A guess is not a blocker and passing static tests is not live acceptance. State what you could not verify.\n"

COORDINATOR_DISCOVERY = """Before a material recommendation about an existing task, run `agent-box tracker get REFERENCE --context`, then follow linked tasks, journals, referenced sections and code as far as they could change the decision. Find unlinked decisions with `agent-box tracker search QUERY --include-done`.
"""

COORDINATOR_VERIFICATION = """Before implementation, name the user-visible behavior to preserve or deliver and the plausible regressions, including paths beyond the edited code. Check them at the real entry point before review and record the evidence or the limit. This stays your job when a worker implements.
For each substantive finding, verify the cause and check a neighboring path of the same contract. If findings recur there, reassess the whole flow from entry to cleanup before another round. A narrow change needs one focused check.
"""

COORDINATOR_LANGUAGE = (
    "Use the user's language for every message to them, even after context compaction. "
    "This includes progress updates, review status, summaries, questions, option explanations, labels and final answers.\n\n"
    "Agent-to-agent handoffs and reports stay English, as do agent briefs and agent-box CLI output, errors and help.\n"
)

COORDINATOR_VOICE = (
    "If the user asks something while work continues after a Codex voice handoff, answer directly and briefly "
    "with send_message_to_user_async when available and allowed. Keep routine progress in commentary and hidden "
    "content private.\n"
)

DELEGATION_APPROVAL = (
    "Launch delegates with the session's existing permissions. If the host asks for approval, cite the task "
    "authorization or standing grant that covers the role (reviewer, worker, scout, sync), repository, materials "
    "and recipients, including fallbacks, session pins, scout summaries and tracker writes by sync; a new cloud "
    "review also sends to GitHub and the pull request's readers. Ask consent for an uncovered transfer. Report a "
    "host refusal; retry only with the missing authorization, never through a fallback, and stop if that retry "
    "is refused.\n"
)

COORDINATOR_MODELS = (
    "A model the user names for a role holds until they change it: pass `--model PROVIDER[@API]:MODEL[:EFFORT]` "
    "on every matching `workflow delegate`, `review` and `sync`, including an order such as \"A, then B when A "
    "runs out\". Add `--final` to a review when it should also be the final reviewer. Never edit configuration "
    "for this.\n"
)

ROLE_RULES = {
    "coordinator": TRACE + REUSE + ASSESS + CHOICES + EVIDENCE + (
        "Discuss material changes of scope or requirements with the user; routine implementation choices need no "
        "approval. Verify delegated claims and run the checks they could not. When a managed worker stops at its "
        "time limit, continue with a fresh assignment built from its report.\n"),
    "worker": TRACE + REUSE + ASSESS + CHOICES + EVIDENCE + (
        "Stay within the assignment. Send evidenced scope conflicts and costly alternatives to the coordinator, "
        "who owns requirements and user decisions, before expanding work.\n"),
    "reviewer": EVIDENCE + (
        "Trace consequences yourself rather than accepting the author's explanation. Do not stop after finding a "
        "defect: check every remaining changed area, caller, paired mode and error or cleanup path before the "
        "verdict. Report all supported findings at once, consolidating duplicate symptoms of one root cause into "
        "one finding with one primary path:line. "
        "CRITICAL, HIGH and MEDIUM runtime findings require a reachable failure path from a supported entry point "
        "to concrete impact and the violated requirement or contract, including rare but reproducible loss of user "
        "data. Keep a maintainability finding only with a present cost or divergence risk and a simpler "
        "behavior-preserving alternative. Do not block on taste, unsupported feature requests, guarantees outside "
        "the contract, contrived tampering or narrow races outside it; note real contract ambiguities under "
        "limitations and prefer leaving correct code unchanged. No finding quotas or mandatory refactors. You are "
        "read-only: name missing executable checks, never claim to have run them.\n"),
    "scout": EVIDENCE + "Answer only the assigned question, with source locations. Name the smallest check that resolves an open assumption; do not implement or change requirements.\n",
    "sync": EVIDENCE + (
        "Change only what evidence shows is stale. Do not invent requirements, add policy text to tasks or widen "
        "the scope. If a description changes after your update, finish the journal and confirm your edit is still "
        "there. Never repeat a saved comment.\n"),
}


def instructions(role):
    """Compose the instructions that native and managed assignments share."""
    if role not in ROLES:
        raise AgentBoxError("Unknown workflow behavior role")
    text = f"Workflow behavior ({role}).\n" + ROLE_RULES[role]
    if role == "coordinator":
        text += COORDINATOR_LANGUAGE + "Use the configured languages for tracker and engineering text.\n"
        text += (COORDINATOR_DISCOVERY + COORDINATOR_VERIFICATION + COORDINATOR_VOICE + DELEGATION_APPROVAL
                 + COORDINATOR_MODELS)
    return text


def describe(config, role):
    result = {"role": role, "instructions": instructions(role)}
    # Startup reports live in the launch snapshot, never in saved user settings.
    source = getattr(config, "_project_base", config)
    notice = getattr(source, "_workflow_guidance", None)
    if notice:
        result["startup_guidance"] = notice
    return result
