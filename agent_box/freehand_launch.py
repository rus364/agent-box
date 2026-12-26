"""Build one fresh Freehand role with only its selected billing source and scope."""
import os
from pathlib import Path
import shlex
import subprocess
import sys

from . import agy, freehand, paths, role_tools
from .atomicio import atomic_write_json
from .errors import AgentBoxError
from .external_launch import prepare, tracker_transport
from .freehand_auth import plan_broker
from .provider_runner import ProviderFailure, role_binary
from .speed import service_tier


def binary_name():
    return freehand.BINARY if agy.in_managed_workspace() else "freehand"


def role_environment(private, original, *, connection=None, config=None, check_path=None):
    from .runtime import COMMON_TRANSPORT_ENV

    cwd = private / "work"
    profile = private / "profile"
    for directory in (cwd, profile):
        directory.mkdir(mode=0o700)
    env = paths.anchor_ca_paths({
        key: value for key, value in original.items()
        if key in COMMON_TRANSPORT_ENV or tracker_transport(key) and key != "REQUEST_METHOD"
    })
    bypass = env.get("no_proxy", env.get("NO_PROXY", ""))
    bypass = ",".join(filter(None, (bypass, "127.0.0.1", "localhost")))
    env.update(HOME=str(private), FREEHAND_HOME=str(profile), LANG="C.UTF-8",
               TMPDIR=str(private), TEMP=str(private), TMP=str(private),
               PATH=os.defpath, NO_PROXY=bypass, no_proxy=bypass)
    bundled = agy.in_managed_workspace()
    if bundled:
        if not connection and getattr(config, "_freehand_state_mounted", False) is not True:
            raise ProviderFailure(freehand.STATE_UNAVAILABLE, "unavailable", stage="preflight")
        try:
            freehand.check_local_mounts(require_state=not connection)
        except AgentBoxError as exc:
            raise ProviderFailure(str(exc), "unavailable", stage="preflight") from None
    try:
        binary = role_binary(binary_name(), original, env, cwd, bundled=bundled, check_path=check_path)
        # This version has one model tool. A new version needs a fresh
        # confinement check before it receives any role secrets or input.
        probe = subprocess.run([binary, "--version"], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=15)
        if probe.returncode or freehand.version_number(probe.stdout) != freehand.IMAGE_VERSION:
            raise ValueError
    except ProviderFailure:
        raise
    except (AgentBoxError, OSError, ValueError, subprocess.SubprocessError):
        hint = " " + freehand.ENABLE_HINT if bundled else ""
        raise ProviderFailure(f"Managed roles require Freehand {freehand.IMAGE_VERSION}.{hint}",
                              "unavailable", stage="preflight") from None

    # Freehand uses bash -lc. Login profiles can replace PATH or even HOME
    # before the permitted command runs. Keep both lookups private.
    bin_dir = private / "bin"
    bin_dir.mkdir(mode=0o700)
    (bin_dir / "freehand").symlink_to(binary)
    bash = bin_dir / "bash"
    # MCP tool subprocesses have no use for the model credential.
    unset = f"unset {shlex.quote(freehand.key_name(connection))}\n" if connection else ""
    bash.write_text('#!/bin/sh\n' + unset + 'exec /bin/bash --noprofile --norc "$@"\n')
    bash.chmod(0o700)
    if not os.access(bash, os.X_OK) or os.pathsep in str(bin_dir):
        raise ProviderFailure("Freehand requires executable private temporary storage", "configuration",
                              stage="preflight")
    env["PATH"] = os.pathsep.join((str(bin_dir), os.defpath, paths.coordinator_path(original)))
    return binary, env, cwd


