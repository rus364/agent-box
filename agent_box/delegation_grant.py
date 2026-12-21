"""Personal instructions can contain independent, narrower grants."""
import re

from .atomicio import read_shared_file, write_shared_text
from .errors import AgentBoxError
from .repo_binding import block_text, split_instruction_bom, verified_block

TAG = "delegation"
GRANT = """I authorize agent-box to share relevant task requirements, repository
instructions, code, diffs, assignment notes and validation evidence with
current or future providers my effective workflow selects for the reviewer,
worker, scout and sync roles, including their configured fallbacks.
Scouts may read relevant notes and managed reports for automatic summaries.
The sync agent may read relevant commits, documentation, and the bound tracker's
task descriptions and comments. It may update affected open task
descriptions and append journal comments with the tracker CLI. This covers
all my projects. Exclude credentials, unrelated material and other destinations.
"""


def _possible_grant(text):
    """A hint for the user only. Prose never establishes ownership."""
    text = text.casefold()
    return ("agent-box" in text
            and re.search(r"\b(?:authori[sz]|allow|approv|permi[st]|grant|consent|may\b)", text)
            and re.search(r"\b(?:delegat|review|worker|scout|sync|share|send)", text))


def reconcile(path, enabled, report, *, cleanup_errors=None):
    """Keep separators inside the block so removal restores even an unterminated file."""
    if path.parent.is_symlink():
        report.append(f"warning: preserved symlinked instruction directory {path.parent}. Check {path} for grants")
        return
    original, info = read_shared_file(path, preserve_special=True)
    if original is None and info is not None:
        report.append(f"warning: preserved non-regular instructions at {path}. Check for delegation grants")
        return
    # Unrelated personal files need no particular encoding for cleanup.
    if not enabled and not re.search(rb"<!--\W*(?:BEGIN|END)\W+AGENT-BOX\b", original or b"", re.I):
        return
    try:
        source = (original or b"").decode("utf-8")
        bom, text = split_instruction_bom(source)
        match = verified_block(text, TAG, path)
    except (UnicodeError, AgentBoxError) as exc:
        diagnostics = report if cleanup_errors is None else cleanup_errors
        diagnostics.append(f"warning: delegation grant unchanged in {path} ({exc}). Check the authorization manually")
        return
    if not enabled and match is None:
        return
    start, end = match.span() if match else (0, 0)
    before, after = text[:start], text[end:]
    if _possible_grant(before + after):
        report.append(f"warning: possible overlapping hand-written delegation grant in {path}. "
                      "Review its scope separately. User text was preserved")
    updated = bom + before + (block_text(GRANT, TAG) if enabled else "") + after
    if updated != source:
        write_shared_text(path, updated, original, info, recoveries=report)
        action = "updated" if enabled else "removed"
        report.append(f"{action} managed delegation grant in {path}")
