"""Bounded, repeatable file delivery; stored texts never own agent lifecycle."""
import argparse
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import sys
import tempfile
import time

from .atomicio import atomic_write_bytes, atomic_write_json
from .config import effective_config
from .errors import AgentBoxError
from .paths import WORKFLOW_TEXTS
from .workflow_state import CHECKOUT_KEY, checkout_key, lock, open_directory, scratch, storage_directories


PAGE_BYTES = 4096
METADATA_BYTES = 2048
IDENTIFIER = re.compile(rf"(?:(?P<checkout>{CHECKOUT_KEY})-)?[0-9a-f]{{16}}")


def reader_bytes():
    # MiniMax read truncates long lines and dense files independently, even
    # when it returns the footer. The managed inspect_path tool has no such limit.
    from . import mcode
    return 1800 if os.environ.get(mcode.BROKER) else PAGE_BYTES


def text_store(key):
    store = scratch(WORKFLOW_TEXTS.parent, key) / "texts" if key else WORKFLOW_TEXTS
    if store.is_symlink():
        raise AgentBoxError("Text storage directory is a symlink; leaving it untouched")
    return store


def limit_hint(excess):
    hint = ("Keep required text and original reports intact. Never split a delivery to bypass the limit. "
            "Ask the user only before raising workflow.text_max_bytes.")
    if excess is None:
        return hint
    unit = "byte" if excess == 1 else "bytes"
    return f"For your own brief, cut at least {excess} UTF-8 {unit} and retry. " + hint


def check_size(size, settings, label="text", *, lower_bound=False, suggest_cut=False):
    limit = settings.text_max_bytes
    if type(limit) is not int or limit < 1:
        raise AgentBoxError("workflow.text_max_bytes must be a positive integer")
    if size > limit:
        observed = f"at least {size}" if lower_bound else str(size)
        raise AgentBoxError(
            f"TEXT_LIMIT_EXCEEDED: {label}: {observed} UTF-8 bytes; "
            f"workflow.text_max_bytes={limit}. {limit_hint(size - limit if suggest_cut else None)}")


def require_store(config):
    if not (config.workflow.enabled or config.tracker.enabled):
        raise AgentBoxError("Text delivery requires the workflow or tracker integration")
    policy = getattr(config, "_box_policy", None)
    if policy is not None and not policy["workflow_mount"]:
        raise AgentBoxError("Shared workflow storage is not mounted; stop/relaunch with workflow or tracker enabled")
    container = getattr(getattr(config, "_project_base", config), "_session_container", None)
    if container is None:
        container = Path("/run/.containerenv").exists()
    if container:
        # A rendered opt-in does not prove that an older box actually has its bind mount.
        mount = str(WORKFLOW_TEXTS.parent.resolve())
        try:
            entries = Path("/proc/self/mountinfo").read_text().splitlines()
            mounts = {re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4])
                      for line in entries if len(line.split()) > 4}
        except OSError as exc:
            raise AgentBoxError(f"Cannot verify shared workflow storage: {exc}") from exc
        if mount not in mounts:
            raise AgentBoxError("Shared workflow storage is not mounted; stop/relaunch the workspace")


def chunks(raw, size):
    if type(size) is not int or not 256 <= size <= PAGE_BYTES:
        raise AgentBoxError(f"Text page size must be between 256 and {PAGE_BYTES} bytes")
    if not raw:
        yield 0, b""
    offset = 0
    while offset < len(raw):
        end = min(len(raw), offset + size)
        while end < len(raw) and raw[end] & 0xc0 == 0x80:
            end -= 1
        yield offset, raw[offset:end]
        offset = end


def page_name(index):
    return f"page-{index:06d}.txt"


def required_reads(pages, *, changes=False):
    """Receipts bind the entire tool reply, including page identity and continuation."""
    return {"pages": [hashlib.sha256(content).hexdigest() for _, content in pages], "changes": changes}