def installation(binary):
    """The entry point, its prefix and the interpreter environment it starts.

    Freehand starts the gate and the scope server again for every Bash call,
    so the interpreter running them shares the boundary as well.
    """
    resolved = Path(binary).resolve()
    # A virtual environment links its interpreter out of the tree; its own
    # prefix (pyvenv.cfg, site-packages) lies at the unresolved location.
    lexical = Path(os.path.abspath(binary))
    roots = [resolved, resolved.parent.parent, lexical, lexical.parent.parent]
    try:
        with open(resolved, "rb") as script:
            first = script.readline(4096)
    except OSError:
        first = b""
    if first.startswith(b"#!"):
        words = first[2:].split()
        # A console script names its environment's interpreter, possibly a
        # link out of a checkout-local virtual environment: keep its parent.
        if words and os.path.isabs(interpreter := os.fsdecode(words[0])) and Path(interpreter).name != "env":
            roots.append(Path(os.path.abspath(interpreter)).parent.parent)
            target = Path(interpreter).resolve()
            roots.extend((target, target.parent.parent))
    return tuple(roots)


def runtime_paths(root, binary, role):
    """Protect runtime files without hiding the whole checkout from disjoint grants."""
    project = Path(root).resolve()
    protected = (*installation(binary), *installation(sys.executable))
    if role == "worker":
        # A narrower grant can still name an individual module next to the script.
        protected += (Path(binary).resolve().parent,)
    return tuple(path for path in protected if not project.is_relative_to(path))


def managed(route, role, config, private, original, root, read_paths, *, redactions, stack):
    # Freehand 0.1.6 exposes only bash behind its pre_bash gate and receipt-checked
    # scope MCP server, so an ungranted worker gets scoped tools for the whole checkout.
    if role == "worker" and not route.get("assignment", {}).get("writes"):
        route = dict(route, assignment={**route.get("assignment", {}), "writes": ["./"]})

    def check_path(entry, target):
        # Each MCP call can import from the script directory. The prefix,
        # directory and script can each be a separate symlink.
        project = Path(root).resolve()
        script = Path(os.path.abspath(entry))
        locations = (script, Path(target), script.parent.resolve() / script.name, script.parent.parent.resolve())
        for grant in route.get("assignment", {}).get("writes", ()):
            if any(path.is_relative_to(project / grant) for path in locations):
                raise ProviderFailure("Worker write grant covers Freehand. "
                                      "Please install Freehand outside the checkout.",
                                      "configuration", stage="preflight")

    name = route.get("api_provider")
    binary, env, cwd = role_environment(private, original, connection=name, config=config,
                                        check_path=check_path if role == "worker" else None)
    profile = Path(env["FREEHAND_HOME"])
    model = route["model"]
    command = [binary]
    if not name:
        command.extend(["--provider", "openai-responses", "--model", model])
        env["FREEHAND_AUTH_BASE"] = stack.enter_context(plan_broker(binary, env, cwd, profile, redactions))
    if route["effort"] != "default":
        command.extend(["--effort", route["effort"]])
    command.extend(["-p", "-", "--json"])
    if name:
        command, env = prepare(command, name, "freehand", config, private, env, model=model)
        redactions.add(env[freehand.key_name(name)])

    server, failed = role_tools.server(route, role, private, root, read_paths, config=config,
                                       protected_paths=runtime_paths(root, binary, role))
    server.pop("type")
    server["env"] = {}
    allowed = {name.removeprefix("mcp__scope__") for name in role_tools.names(role)}
    # Keep both helpers on the scope server's frozen package and interpreter.
    *flags, script, _ = server["args"]
    package = Path(script).parent
    python = [server["command"], *flags]
    gate = shlex.join([*python, str(package / "freehand_gate.py"), str(private), *sorted(allowed)])
    settings = {}
    if tier := service_tier(route.get("speed", "inherit")):
        # A named Chat endpoint needs the same provider in config and argv,
        # otherwise Freehand discards provider-specific request fields.
        settings = ({"provider": "openai-chat", "request_extra": {"service_tier": tier}}
                    if name else {"service_tier": tier})
    atomic_write_json(profile / "config.json", {
        **settings, "hooks": {"pre_bash": [gate]}, "mcp_servers": {"scope": server}, "notify": "off",
    }, 0o600)
    supervised = [*python, str(package / "freehand_supervisor.py"), str(os.getpid()), *command]
    return supervised, env, cwd, model, allowed, failed
