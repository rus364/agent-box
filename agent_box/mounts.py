"""Bind-mount planning and inspection.

Planning has no subprocesses or filesystem writes.
Its one dependency is ``paths.expand_user``, so that ``~`` in a ``--mount``
value resolves against the passwd home like every other host path here.

Design: a host path that is deliberately exposed to the agent appears at the
*same* absolute path inside the container (see ``workspace.py``), so a
``MountSpec`` carries a single canonical path rather than a host/container
pair. All paths are resolved (symlinks followed) before planning, both so
overlap detection is meaningful and so a mount can't be widened by a symlink
none of the validation logic saw.
"""
from __future__ import annotations

from contextlib import suppress
import csv
from dataclasses import dataclass
import io
import os
from pathlib import Path

from . import paths
from .paths import expand_user


class MountError(ValueError):
    """A user-supplied ``--mount`` value, or a set of mounts, is invalid."""


class RecoveryOverlap(MountError):
    def __init__(self, source, dependency):
        super().__init__(f"workspace mount {source} is writable and overlaps a host recovery executable or dependency")
        self.dependency = dependency


@dataclass(frozen=True)
class MountSpec:
    path: Path          # resolved (symlink-free), absolute
    read_only: bool
    label: str = ""      # human-readable origin, for error messages only

    @property
    def mode(self) -> str:
        return "ro" if self.read_only else "rw"


def parse_mount_arg(raw: str) -> MountSpec:
    """Parse one ``--mount`` value: ``PATH`` or ``PATH:ro``.

    The path is resolved to its canonical, symlink-free form and must exist
    and be a directory — silently mounting a not-yet-existing path is more
    likely a typo than an intentional request, and podman would fail later
    with a much less clear error.
    """
    if not raw or not raw.strip():
        raise MountError("--mount requires a path")
    read_only = False
    text = raw
    if text.endswith(":ro"):
        read_only = True
        text = text[: -len(":ro")]
    elif text.endswith(":rw"):
        text = text[: -len(":rw")]
    if not text:
        raise MountError(f"--mount: missing path in {raw!r}")
    # expand_user, not Path.expanduser: "~" must mean the passwd home, so a
    # poisoned $HOME cannot silently redirect a --mount somewhere else.
    path = expand_user(text)
    if not path.is_absolute():
        raise MountError(f"--mount path must be absolute: {raw!r}")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise MountError(f"--mount path does not exist: {text}") from exc
    if not resolved.is_dir():
        raise MountError(f"--mount path is not a directory: {text}")
    return MountSpec(path=resolved, read_only=read_only, label=raw)


def _is_within(inner: Path, outer: Path) -> bool:
    # A launch compares every pair of mounts; ``in inner.parents`` builds a Path for every ancestor.
    return inner.root == outer.root and inner.parts[:len(outer.parts)] == outer.parts


def bind_mount_argument(source, destination, read_only):
    """Podman reads --mount as one CSV record, so a comma in a path needs quoting."""
    record = io.StringIO()
    csv.writer(record, lineterminator="").writerow(
        ["type=bind", f"src={source}", f"dst={destination}", *(["ro=true"] if read_only else [])])
    return record.getvalue()


def podman_bind_mounts(argv):
    """Read the --mount pairs emitted by the container launchers."""
    binds = {}
    for index, option in enumerate(argv):
        if option == "--mount":
            try:
                fields = dict(field.split("=", 1) for field in next(csv.reader([argv[index + 1]])))
                if fields["type"] == "bind":
                    binds[fields["dst"]] = (fields["src"], fields.get("ro") == "true")
            except (IndexError, KeyError, ValueError) as exc:
                raise MountError("invalid container mount specification") from exc
    return binds


def inspected_bind_mounts(container):
    # Named volumes can resolve to host paths as well.
    return {item["Destination"]: (item.get("Source") if item.get("Type") in {"bind", "volume"} else None,
                                  item.get("RW") is False)
            for item in container.get("Mounts", []) if item.get("Destination")}


def verify_mounted_object(container, source, destination):
    """Return the mounted path. Inspect names a source, but a bind pins the original inode."""
    pid = container.get("State", {}).get("Pid")
    if type(pid) is not int or pid <= 0:
        raise ValueError("the running box PID is unavailable")
    mounted = Path(f"/proc/{pid}/root") / destination.relative_to("/")
    if not os.path.samefile(source, mounted):
        raise ValueError("the running mount refers to a different directory")
    return mounted


