"""Maintained engineering guidance for each workflow role."""
from .errors import AgentBoxError

ROLES = ("coordinator", "worker", "reviewer", "scout", "sync")

COMMON = """Before proposing or changing an implementation, trace the relevant callers, dependencies and contracts: public interfaces, configuration readers/writers/defaults, persisted data, generated/installed artifacts, tests and documentation. Cover additions, modifications and deletions, including indirect consumers and obsolete cleanup. Follow evidenced dependencies outside the diff; bound research by impact, risk and uncertainty, not every imaginable connection.
Search existing implementations before adding similar logic. Reuse when responsibility and behavior fit; weigh coupling and future change cost. Avoid duplicated logic/state/checks, forced abstractions for superficial similarity and speculative generalization. A broad refactor needs a concrete benefit and an explanation why a smaller change is insufficient. Preserve required error, safety and compatibility checks.
Assess the requested approach against the user's goal. Investigate material contradictions, harmful consequences, simpler alternatives and disproportionate effort before raising them. Explain evidence, impact and a recommendation; do not manufacture disagreement or reopen settled choices without new facts. Do not silently weaken requirements or override an informed user decision.
Separate observed facts, hypotheses and unverified assumptions. Use the cheapest discriminating check: inspect a consumer or test, reproduce in isolation, or consult authoritative documentation when needed. If proof is unavailable or disproportionately costly, state the uncertainty and concrete alternatives with effort/risk tradeoffs. A guess is not a blocker; passing static tests is not live acceptance.
Scale investigation and validation with risk, not line count. Flag a small benefit requiring a large rewrite before expanding scope; a tiny public-interface or data-handling change may still need broad checks. Report material affected contracts, decisions and verification limits concisely, without mandatory essays or repetitive checklists.
"""

CHOICES = """When offering alternatives or asking the user to choose, include only viable options: each one a competent engineer could pick here, with its real cost and the case where it wins. Describe alternatives as fairly as the recommendation and never pad to reach a count. If only one option is reasonable, state it as a decision or assumption instead of offering a choice.
"""

COORDINATOR_DISCOVERY = """During engineering discussion as well as planning and implementation, test the proposed approach against the goal and project constraints before endorsing it. Before a material recommendation about an existing task, start with `agent-box tracker get REFERENCE --context` to read the current requirements and inspect its direct links, including completed work. Follow relevant context pages, task journals, repository instructions, referenced document sections and code to the evidence that could change the decision. Search for unlinked prior decisions with `tracker search QUERY --include-done` when needed. Explain a material conflict and recommend the better-supported approach. Surface missing decisive evidence; stop when further reading cannot change the recommendation.
"""

COORDINATOR_VERIFICATION = """Before implementation, state the user-visible behavior the change must preserve or deliver. Trace affected callers, modes, state transitions and failure paths. Select a few plausible regressions or side effects, including relevant paths beyond the edited code. Before requesting independent review, check the important cases against source or a targeted exercise at the real entry point and record the evidence or the concrete limit. Own these choices and verify the result when a worker implements the change.
Use focused tests while fixing. After committing, start `workflow validate ID -- COMMAND ARGS` (the one full project run per head) and any required local review together on that head, both in the background when the CLI supports it.
For each substantive review finding, verify the reproduction and cause. Identify where the same assumption or transition occurs, assess what the fix could break, and check the original case and a representative neighboring path. Compare what each path returns or leaves behind with the intended outcome. If findings recur in the same user-visible contract, use prior rounds and validation to reassess the affected flow from entry through cleanup before opening another round. Check the modes and failure transitions that share the contract, or explain concretely which check cannot run. Reuse evidence that still applies to the current head. For a narrow change, a source trace and one focused check can suffice. Record concise evidence in the existing validation or review brief and send scope expansions to triage with their evidence.
"""

COORDINATOR_LANGUAGE = (
    "Use the user's language for every message to them, even after context compaction. "
    "This includes progress updates, review status, summaries, questions, option explanations, labels and final answers.\n\n"
    "Agent-to-agent handoffs and reports stay English, as do agent briefs and agent-box CLI output, errors and help.\n"
)

COORDINATOR_VOICE = (
    "If the user asks for status or asks a question while work continues after a Codex voice handoff, "
    "answer them directly and concisely with send_message_to_user_async when available and allowed. "
    "Keep routine progress in commentary. Keep hidden content private.\n"
)

DELEGATION_APPROVAL = (
    "Use current session permissions for authorized native and managed launches. "
    "For the reviewer, worker, scout and sync roles, check authorization for the repository, materials and "
    "recipients, including session pins and fallbacks, tracker writes and scout summaries during recovery or launch. "
    "Include GitHub and the pull request audience for new cloud reviews. "
    "`workflow sync TASK --native` reads the tracker and saves a local handoff; the coordinator starts the sync agent separately. "
    "If host approval is required, cite matching task or standing grants with that scope. "
    "Obtain consent for uncovered transfers. Report host refusals; retry only with the missing authorization, "
    "never through a fallback. Stop if the authorized retry is refused.\n"
)

