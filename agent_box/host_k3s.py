"""Shared cluster policy and native consumers, serialized by the workspace lock.

The tmux client is not an owner: its pane survives detach. A reservation is
handed to the pane runner, which records both itself and its actual child so
an abruptly killed launcher cannot make a surviving agent lose its cluster.
"""
from __future__ import annotations

import copy
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import uuid

from . import k3s, migrations, pidfd, runtime_bundle
from .atomicio import atomic_write_json
from .config import Config
from .errors import AgentBoxError
from .paths import PACKAGE_ROOT, host_admission_lock
from .sessions import shell_status
from .workspace import Workspace

FILE = "host-cluster.json"
ENV = "AGENT_BOX_HOST_CLUSTER"
CHILD_ENV = "AGENT_BOX_HOST_CLUSTER_CHILD"
SCHEMA = migrations.Schema("host cluster ownership")


def identity(pid=None):
    pid = os.getpid() if pid is None else pid
    return {"pid": pid, "pid_start": pidfd.process_start_ticks(pid),
            "boot_id": pidfd.boot_id()}


def alive(process):
    pid = process.get("pid")
    if not isinstance(pid, int) or pid <= 0 or process.get("boot_id") != pidfd.boot_id():
        return False
    start = pidfd.process_start_ticks(pid)
    if not start or start != process.get("pid_start"):
        return False
    try:
        # An orphan can remain as a zombie until its reaper runs; it uses no API.
        return Path(f"/proc/{process['pid']}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        # The process can disappear before open or while reading proc stat.
        return False


def pane_alive(owner):
    if owner.get("pending") and (name := owner.get("session")):
        from .sessions import desktop_session, tmux_sessions
        return name in tmux_sessions(None, host_root=Path(owner["host_root"]), desktop=desktop_session(name))
    return False


def children(owner):
    return [owner.get("child", {}), *owner.get("descendants", [])]


def children_alive(owner):
    return any(alive(process) for process in children(owner))


def load(root):
    path = root / FILE
    try:
        try:
            contents = path.read_bytes()
        except FileNotFoundError:
            return None
        data = SCHEMA.prepare(json.loads(contents))
        settings = Config.from_dict({"box": data["box"]})
        if (settings.box.k3s.validate() or not isinstance(data["owners"], dict)
                or type(data["box"]["k3s"]["enabled"]) is not bool
                or not isinstance(data["runtime"], str)
                or not isinstance(data["project"], str) or not Path(data["project"]).is_absolute()):
            raise ValueError()
        for owner in data["owners"].values():
            if not isinstance(owner, dict) or not isinstance(owner["process"], dict):
                raise ValueError()
            if "child" in owner and not isinstance(owner["child"], dict):
                raise ValueError()
            if (not isinstance(owner.get("descendants", []), list)
                    or any(not isinstance(child, dict) for child in owner.get("descendants", []))):
                raise ValueError()
        data["owners"] = {key: owner for key, owner in data["owners"].items()
                          if alive(owner["process"]) or children_alive(owner) or pane_alive(owner)}
        return data
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise AgentBoxError(f"cannot read host cluster ownership at {path}; preserve it and repair before retrying") from exc


def save(root, data):
    root.mkdir(parents=True, exist_ok=True)
    atomic_write_json(root / FILE, {**data, "format_version": 1}, 0o600)


def has_owners(root):
    data = load(root)
    return bool(data and data["owners"])


def require_cluster_profile(root):
    if k3s.foreign_cluster_in_use(root):
        raise AgentBoxError("another state profile owns this project's k3s cluster. "
                            "Use its original AGENT_BOX_STATE_DIR or stop the cluster there first.")


def uninstall_admissions() -> set[str]:
    """Find unfinished releases and refuse ownership by any other state profile."""
    from . import paths, runtime
    workspaces = set()
    for path in paths.HOST_PRIVATE_STATE_ROOT.glob("k3s-admission-*"):
        workspace_id = path.name.removeprefix("k3s-admission-")
        if not re.fullmatch(r"[0-9a-f]{16}", workspace_id):
            continue
        require_cluster_profile(runtime.workspace_state_root(workspace_id))
        workspaces.add(workspace_id)
    return workspaces


def refuse_owners(root):
    """Guard destructive workspace commands before their first mutation."""
    require_cluster_profile(root)
    data = load(root)
    if data and data["owners"]:
        raise AgentBoxError("host sessions still use this project's environment; "
                            "end them with agent-box --host stop before stopping or removing the workspace")
    if data and data["box"]["k3s"]["enabled"]:
        local_podman()


def box_policy(root, workspace):
    """Avoid requiring Podman for a host project that never created a box."""
    from . import runtime
    local_policy = any(root.glob("box-*.json"))
    if not local_policy and not k3s.last_admission(root.name)[1]:
        return None
    box = runtime.inspect_workspace_container(runtime.workspace_container_name(workspace))
    if runtime.workspace_box_recreatable(box):
        return None
    if not local_policy:
        raise AgentBoxError("running box has no creation policy in this state profile. "
                            "Use the original AGENT_BOX_STATE_DIR or stop the box first.")
    if box.get("State", {}).get("Status") != "paused":
        runtime.require_workspace_launchable(box)
    labels = box.get("Config", {}).get("Labels") or {}
    incompatible = "running workspace uses an incompatible runtime; stop and relaunch before joining from --host"
    if (labels.get(runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL) != root.name
            or labels.get(runtime.WORKSPACE_CONTAINER_LABEL) != "true"):
        raise AgentBoxError(incompatible)
    policy_id = labels.get(runtime.WORKSPACE_CONTAINER_POLICY_LABEL, "")
    if not re.fullmatch("[0-9a-f]{32}", policy_id):
        raise AgentBoxError("running workspace has no readable creation policy; stop and relaunch")
    try:
        policy = runtime.read_box_policy(root, policy_id)["box"]
        # Config parsing defaults a malformed flag to off, which would skip the runtime
        # match; the host record that inherits this policy must stay readable by load().
        if (type(policy["k3s"]["enabled"]) is not bool
                or Config.from_dict({"box": policy}).box.k3s.validate()):
            raise ValueError()
        shared = _shares_cluster(root, policy)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise AgentBoxError("cannot read the running workspace box's creation policy; stop and relaunch") from None
    if labels.get(runtime.WORKSPACE_RUNTIME_LABEL) != runtime_bundle.identity(PACKAGE_ROOT) and shared:
        raise AgentBoxError(incompatible)
    return policy


def apply(config, options, policy):
    """Only shared sidecar choices are inherited; host credentials stay native."""
    shared = Config.from_dict({"box": policy})
    if "k3s" in options.overrides and options.overrides["k3s"] != shared.box.k3s.enabled:
        raise AgentBoxError("explicit k3s choice conflicts with the running project environment; "
                            "stop all project sessions and relaunch with that option")
    config.box.k3s = copy.deepcopy(shared.box.k3s)
    config._cluster_policy = shared.box.k3s.to_dict()


def _shares_cluster(root, box):
    # Sessions must share a runtime only while they share a cluster or the last
    # exit may stop one. Retained data and its disposal token wait for an explicit
    # stop, so checking them would block cluster-free joins after every update.
    config = Config.from_dict({"box": box})
    policy = k3s.cleanup_policy(root, config.box.k3s)
    return config.box.k3s.enabled or (policy.enabled and policy.lifetime == "box")


def _runtime_mismatch(root, data):
    return data["runtime"] != runtime_bundle.identity(PACKAGE_ROOT) and _shares_cluster(root, data["box"])


def inherit(config, options, root):
    """Called under the workspace lock before a container's creation."""
    require_cluster_profile(root)
    data = load(root)
    if data and data.get("stopping"):
        raise AgentBoxError("host sessions are stopping; retry after agent-box --host stop finishes")
    if data and data["owners"]:
        if _runtime_mismatch(root, data):
            raise AgentBoxError("host sessions use an incompatible runtime; end them and relaunch")
        apply(config, options, data["box"])
    return data


def verify(config, root):
    require_cluster_profile(root)
    data = load(root)
    if not data or not data["owners"]:
        return
    expected = Config.from_dict({"box": data["box"]})
    if _runtime_mismatch(root, data) or config.box.k3s.to_dict() != expected.box.k3s.to_dict():
        raise AgentBoxError("project cluster policy changed during startup; retry the launch")
    if config.box.k3s.enabled and not k3s.matches_running(root.name, config.box.k3s, root / "k3s", Path(data["project"])):
        raise AgentBoxError("shared k3s is unavailable or incompatible; stop project sessions and relaunch")


def kept_api_port(root, settings, project):
    """The port a running sidecar brings into the next box; a box-scoped one restarts with another."""
    data = load(root)
    if not (data and data["owners"]) and k3s.cleanup_policy(root, settings).lifetime == "box":
        return None
    return k3s.api_port(root.name) if k3s.matches_running(root.name, settings, root / "k3s", project) else None


def local_podman():
    from . import runtime
    if runtime.inside_box():
        raise AgentBoxError("host k3s is unavailable inside a workspace box; launch on the Linux Podman host")
    runtime.host_podman.require()


def reserve(config, options, workspace):
    with admission_lock():
        return _reserve(config, options, workspace)


@contextmanager
def admission_lock(*, exclusive=False):
    """Uninstall excludes new owners; unrelated workspace starts can overlap."""
    from . import runtime
    with runtime.host_coordination_lock(host_admission_lock(), shared=not exclusive):
        yield


def _admit(config, options, workspace, root):
    """Apply the shared policy and every refusal that precedes the first write; the caller holds the lock."""
    from . import runtime
    runtime.herdr.check_recovery_admission()
    data = inherit(config, options, root)
    policy = box_policy(root, workspace)
    if policy is not None:
        apply(config, options, policy)
    runtime.herdr.check_admitted_access(config)
    needs_cleanup = policy is None and (not data or not data["owners"])
    # Both starting and cleaning up a previous cluster use this endpoint.
    # Reject unsupported topology before changing its resources or policy.
    if (config.box.k3s.enabled or needs_cleanup and
            (data and data["box"]["k3s"]["enabled"] or (root / "k3s").is_dir())):
        local_podman()
    if config.box.k3s.enabled and not runtime.shutil.which("kubectl"):
        raise AgentBoxError("host k3s requires kubectl on the host; install it before launching")
    if policy is not None:
        verify(config, root)
    elif config.box.k3s.enabled and not runtime.workspace_box_recreatable(
            runtime.inspect_workspace_container(runtime.workspace_container_name(workspace))):
        raise AgentBoxError("running box has no creation policy in this state profile. "
                            "Use the original AGENT_BOX_STATE_DIR or stop the box first.")
    if (config.box.k3s.enabled and not needs_cleanup
            and not k3s.matches_running(root.name, config.box.k3s, root / "k3s", workspace.host_root)):
        raise AgentBoxError("shared k3s is unavailable or incompatible; stop project sessions and relaunch")
    return data, policy, needs_cleanup


def check_launch(config, options, workspace):
    """Refuse a predictable cluster failure while nothing is written; reserve decides again under its lock."""
    from . import runtime
    config = copy.deepcopy(config)
    root = runtime.workspace_runtime_state(workspace).root
    with runtime.workspace_transition_lock(workspace):
        _, _, starts = _admit(config, options, workspace, root)
        if starts and config.box.k3s.enabled:
            k3s.check_start(root, config.box.k3s, workspace.host_root)


def _reserve(config, options, workspace):
    from . import runtime
    state = runtime.workspace_runtime_state(workspace)
    root = state.root
    with runtime.workspace_transition_lock(workspace):
        data, policy, needs_cleanup = _admit(config, options, workspace, root)
        checked = None
        if needs_cleanup and config.box.k3s.enabled:
            # A detached box may have ended without a launcher to clean up.
            # Both modes must apply its recorded policy before creating a new one.
            checked = runtime.release_k3s(workspace, config, state, replacement=config.box.k3s)
        if not data or not data["owners"]:
            if not data:
                host_root = runtime.HOST_SESSIONS_ROOT / root.name
                if host_root.is_dir() and runtime.shutil.which("tmux") and runtime.tmux_sessions(None, host_root=host_root):
                    raise AgentBoxError("existing host sessions have no shared cluster policy; end them and relaunch")
            prior = data
            data = {"box": {"k3s": config.box.k3s.to_dict()},
                    "runtime": runtime_bundle.identity(PACKAGE_ROOT), "owners": {},
                    "project": str(workspace.host_root)}
            # A first persistent start must remain discoverable by --host stop
            # even if probing fails. Stop verifies the volume before disposal.
            if policy is None and config.box.k3s.enabled and config.box.k3s.lifetime == "persistent":
                previous = Config.from_dict({"box": prior["box"]}) if prior else runtime.last_box_config(state, Config())
                if (previous and not previous.box.k3s.enabled) or not k3s.has_volume(root.name):
                    save(root, data)
        started_cluster = None
        try:
            if config.box.k3s.enabled:
                started_cluster = k3s.ensure(root.name, config.box.k3s, root / "k3s", workspace.host_root,
                                             checked_spec=checked)
                # Probe through the same host kubeconfig the agent will receive.
                result = subprocess.run(
                    ["kubectl", "--kubeconfig", str(k3s.kubeconfig_path(root / "k3s")),
                     "--request-timeout=10s", "get", "--raw=/readyz"],
                    capture_output=True, text=True, timeout=15)
                if result.returncode or result.stdout.strip() != "ok":
                    raise AgentBoxError("host cannot reach the managed k3s API: " + result.stderr.strip())
            token = uuid.uuid4().hex
            config._cluster_policy = config.box.k3s.to_dict()
            data["owners"][token] = {"process": identity(), "pending": True}
            runtime.record_workspace_path(root.name, str(workspace.host_root))
            save(root, data)
            if config.box.k3s.enabled or needs_cleanup:
                try:
                    _commit_cluster(root, config.box.k3s)
                except BaseException:
                    # No runner has received this token yet. Do not leave a
                    # live reservation if the ownership transfer failed.
                    del data["owners"][token]
                    save(root, data)
                    raise
        except BaseException:
            if started_cluster is not None and started_cluster.rollback:
                try:
                    runtime.release_k3s(workspace, config, state, failed_start=started_cluster)
                except (AgentBoxError, OSError, subprocess.SubprocessError) as exc:
                    runtime.warn(f"could not release the host cluster: {exc}")
            raise
    return root, token


def release(root, token, *, pending=False):
    from . import runtime
    with runtime.workspace_transition_at(root):
        data = load(root)
        if not data:
            return
        owner = data["owners"].get(token)
        if owner and (not pending or owner.get("pending")):
            # A killed supervisor may leave its child alive; never drop that owner.
            if not children_alive(owner) and not pane_alive(owner):
                data["owners"].pop(token, None)
        save(root, data)
        if not data["owners"]:
            cleanup(root, data)


def release_after_launch(root, token, *, pending=False):
    """Keep cleanup diagnostics separate from the agent status or launch error."""
    from . import runtime
    try:
        release(root, token, pending=pending)
    except (AgentBoxError, OSError, subprocess.SubprocessError, ValueError) as exc:
        runtime.warn(f"could not release the host session: {exc}")


def register_tmux(reservation, session, host_root):
    from . import runtime
    root_text, token = json.loads(reservation)
    root = Path(root_text)
    with runtime.transition_lock_at(root / runtime.WORKSPACE_LOCK_FILE):
        data = load(root)
        if not data or token not in data["owners"] or data.get("stopping"):
            raise AgentBoxError("host session reservation expired; relaunch")
        data["owners"][token].update(session=session, host_root=str(host_root))
        save(root, data)


def cleanup(root, data, *, explicit=False):
    from . import runtime
    config = Config.from_dict({"box": data["box"]})
    settings = k3s.cleanup_policy(root, config.box.k3s)
    if not settings.enabled or k3s.foreign_cluster_in_use(root):
        return
    if not (root / "k3s").is_dir():
        return
    local_podman()
    workspace = Workspace(Path(data["project"]), Path(data["project"]))
    box = runtime.inspect_workspace_container(runtime.workspace_container_name(workspace))
    if not runtime.workspace_box_recreatable(box):
        return
    if explicit or settings.lifetime == "box":
        k3s.stop(root.name, settings, root / "k3s")


def _commit_cluster(root, settings):
    """Only a published box or host reservation can withdraw a previous cluster."""
    if settings.enabled:
        k3s.admit(root, settings)
    elif (root / "k3s").is_dir():
        require_cluster_profile(root)
        k3s.stop(root.name, replace(settings, persistent_data=True), root / "k3s")


def record_box(config, root):
    """Keep a former host environment's cleanup policy current after box creation."""
    data = load(root)
    if data and not data["owners"]:
        data["box"] = {"k3s": config.box.k3s.to_dict()}
        data["runtime"] = runtime_bundle.identity(PACKAGE_ROOT)
        save(root, data)
    _commit_cluster(root, config.box.k3s)


def _spawn(root, token, data, command, environment, *, descendant=False, **kwargs):
    """Under the workspace lock, make ownership durable before allowing exec."""
    from . import runtime
    process = None
    read_fd, write_fd = os.pipe()
    try:
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", str(runtime.HOST_SESSION_RUNNER), "--gate", str(read_fd), *command],
            env=environment, pass_fds=(*kwargs.pop("pass_fds", ()), read_fd), **kwargs)
        os.close(read_fd)
        read_fd = None
        owner = data["owners"][token]
        if descendant:
            owner.setdefault("descendants", []).append(identity(process.pid))
        else:
            owner["child"] = identity(process.pid)
        save(root, data)
        os.write(write_fd, b"1")
        return process
    except BaseException:
        if process is not None:
            process.kill()
            process.wait()
        raise
    finally:
        if read_fd is not None:
            os.close(read_fd)
        os.close(write_fd)