def shielded_read_only(target: Path | None, source: Path, protected_path: Path, read_only_binds) -> bool:
    """A narrower read-only bind over the same host subtree keeps a nested path non-writable."""
    if target is None or protected_path == source or not _is_within(protected_path, source):
        return False
    for ro_target, ro_source in read_only_binds:
        if ro_target == target or not _is_within(ro_target, target) or not _is_within(protected_path, ro_source):
            continue
        try:
            rel_dst = ro_target.relative_to(target)
            rel_src = ro_source.relative_to(source)
        except ValueError:
            continue
        if rel_dst == rel_src:
            return True
    return False


def check_funes_sources(writable, shared):
    """Read-only destinations cannot protect the same files at a writable alias."""
    for source in writable:
        for path in shared:
            if _is_within(path, source) or _is_within(source, path):
                raise MountError(f"Writable mount {source} already shares part or all of the Funes mount {path}. "
                                 "Choose a narrower workspace, remove the writable mount or move the Funes home.")


def check_mount_boundaries(binds, *, protected_sources, reserved_destinations, protected_writable_sources=(),
                           notify_workspace_source=None):
    """Check both directions of a bind overlap, including resolved aliases."""
    protected = set(protected_sources)
    executable = set(protected_writable_sources)
    for sources in (protected, executable):
        for source in tuple(sources):
            with suppress(OSError, RuntimeError):
                sources.add(source.resolve())
    agy_root = paths.CONTAINER_AGY_ROOT
    managed_agy = any(Path(destination) == agy_root and (source is None or Path(source) != agy_root)
                      for destination, (source, _) in binds.items())
    managed = {paths.RUNNING_MCODE_ROOT: "MiniMax profile",
               paths.CONTAINER_LAUNCH_ENV: "launch environment",
               agy_root: "Antigravity CLI state"}
    managed_mcode_profiles = {}
    for destination, (source, _) in binds.items():
        target = Path(destination)
        profile = paths.mcode_profile_name(target)
        if (profile is not None and target == paths.mcode_profile_home(profile)
                and (source is None or Path(source) != target)):
            managed_mcode_profiles[target] = profile
    managed_mcode_auth = {target / "auth": profile for target, profile in managed_mcode_profiles.items()}
    event_target = paths.CONTAINER_NOTIFY_EVENTS
    funes_targets = (paths.CONTAINER_FUNES, paths.CONTAINER_FUNES_HOME / "memory") if any(
        Path(target) == paths.CONTAINER_FUNES for target in binds) else ()
    resolved_entries = []
    for destination, (source, read_only) in binds.items():
        target = Path(destination)
        if any(_is_within(path, target) or _is_within(target, path) for path in reserved_destinations):
            raise MountError(f"mount {target} overlaps private container IPC")
        if managed_agy and target != agy_root and (_is_within(target, agy_root) or _is_within(agy_root, target)):
            raise MountError(f"mount {target} overlaps managed Antigravity CLI state")
        for mcode_target in managed_mcode_profiles:
            if (target != mcode_target and target != mcode_target / "auth"
                    and (_is_within(target, mcode_target) or _is_within(mcode_target, target))):
                raise MountError(f"mount {target} overlaps managed MiniMax profile")
        if target != event_target and (_is_within(event_target, target) or _is_within(target, event_target)):
            raise MountError(f"mount {target} overlaps notification IPC")
        if target == event_target and not source:
            raise MountError("invalid notification event mount")
        if target in funes_targets and (not read_only or not source):
            raise MountError("invalid Funes read-only mount")
        if any(target != path and (_is_within(path, target) or _is_within(target, path)) for path in funes_targets):
            raise MountError(f"mount {target} overlaps shared Funes memory")
        if not source:
            if target == agy_root:
                raise MountError("invalid managed Antigravity CLI state mount")
            if target in managed_mcode_profiles:
                raise MountError("invalid managed MiniMax profile mount")
            if target in managed_mcode_auth:
                raise MountError("invalid managed MiniMax auth mount")
            continue
        original = Path(source)
        try:
            resolved = original.resolve()
        except (OSError, RuntimeError) as exc:
            raise MountError(f"could not verify mount source {source}: {exc}") from exc
        resolved_entries.append((target, original, resolved, read_only))
    read_only_binds = [(target, resolved) for target, _, resolved, read_only in resolved_entries if read_only]
    if funes_targets:
        check_funes_sources((source for _, _, source, ro in resolved_entries if not ro),
                           [source for target, source in read_only_binds if target in funes_targets])
    for target, original, source, read_only in resolved_entries:
        # Only the launcher maps a directory to this distinct destination.
        # Explicit mounts, including the browser's, always use identical paths.
        allowed = ()
        if target in funes_targets:
            private = paths.HOST_PRIVATE_STATE_ROOT
            if paths.is_funes_mount(original, source, target):
                allowed = (private, private.resolve())
            elif target == paths.CONTAINER_FUNES or source != original or source.name != "memory":
                raise MountError("invalid shared Funes memory source")
        if target in managed and (
            target != agy_root or original != target or _is_within(source, paths.HOST_PRIVATE_STATE_ROOT)
        ):
            if (read_only or (target != agy_root and original == target)
                    or not paths.is_workspace_private_root(original, source, target)):
                raise MountError(f"invalid managed {managed[target]} mount")
            private = paths.workspace_mount_boundary(target)
            allowed = (private, private.resolve())
        elif target in managed_mcode_profiles and (
            original != target or _is_within(source, paths.HOST_PRIVATE_STATE_ROOT)
        ):
            profile = managed_mcode_profiles[target]
            if read_only or not paths.is_workspace_mcode_profile(original, source, profile):
                raise MountError("invalid managed MiniMax profile mount")
            private = paths.HOST_PRIVATE_STATE_ROOT
            allowed = (private, private.resolve())
        elif target in managed_mcode_auth:
            from . import mcode
            expected = mcode.auth_source(managed_mcode_auth[target])
            if expected is None:
                raise MountError("invalid managed MiniMax auth mount")
            try:
                expected_resolved = expected.resolve()
            except (OSError, RuntimeError) as exc:
                raise MountError(f"invalid managed MiniMax auth mount: {exc}") from exc
            if read_only or source != expected_resolved:
                raise MountError("invalid managed MiniMax auth mount")
        if target == event_target:
            if (not read_only or original != notify_workspace_source
                    or not paths.is_workspace_private_root(original, source, event_target)):
                raise MountError("invalid notification event mount")
            allowed = (paths.HOST_LOCK_ROOT, paths.HOST_LOCK_ROOT.resolve())
        if any(path not in allowed and (_is_within(path, source) or _is_within(source, path)) for path in protected):
            raise MountError(f"workspace mount {source} overlaps private host state; choose a narrower project or mount")
        if not read_only:
            for path in executable:
                if (_is_within(path, source) or _is_within(source, path)) and not shielded_read_only(
                        target, source, path, read_only_binds):
                    raise RecoveryOverlap(source, path)