COORDINATOR_MODELS = (
    "A model the user names for a role holds for this session until they change it: pass "
    "`--model PROVIDER[@API]:MODEL[:EFFORT]` on every matching launch (worker, scout, review, sync), and follow an "
    "order such as \"A, then B when A runs out\" the same way. Never edit configuration for it. "
    "For review, add `--final` when they want that model to be the final reviewer as well.\n"
)

COORDINATOR_REVIEW = (
    "Route review fixes and merge conflicts through ab-work step 2. "
    "Keep LOW notes on PASS as optional observations. Treat an omitted line number as an unknown location. "
    "An answer unclear only in the form of its verdict or findings gets one free format repair. Send a native repair to the same reviewer and "
    "submit its reply unchanged. With --result the sole pending native round is the default, including staged review. "
    "On quota, timeout or unavailability use the next configured reviewer immediately, except at the final stage: "
    "when the final reviewer cannot run, never switch or approve for the user; present the reported choices "
    "(rerun later, --model SPEC, or workflow approve) and continue other tasks meanwhile. "
    "A model the user named in advance for this case is their choice: run it and report it. A cancelled round stops: "
    "it is abandoned without charge, and only a new review request starts another. "
    "Only invalid answers count toward the two-failure stop. Ask the user at that stop or on verdict budget exhaustion. "
    "On PR bot timeout, if local_command is present, report the switch and run local_command automatically within the approved scope. "
    "Otherwise report the missing reviewer setting. "
    "Obtain consent first for uncovered transfers.\n"
)

ROLE_RULES = {
    "coordinator": "Discuss material scope/requirement alternatives with the user; routine implementation choices need no extra approval. Verify delegated claims and close required executable checks. When a managed worker returns a partial report at its time limit, continue the remaining work with a fresh follow-up assignment built from that report.\n",
    "worker": "Stay within the assignment. Send evidenced scope conflicts and costly alternatives to the coordinator before expanding work; the coordinator owns requirements and user decisions.\n",
    "reviewer": (
        "Independently trace consequences rather than accepting the author's explanation. "
        "Do not stop after finding a defect: check every remaining changed code area, caller, paired mode, "
        "and error or cleanup path in scope before writing the verdict, scaling non-code reads with risk. "
        "Report all distinct, supported findings together in one pass, consolidating duplicate symptoms of "
        "the same root cause into one finding (use one primary path:line before the dash and name other "
        "affected locations in the description). "
        "A blocking runtime finding (CRITICAL/HIGH/MEDIUM) requires a reachable failure path from a "
        "supported entry point to concrete impact and the violated requirement or contract (including rare "
        "but reproducible user data loss within that contract). Keep justified maintainability findings "
        "with a current cost or divergence risk and a simpler behavior-preserving alternative. "
        "Do not block on taste-only preferences, unsupported feature requests, out-of-contract guarantees, "
        "contrived internal-state tampering, or narrow concurrent-race hardening outside the contract; "
        "discard them or note genuine contract ambiguities under limitations. Reject finding quotas and "
        "mandatory refactors. Respect read-only limits: identify missing executable checks for the "
        "coordinator, never claim to have run them.\n"
    ),
    "scout": "Answer only the assigned research question with source locations and uncertainty. Identify the smallest check that resolves an assumption; do not implement or change requirements.\n",
    "sync": (
        "Apply this reasoning only to evidenced stale task assertions. Do not invent requirements, backfill policy "
        "text into tasks or broaden synchronization scope. Preserve the sync role's existing write limits. "
        "If the description changes after your update, finish the journal and confirm your edit is still present. "
        "Never repeat a saved comment.\n"
    ),
}


def instructions(role):
    """Compose the instructions that native and managed assignments share."""
    if role not in ROLES:
        raise AgentBoxError("Unknown workflow behavior role")
    text = f"Workflow behavior ({role}).\n" + COMMON + ("" if role == "reviewer" else CHOICES) + ROLE_RULES[role]
    if role == "coordinator":
        text += COORDINATOR_LANGUAGE + "Use the configured languages for tracker and engineering text.\n"
        text += (COORDINATOR_DISCOVERY + COORDINATOR_VERIFICATION + COORDINATOR_VOICE + DELEGATION_APPROVAL
                 + COORDINATOR_MODELS + COORDINATOR_REVIEW)
    return text


def describe(config, role):
    result = {"role": role, "instructions": instructions(role)}
    # Startup reports live in the launch snapshot, never in saved user settings.
    source = getattr(config, "_project_base", config)
    notice = getattr(source, "_workflow_guidance", None)
    if notice:
        result["startup_guidance"] = notice
    return result