@contextmanager
def _active_reservation(reservation):
    from . import runtime
    root_text, token = json.loads(reservation)
    root = Path(root_text)
    with runtime.transition_lock_at(root / runtime.WORKSPACE_LOCK_FILE):
        data = load(root)
        if not data or token not in data["owners"] or data.get("stopping"):
            raise AgentBoxError("host session reservation expired; relaunch")
        yield root, token, data


def probe_environment(env=None):
    """Capability checks run the provider before its supervised launch."""
    return {k: v for k, v in (os.environ if env is None else env).items() if k != CHILD_ENV}


def popen(command, *, env=None, **kwargs):
    """Internal supervisors register their actual agents before starting them."""
    environment = dict(os.environ if env is None else env)
    reservation = environment.pop(CHILD_ENV, None)
    if reservation is None:
        return subprocess.Popen(command, **({"env": env} if env is not None else {}), **kwargs)
    with _active_reservation(reservation) as (root, token, data):
        return _spawn(root, token, data, command, environment, descendant=True, **kwargs)


def supervisor(command):
    from . import runtime
    args = runtime.helper_arguments(command, container=False)
    return bool(args) and args[0] in {"_herdr-pane", "_external", "_session"}


def register_provider(command):
    """Herdr can fork a PTY child or exec in place. Register the PID that will survive exec."""
    reservation = os.environ.pop(CHILD_ENV, None)
    if reservation is None:
        return
    with _active_reservation(reservation) as (root, token, data):
        owner = data["owners"][token]
        current = identity()
        if current not in children(owner):
            owner.setdefault("descendants", []).append(current)
            save(root, data)
    if supervisor(command):
        os.environ[CHILD_ENV] = reservation