def plan_mounts(specs: list[MountSpec]) -> list[MountSpec]:
    """Collapse/validate a set of mount requests into a minimal, safe set.

    Rules, applied deterministically (no reliance on podman's own mount
    ordering):

    * Two requests for the identical resolved path must agree on
      read-only/read-write; if they don't, that's an ambiguous request and
      is rejected rather than silently picking one.
    * If one request's path contains another's (a parent/child pair), only
      the broader (parent) mount is kept, but only when they agree on
      access mode. A parent mounted read-write would silently make a child
      that asked for read-only writable (or vice versa, silently restrict
      it), so that combination is rejected instead of guessed at.
    """
    by_path: dict[Path, MountSpec] = {}
    for spec in specs:
        existing = by_path.get(spec.path)
        if existing is None:
            by_path[spec.path] = spec
            continue
        if existing.read_only != spec.read_only:
            raise MountError(
                f"conflicting mount modes for {spec.path}: "
                f"{existing.label or existing.path} is {existing.mode}, "
                f"{spec.label or spec.path} is {spec.mode}"
            )
        # identical duplicate; keep the first

    # A persistent workspace compares its structural mount configuration by
    # value.  Canonical ordering means equivalent `--mount` sets supplied in
    # a different harmless order produce the same container identity.
    ordered = sorted(by_path.values(), key=lambda s: (len(s.path.parts), str(s.path)))
    kept: list[MountSpec] = []
    for spec in ordered:
        covering = next((k for k in kept if _is_within(spec.path, k.path)), None)
        if covering is None:
            kept.append(spec)
            continue
        if covering.read_only != spec.read_only:
            raise MountError(
                f"conflicting mount modes: {covering.label or covering.path} "
                f"({covering.mode}) contains {spec.label or spec.path} ({spec.mode})"
            )
        # covering mount already grants the same access; the narrower one is redundant
    return kept