def page_files(directory, raw, size):
    parts = list(chunks(raw, size))
    for index, (offset, part) in enumerate(parts, 1):
        end = offset + len(part)
        header = f"agent-box text {directory.name}: UTF-8 bytes {offset}..{end} of {len(raw)}\n--- TEXT ---\n"
        # Sibling paths stay valid when the existing bind mount has a different destination.
        footer = (f"\n--- END PAGE ---\nNext: read sibling {json.dumps(page_name(index + 1))}\n"
                  if index < len(parts) else f"\n--- END PAGE ---\nEND OF TEXT {directory.name}: {len(raw)} bytes\n")
        wrapper = (header + footer).encode()
        if len(wrapper) > METADATA_BYTES:
            raise AgentBoxError("Text page metadata is too large")
        yield page_name(index), header.encode() + part + footer.encode()


def descriptor(directory, metadata):
    return {"id": directory.name, "bytes": metadata["bytes"], "sha256": metadata["sha256"],
            **({"issuer": metadata["issuer"]} if "issuer" in metadata else {}),
            "pages": metadata["pages"], "path": str(directory / page_name(1)),
            "expires_at": metadata["expires_at"]}


def read_record_file(directory, name, limit, error):
    def opener(path, flags):
        return os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    try:
        with open(name, "rb", opener=opener) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise AgentBoxError(error)
            return stream.read(limit)
    except OSError as exc:
        raise AgentBoxError(f"{error}: {exc}") from exc


def metadata_at(directory, ident):
    raw = read_record_file(directory, "record.json", 4097, "Text metadata is missing or is not a regular file")
    return checked_metadata(raw, ident)


