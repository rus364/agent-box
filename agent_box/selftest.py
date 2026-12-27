"""`agent-box selftest`: a fast smoke test with no Podman/network dependency.

This exists for convenience (`agent-box selftest` right after install). The
real, comprehensive test suite lives under `tests/` and runs via
`python3 -m unittest`.
"""
from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import notify, notify_service, usage
from .config import Config
from .identity import detect_host_identity
from .mounts import MountSpec, plan_mounts
from .paths import expand_user, passwd_home
from .workspace import resolve_workspace


def run_selftest() -> int:
    """Run the checks with every `AGENT_BOX_*` variable removed, then restore them.

    Inside a workspace box the session's own runtime config, notification
    route and suppression flag are in the environment; left in place they
    make the checks fail as if regressed, so isolation belongs here rather than
    in a wrapper every caller has to remember.
    """
    saved = {name: os.environ.pop(name) for name in list(os.environ) if name.startswith("AGENT_BOX_")}
    try:
        return _checks()
    finally:
        os.environ.update(saved)


def _checks() -> int:
    n = 0

    def check(actual: Any, expected: Any, label: str) -> None:
        nonlocal n
        n += 1
        if actual != expected:
            # A smoke test must remain safe to run in a credential-bearing shell.
            # Showing values would turn a failed assertion into a secret disclosure.
            raise AssertionError(f"{label}: check failed")

    check(usage.compact_time(3660), "1h1m", "duration")
    check(usage.compact_time(176400), "2d1h", "duration days")
    check(usage.format_codex_usage({"rate_limit": {
        "primary_window": {"used_percent": 25, "limit_window_seconds": 18000, "reset_after_seconds": 3660},
        "secondary_window": {"used_percent": 40, "limit_window_seconds": 604800, "reset_after_seconds": 176400},
    }}), "75/60 · 1h1m/2d1h", "codex windows")
    check(usage.format_codex_usage({"rate_limit": {
        "primary_window": {"used_percent": 100, "limit_window_seconds": 604800, "reset_after_seconds": 385907},
        "secondary_window": None,
    }}), "—/0 · —/4d11h", "codex weekly")
    now = 1_800_000_000
    check(usage.format_claude_usage({"rate_limits": {
        "five_hour": {"used_percentage": 25, "resets_at": now + 3660},
        "seven_day": {"used_percentage": 40, "resets_at": now + 176400},
    }}, now), "75/60 · 1h1m/2d1h", "claude windows")
    check(notify.notify_project("/tmp/project"), "project", "project")
    check(notify.notify_project("/"), "unknown", "root project")
    check(notify.parse_payload("bad"), {}, "bad json")
    check(
        notify.telegram_notice("💬", "Claude", "a<b", "Waiting & ready"),
        "💬 <b>Waiting &amp; ready · 🟠 Claude</b>\na&lt;b",
        "telegram html",
    )

    check(Config.from_dict(None).credentials.github.token, False, "gh token passthrough off by default")
    check(Config.from_dict(None).agents.host_env.api_keys, False, "provider API keys off by default")
    check(Config.from_dict(None).agents.host_env.transport, True, "provider transport on by default")
    check(Config.from_dict(None).credentials.git.full_config, False, "full git config copy off by default")
    check(Config.from_dict(None).credentials.git.identity, True, "git identity seeding on by default")
    check(Config.from_dict(None).host.notifications.usable, False, "notifications off by default")
    check(Config.from_dict({"host": {"notifications": {"enabled": True, "telegram_token": "t",
                                              "telegram_chat_id": "1"}}}).host.notifications.usable,
          True, "notifications need token and chat id")

    from .paths import PACKAGE_ROOT
    for asset in ("Containerfile", ".containerignore", "container-launcher", "nested_podman.py",
                  "keeper.sh", "agy-umask.sh", "host_session.py", "tmux.conf", "completion.bash", "completion.zsh",
                  "skills/ab-work/SKILL.md"):
        check((PACKAGE_ROOT / asset).is_file(), True, f"packaged resource {asset}")

    with TemporaryDirectory() as temp:
        sub = Path(temp) / "sub"
        sub.mkdir()
        workspace = resolve_workspace(cwd=sub)
        check(workspace.host_root, sub.resolve(), "non-git workspace root")
        check(workspace.container_root, workspace.host_root, "container workspace root")
        check(workspace.container_cwd, workspace.cwd, "container working directory")

    identity = detect_host_identity()
    check(identity.uid, os.getuid(), "identity uid")
    check(identity.home.is_absolute(), True, "absolute identity home")
    home = passwd_home()
    saved_home = os.environ.get("HOME")
    try:
        os.environ["HOME"] = "/poisoned-home"
        check(passwd_home(), home, "passwd home ignores HOME")
        check(detect_host_identity().home, home, "identity home ignores HOME")
        check(expand_user("~"), home, "tilde uses passwd home")
        check(expand_user("/abs"), Path("/abs"), "absolute path stays absolute")
    finally:
        if saved_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = saved_home

    mount = MountSpec(Path("/a"), False)
    check(plan_mounts([mount, mount]), [mount], "duplicate mount collapses")

    check(notify_service.route_environment({notify_service.ROUTE_ENV: "a" * 64}), {},
          "an incomplete notification grant cannot report events")
    route = {notify_service.ROUTE_ENV: "a" * 64, notify_service.SOCKET_ENV: "/tmp/fixture.sock"}
    check(notify.event_granted(route), True, "a session can report events")
    check(notify.event_granted(route | {notify.NOTIFY_OFF_ENV: "1"}), False, "session opt-out")
    check(notify.configured_credentials(Config().host.notifications), None, "no standalone destination by default")

    return n
