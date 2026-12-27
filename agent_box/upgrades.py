"""Apply a new package once on its next host launch; running sessions keep their runtime."""
from __future__ import annotations

import fcntl
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

from . import config, migrations, runtime_bundle
from .errors import (AgentBoxError, AgyRefreshError, CodexRefreshError, FreehandRefreshError, FunesRefreshError, HerdrApplyError,
                     ProfileRefreshError)
from .paths import APPLIED_PACKAGE, PACKAGE_APPLY_LOCK, PACKAGE_ROOT


@contextmanager
def apply_lock():
    PACKAGE_APPLY_LOCK.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(PACKAGE_APPLY_LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def in_session():
    return bool(os.environ.get("AGENT_BOX_RUNTIME_CONFIG")) or Path("/run/.containerenv").exists()


def _desktop_profiles():
    from . import herdr, runtime

    errors = []
    profiles = herdr.remembered_registrations(runtime.CODEX_HOME, runtime.CLAUDE_HOME, errors=errors)
    if errors:
        raise HerdrApplyError("; ".join(errors))
    return profiles


def reconcile(*, force=False, from_host_menu=False):
    """A failed apply leaves the old marker, so retry never depends on a manual reset.

    A content identity also covers editable installations. Session snapshots
    never trigger host application: their older runtime and partial settings
    must not downgrade integrations or turn off omitted host settings.
    """
    if not force and in_session():
        return []
    from . import personal_config, runtime
    # One project's settings may have installed shared skills and profiles without a global file.
    has_saved = config.CONFIG_FILE.is_file() or personal_config.used()
    if not force and not (has_saved or _desktop_profiles()):
        return []
    if runtime.inside_box():
        raise AgentBoxError("Host integration settings must be applied on the host")
    try:
        with runtime.host_k3s.admission_lock(), apply_lock():
            has_saved = config.CONFIG_FILE.is_file() or personal_config.used()
            identity = runtime_bundle.identity(PACKAGE_ROOT)
            refresh_host = force
            if has_saved and not force:
                try:
                    previous = migrations.read(APPLIED_PACKAGE, migrations.APPLIED_PACKAGE)
                except FileNotFoundError:
                    previous = {}
                refresh_host = previous.get("package") != identity
            if not refresh_host:
                if all(state.get("pending") or state.get("package") == identity for _, state in _desktop_profiles().values()):
                    return []
            if refresh_host:
                config.migrate_config()
            # If the saved file vanished while a host session waited for the
            # lock, applying defaults could revoke shared integrations.
            host_session = force and bool(os.environ.get("AGENT_BOX_RUNTIME_CONFIG"))
            saved = config.load_config(required=host_session, for_apply=True)
            if refresh_host:
                # Only a menu save overrides the Antigravity snapshot guard.
                report = (runtime.apply_config(saved, saved_host=True) if host_session and from_host_menu
                          else runtime.apply_config(saved))
                if not in_session():
                    migrations.write(APPLIED_PACKAGE, {"package": identity}, migrations.APPLIED_PACKAGE)
            else:
                report = runtime.apply_config(saved, desktop_only=True)
            return (["applied updated agent-box package"] if not force else []) + report
    except (OSError, ValueError) as exc:
        if not force and not has_saved:
            raise HerdrApplyError(f"Herdr Desktop: could not refresh registration ({exc}); "
                                  "repair the reported problem and run agent-box config apply") from exc
        detail = (f": {exc.strerror}" if isinstance(exc, OSError) and exc.strerror
                  else ": invalid stored JSON")
        raise AgentBoxError("Cannot apply the installed agent-box package" + detail
                            + "; correct the stored file or access problem and retry the launch "
                            "or run agent-box config apply") from exc


def before_launch():
    import sys
    from . import herdr
    if herdr.registration_deferred():
        return
    try:
        report = reconcile()
    except AgyRefreshError as exc:
        report = [f"Antigravity configuration refresh pending. {exc}"]
    except (CodexRefreshError, FreehandRefreshError, FunesRefreshError) as exc:
        report = [exc.pending]
    except ProfileRefreshError as exc:
        report = [f"Native profile refresh pending. Use managed roles until the next successful apply. {exc}"]
    except HerdrApplyError as exc:
        # Keep the prior package marker for retry. Desktop configuration cannot
        # prevent launching an agent from an ordinary host or box terminal.
        herdr.defer_registration()
        report = [str(exc)]
    for line in report:
        print(f"agent-box: {line}", file=sys.stderr)


def repository_guidance(settings, root):
    """Repositories adopt package guidance lazily, including those opened after global apply.

    The block hash is its revision: another per-package registry would repeat
    that fact and miss projects restored from older branches. Rendered sessions
    must not replace newer host guidance with their immutable older package.
    """
    if (not settings.workflow.enabled or settings.workflow.merge_mode != "local"
            or in_session() or not (root / ".git").exists()):
        return None
    from .project_commit import ignored
    from .repo_binding import BINDING_FILE, Binding, refresh_guidance
    try:
        if not os.path.lexists(root / BINDING_FILE) or ignored(root, BINDING_FILE) or Binding.session(root) is None:
            return None
        return refresh_guidance(root, auto_push=settings.workflow.auto_push)
    except (AgentBoxError, OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        return {"status": "warning", "path": str(root / "AGENTS.md"),
                "message": f"Workflow guidance update needs attention: {exc}."}


def forget():
    """Reinstalling the same package after uninstall must restore its integrations."""
    with apply_lock():
        APPLIED_PACKAGE.unlink(missing_ok=True)