def checked_metadata(raw, ident):
    if len(raw) > 4096:
        raise AgentBoxError("Text metadata is too large")
    try:
        metadata = json.loads(raw)
    except RecursionError:
        raise AgentBoxError("Invalid text record metadata") from None
    if not isinstance(metadata, dict) or metadata.get("kind") != "agent-box-text":
        raise AgentBoxError("Text record is not owned by agent-box")
    if type(metadata.get("format_version")) is not int or metadata["format_version"] != 1:
        raise AgentBoxError("Unsupported text record format; preserve it and use a compatible runtime")
    if (metadata.get("id") != ident
            or "issuer" in metadata and (not isinstance(metadata["issuer"], str)
                                         or not re.fullmatch(r"[0-9a-f]{64}", metadata["issuer"]))
            or any(type(metadata.get(key)) is not int or metadata[key] < 0 for key in ("bytes", "pages"))
            or not 1 <= metadata["pages"] <= max(1, metadata["bytes"])
            or type(metadata.get("page_bytes")) is not int or not 256 <= metadata["page_bytes"] <= PAGE_BYTES
            or any(type(metadata.get(key)) not in (int, float) or not -sys.float_info.max <= metadata[key] <= sys.float_info.max
                   for key in ("created_at", "expires_at"))
            or metadata["expires_at"] < metadata["created_at"]
            or not isinstance(metadata.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", metadata["sha256"])):
        raise AgentBoxError("Invalid text record metadata")
    return metadata


def _prune_store(store, now):
    # A scoped client can rename its text directories during host maintenance.
    # Keep deletion anchored to the opened record and never follow a replacement.
    for ident in os.listdir(store):
        if not IDENTIFIER.fullmatch(ident):
            continue
        try:
            with open_directory(ident, store) as record:
                metadata = metadata_at(record, ident)
                if metadata["expires_at"] > now:
                    continue
                def owned(name):
                    page = re.fullmatch(r"page-(\d{6,}).txt", name)
                    return (name in {"record.json", "source.txt"}
                            or page and 1 <= int(page[1]) <= metadata["pages"] and name == page_name(int(page[1])))
                entries = os.listdir(record)
                if any(not owned(name) or not stat.S_ISREG(os.stat(name, dir_fd=record, follow_symlinks=False).st_mode)
                       for name in entries):
                    continue
                for name in entries:
                    os.unlink(name, dir_fd=record)
                os.rmdir(ident, dir_fd=store)
        except (OSError, AgentBoxError, ValueError):
            continue


def _prune_texts(root, now, parent=None):
    with suppress(FileNotFoundError, NotADirectoryError, PermissionError), open_directory(root, parent) as store:
        _prune_store(store, now)


def _prune_all(state, now):
    with suppress(FileNotFoundError), open_directory(state.resolve()) as root:
        for directory in storage_directories(root):
            _prune_texts("texts", now, directory)


def prune_checkout_texts(state):
    """The launcher can retire expired texts without granting one checkout access to another."""
    with suppress(AgentBoxError, OSError), lock("/", "texts", state=state):
        _prune_all(state, time.time())


def cleanup(now=None, *, protected=False):
    now = time.time() if now is None else now
    key = checkout_key()
    if protected or key:
        _prune_texts(text_store(None if protected else key), now)
    else:
        _prune_all(WORKFLOW_TEXTS.parent, now)


def prepare(config):
    """Coordinator preparation prunes old deliveries even when this run uses stdin."""
    key = checkout_key()
    if text_store(key).exists() or not key and (WORKFLOW_TEXTS.parent / "workspaces").is_dir():
        require_store(config)
        # The shared store may have different host/container paths; its lock key must not.
        with lock("/", "texts", blocking=True, handoff=True):
            cleanup()


def publish(text, config, *, page_bytes=None, protected=False, issuer=None):
    raw = text.encode("utf-8")
    check_size(len(raw), config.workflow, suggest_cut=True)
    return _publish(raw, config, page_bytes, protected, issuer)


def full_report_pages(raw, config, *, protected=False):
    """Without a summary route, completed reports still have the provider response bound."""
    if len(raw) > config.workflow.text_max_bytes and not config.workflow.models_for("scout", None)[1]:
        return archived_answer(raw, config, protected=protected)


def archived_answer(raw, config, *, protected=False):
    """Recover a completed delegate's answer without relaxing the assignment limit."""
    check_answer(raw)
    return _publish(raw, config, None, protected)


def check_answer(raw):
    from .provider_runner import RESPONSE_LIMIT
    if len(raw) > RESPONSE_LIMIT:
        raise AgentBoxError(f"Archived answer is {len(raw)} UTF-8 bytes and exceeds the {RESPONSE_LIMIT}-byte response bound")
    raw.decode("utf-8")


def _publish(raw, config, page_bytes, protected, issuer=None):
    if page_bytes is None:
        page_bytes = reader_bytes()
    days = config.workflow.text_retention_days
    if type(days) is not int or days < 1:
        raise AgentBoxError("workflow.text_retention_days must be a positive integer")
    require_store(config)
    # Validate paging before creating any files, even for an empty record.
    list(chunks(raw, page_bytes))
    key = None if protected else checkout_key()
    store = text_store(key)
    store.mkdir(parents=True, exist_ok=True, mode=0o700)
    with lock("/", "texts", blocking=True, handoff=not protected):
        cleanup(protected=protected)
        for _ in range(32):
            ident = secrets.token_hex(8)
            if key:
                ident = f"{key}-{ident}"
            directory = store / ident
            if not directory.exists() and not directory.is_symlink():
                break
        else:
            raise AgentBoxError("Could not allocate a unique text ID")
        pages = list(page_files(directory, raw, page_bytes))
        now = time.time()
        metadata = {"format_version": 1, "kind": "agent-box-text", "id": ident,
                    "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                    "created_at": now, "expires_at": now + days * 86400,
                    "page_bytes": page_bytes, "pages": len(pages)}
        if issuer is not None:
            metadata["issuer"] = issuer
        pending = Path(tempfile.mkdtemp(prefix=".pending-", dir=store))
        try:
            atomic_write_bytes(pending / "source.txt", raw, 0o400)
            for name, content in pages:
                atomic_write_bytes(pending / name, content, 0o400)
            atomic_write_json(pending / "record.json", metadata, 0o400)
            os.rename(pending, directory)
        finally:
            if pending.exists():
                shutil.rmtree(pending)
        return descriptor(directory, metadata)


def locate(ident, config):
    """Issue a checked locator without locks, writes or cleanup from a read-only role."""
    return verified_pages(ident, config)[0]


def verified_pages(ident, config, *, archived=None):
    """Readers comparing delivery receipts need the checked bytes without a second path lookup."""
    match = IDENTIFIER.fullmatch(ident) if isinstance(ident, str) else None
    if not match:
        raise AgentBoxError("Invalid text ID")
    require_store(config)
    directory = text_store(match["checkout"]) / ident
    try:
        with open_directory(directory) as record:
            metadata = metadata_at(record, ident)
            if metadata["expires_at"] <= time.time():
                raise AgentBoxError(f"Text {ident} has expired; request a new handoff")
            if archived is None:
                check_size(metadata["bytes"], config.workflow, f"text {ident}")
                raw = read_record_file(record, "source.txt", config.workflow.text_max_bytes + 1,
                                       f"Text {ident} is missing or is not a regular file")
                check_size(len(raw), config.workflow, f"text {ident}", lower_bound=True)
                raw.decode("utf-8")
            else:
                # Read-only sync inspection verifies each page against its saved original.
                check_answer(archived)
                raw = archived
            if len(raw) != metadata["bytes"] or hashlib.sha256(raw).hexdigest() != metadata["sha256"]:
                raise AgentBoxError(f"Text {ident} changed; request a new handoff")
            pages = list(page_files(directory, raw, metadata["page_bytes"]))
            if len(pages) != metadata["pages"]:
                raise AgentBoxError(f"Text {ident} has inconsistent pages")
            for name, expected in pages:
                page = read_record_file(record, name, len(expected) + 1, f"Text {ident} has missing or invalid pages")
                if page != expected:
                    raise AgentBoxError(f"Text {ident} has changed or incomplete pages")
            return descriptor(directory, metadata), pages
    except (OSError, ValueError) as exc:
        raise AgentBoxError(f"Cannot read text {ident}: {exc}") from exc


def message(artifact):
    return (f"Read text {artifact['id']} ({artifact['bytes']} UTF-8 bytes, {artifact['pages']} pages), "
            f"starting at {json.dumps(artifact['path'])}. Use your available file-reading tool, one page per call; "
            "resolve each next sibling path in the current page's directory and continue through END OF TEXT. "
            "Page boundaries do not remove any requirements. "
            "Do not infer completeness from line counts, combine pages into one tool output, or reopen the original "
            "through an unbounded read. On missing, expired, changed or truncated content, stop and report the "
            "incomplete delivery to the coordinator. Never split a delivery to bypass the limit. "
            "Only the user can authorize a limit increase.")


def parser():
    p = argparse.ArgumentParser(prog="agent-box text", description="Temporary UTF-8 pages in shared workflow storage")
    sub = p.add_subparsers(dest="command", required=True)
    write = sub.add_parser("write", help="Read UTF-8 stdin and return an ID and generated page path; never a path argument")
    write.add_argument("--page-bytes", type=int, default=reader_bytes(),
                       help=f"Content bytes per page, 256..{PAGE_BYTES} (default {reader_bytes()})")
    locate_parser = sub.add_parser("locate", help="Check an ID and return its page path; no content, deletion or writes")
    locate_parser.add_argument("id", help="ID returned by text write or a workflow handoff")
    return p


def main(argv):
    try:
        args = parser().parse_args(argv)
        config = effective_config()
        if args.command == "write":
            check_size(0, config.workflow)
            raw = sys.stdin.buffer.read(config.workflow.text_max_bytes + 1)
            check_size(len(raw), config.workflow, lower_bound=True, suggest_cut=True)
            result = publish(raw.decode("utf-8"), config, page_bytes=args.page_bytes)
        else:
            result = locate(args.id, config)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (AgentBoxError, OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