def run(command, environment):
    """The actual pane/direct runner owns the child, not the attaching client."""
    from . import runtime
    root_text, token = json.loads(environment.pop(ENV))
    root = Path(root_text)
    process = None
    # Only agent-box's own supervisors receive the child-registration token.
    # Ordinary agents and their tools must not adopt that internal capability.
    environment.pop(CHILD_ENV, None)
    if supervisor(command):
        environment[CHILD_ENV] = json.dumps([root_text, token])

    def forward(signum, frame):
        if process is not None and process.poll() is None:
            process.send_signal(signum)

    previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
    try:
        with runtime.transition_lock_at(root / runtime.WORKSPACE_LOCK_FILE):
            data = load(root)
            if not data or token not in data["owners"] or data.get("stopping"):
                raise AgentBoxError("host session reservation expired; relaunch")
            data["owners"][token] = {"process": identity()}
            save(root, data)
            process = _spawn(root, token, data, command, environment)
        return shell_status(process.wait())
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        release_after_launch(root, token)


def stop(root):
    """Signal only verified owners, then prove they ended before cluster cleanup."""
    from . import runtime
    with runtime.transition_lock_at(root / runtime.WORKSPACE_LOCK_FILE):
        data = load(root)
        if not data:
            return []
        if data["box"]["k3s"]["enabled"]:
            local_podman()
        tokens = list(data["owners"])
        data["stopping"] = True
        save(root, data)
        for owner in data["owners"].values():
            if pane_alive(owner):
                runtime.stop_detachable_session(owner["session"], Path(owner["host_root"]))
            for process in [*children(owner), owner["process"]]:
                if not alive(process):
                    continue
                try:
                    fd = pidfd.open_process(process["pid"])
                    try:
                        # The recorded owner may have exited before we pinned its PID.
                        if alive(process):
                            pidfd.send_signal(fd, signal.SIGTERM)
                    finally:
                        os.close(fd)
                except ProcessLookupError:
                    continue
                except OSError as exc:
                    raise AgentBoxError(
                        f"Cannot stop a host session safely ({exc}). End it and retry agent-box --host stop."
                    ) from exc
    deadline = time.monotonic() + 10
    while True:
        with runtime.workspace_transition_at(root):
            data = load(root)
            if not data or not data["owners"]:
                if data:
                    cleanup(root, data, explicit=True)
                    data.pop("stopping", None)
                    save(root, data)
                return tokens
        if time.monotonic() >= deadline:
            raise AgentBoxError("host sessions have not exited; cluster and data retained; end them and retry")
        time.sleep(0.05)
