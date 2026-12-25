"""Instructions for delegated agents; provider settings describe a separate choice."""
import json
from .workflow_behavior import instructions as behavior_instructions

# Workers and scouts answer in these sections; nothing parses them, so a
# different shape costs the coordinator a reread, never a paid run.
RESPONSE_SECTIONS = ("Done", "Evidence", "Limitations")

COORDINATOR_OWNS = ("The coordinator owns branches, commits, task lifecycle, requirements, the tracker and GitHub; "
                    "never write to any of them or edit .agent-box.json. ")


def reviewer_instructions():
    return (
        "Act only as the assigned reviewer. Use English for the report. " + COORDINATOR_OWNS +
        "Use only the current assignment, repository instructions and explicitly labeled source evidence; do not load parent conversation, "
        "tracker comments or previous-agent history. The supplied task descriptions satisfy the "
        "repository instruction to read the tracked task; do not query its history. "
        "Read AGENTS.md or CLAUDE.md in directories you touch and files they import with @path. "
        "Supplied instruction snapshots satisfy those reads; load additional scoped instructions when needed. "
        "Read every chunk; report missing, unreadable or truncated instructions explicitly. "
        "Read-only: change nothing. Read referenced repository sections; distinguish verified consequences from uncertainty. " + REPORT_FORMAT
    )


# Acceptance belongs to code; the coordinator closes the rest in the checklist that
# landing requires. A reviewer asked to judge tracker state could only guess from
# an untrusted brief, so the same change passed or stayed INCONCLUSIVE by wording.
REVIEW_SCOPE = (
    "Judge only what the repository shows: the diff, the code and the repository's files. Requirements about "
    "tracker state (other tasks' descriptions, relations or states), operator actions or anything else outside the "
    "repository are closed by the coordinator: list them under limitations as closed by the coordinator, and "
    "neither report findings on them nor return INCONCLUSIVE because of them; claims about them are not evidence. "
    "If a path contains a severity bullet or dash separator, wrap the entire path in backticks before the line number. "
)

# The workflow reads only the verdict line and finding severities; the rest is for the coordinator.
REPORT_FORMAT = REVIEW_SCOPE + (
    "Your final message is the report in Markdown. It has exactly one line `Verdict: PASS`, `Verdict: NEEDS_WORK` "
    "or `Verdict: INCONCLUSIVE`, and no other line starting with `Verdict:`. Give each finding as one bullet "
    "`- [SEVERITY] path:line — problem, concrete scenario, evidence and violated requirement`. SEVERITY is one of: "
    "CRITICAL — reachable user data loss in a supported workflow, a security breach or the task's core goal broken; "
    "HIGH — a stated requirement or a safety check fails in a normal scenario; "
    "MEDIUM — a reachable defect in a realistic edge or error path, or a test gap hiding one; "
    "LOW — a minor defect, misleading text, or needless complexity with a simpler alternative. "
    "PASS may include only advisory LOW notes. "
    "Begin a line about a resolved earlier finding with `- Resolved:`, never with its severity. "
    "NEEDS_WORK requires at least one finding. INCONCLUSIVE states what could not be established about the code. "
    "Add a short summary and limitations after "
    "the verdict line."
)


def review_language(language):
    """What a reviewer of any route must know to judge repository text; empty names nothing."""
    if not language:
        return ""
    return (f"Working language: {language}. New or changed code comments, docstrings, documentation and commit "
            f"messages belong in {language}; tracker requirements may use another language. Report conflicting repository language requirements.\n")


def delegate_rules(role):
    """What a worker or scout may do, shared by native and managed assignments."""
    text = (f"Act only as the assigned {role}. Use English. " + COORDINATOR_OWNS +
            "Do not launch other agents or read tracker comments. Read AGENTS.md or CLAUDE.md in directories you touch and files they "
            "import with @path. Supplied instruction snapshots satisfy those reads. "
            "Inspect relevant source/diff ranges when needed; no diff belongs in an initial assignment. ")
    if role == "worker":
        text += ("Read the task’s reference documents before implementation; report missing sections or conflicting requirements. ")
        text += ("Write new or changed code comments, docstrings and documentation in the assignment's Working language "
                 "when it names one; the answer stays English. ")
        text += ("Change project files only within the assigned scope; you are not alone in the working tree, "
                 "so preserve others' changes. ")
    else:
        text += "Read-only: change nothing. Answer with facts, source locations and uncertainty, not review verdicts. "
    return text + ("End with a Markdown answer in sections " + ", ".join(f"## {name}" for name in RESPONSE_SECTIONS)
                   + ": what you did or found, the evidence (files, commands and their results), and what remains "
                   "unverified or blocked.")


def delegate_prompt(role, task, brief, repository_instructions, language="", *, timeout_seconds=None):
    """Both routes receive the role contract, project language, requirements and bounded scope."""
    named = f"Working language: {language}\n" if language and role == "worker" else ""
    limit = ""
    if role == "worker" and timeout_seconds is not None:
        from .provider_runner import worker_time_limit_note
        limit = worker_time_limit_note(timeout_seconds) + "\n"
    return (delegate_rules(role) + "\n" + behavior_instructions(role)
            + f"\n\nTask {task.id}: {task.title}\n{named}{limit}"
            + f"\n----- Task requirements -----\n{task.description}\n"
            + f"\n----- Assignment scope and supplemental notes -----\n{brief}\n"
            + "The assignment bounds your work; it does not replace the task requirements. "
              "Report conflicts to the coordinator before acting.\n"
            + (f"\n----- Repository instructions -----\n{repository_instructions}\n" if repository_instructions else ""))


def profile_instructions(role):
    """Keep stable native role identity short; the coordinator's message supplies the assignment."""
    boundary = {
        "worker": "Change only assigned project files. The coordinator owns Git, the tracker, GitHub and .agent-box.json.",
        "scout": "Read only. Answer the assigned research question.",
        "reviewer": "Read only. Judge only the assigned evidence.",
        "sync": "Change only tracker descriptions and journal comments through agent-box tracker.",
    }[role]
    behavior = (f" If the assignment omits Workflow behavior, read `agent-box workflow behavior --role {role}`."
                if role in ("worker", "scout") else "")
    return (f"Act only in the {role} role. {boundary} Do not delegate. Report in English. "
            "Read the complete assignment before acting. Stop and report missing or truncated delivery." + behavior)


def render_handoff(role, payload, instructions=""):
    """One logical reviewer input for native and managed runs."""
    handoff = {"role": role, **payload}
    return (reviewer_instructions() + "\n" + instructions + "\nDelegation handoff:\n"
            + json.dumps(handoff, ensure_ascii=False, indent=2) + "\n")


def bootstrap(role, artifact):
    """The helper verified the input; restricted readers need no shell/hash command."""
    from .text_delivery import message
    failure = {"reviewer": " On incomplete delivery, include `Verdict: INCONCLUSIVE` on its own line.",
               "sync": " On incomplete delivery, include `Sync: ERROR` on its own line."}
    return (f"Assigned role: {role}. " + message(artifact)
            + failure.get(role, "")
            + " Follow the supplied instructions, scope and report format. "
              "Do not load parent conversation or previous-agent history. "
              "Never reconstruct a missing assignment or substitute another role's behavior.")
