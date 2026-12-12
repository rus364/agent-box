"""Run unittest discovery with disposable integration paths and pipe-backed stdio."""
import importlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parent.parent


def isolated_environment(directory):
    # A workspace session exports its runtime config, notification credentials
    # and flags; the suite must see only its own fixtures, never the caller's.
    env = {name: value for name, value in os.environ.items() if not name.startswith("AGENT_BOX_")}
    # Workflow routing reads the calling agent and Claude's native overrides.
    for name in ("CLAUDECODE", "CODEX_THREAD_ID", "CLAUDE_CODE_EFFORT_LEVEL", "CLAUDE_CODE_SUBAGENT_MODEL"):
        env.pop(name, None)
    for name, child in {
        "XDG_CONFIG_HOME": "xdg-config", "XDG_DATA_HOME": "xdg-data",
        "XDG_CACHE_HOME": "cache", "XDG_STATE_HOME": "xdg-state",
        "AGENT_BOX_STATE_DIR": "state", "AGENT_BOX_CONFIG_DIR": "config",
        "AGENT_BOX_WORKFLOW_STATE": "workflow", "AGENT_BOX_AGENTS_DIR": "agents",
        "HERDR_APP_HOME": "herdr-app", "CLAUDE_CONFIG_DIR": "claude", "CODEX_HOME": "codex",
        "MINIMAX_DATA_DIR": "minimax",
        "CODEX_AUTH_PATH": "codex/auth.json",
        "CLAUDE_CREDENTIALS_PATH": "claude/.credentials.json",
    }.items():
        env[name] = str(directory / child)
    # Keep subprocess discovery independent of developer-installed commands; the
    # guard directory main fills shadows the host's podman.
    env["PATH"] = os.pathsep.join((str(directory / "guard-bin"), str(directory / "bin"), os.defpath))
    env["PYTHONPATH"] = str(ROOT)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def reload_test_paths():
    """Recompute environment-derived paths while retaining the runner's fixed roots."""
    from agent_box import paths

    private_root, lock_root = paths.HOST_PRIVATE_STATE_ROOT, paths.HOST_LOCK_ROOT
    profiles_home = paths.MCODE_PROFILES_HOME
    try:
        return importlib.reload(paths)
    finally:
        paths.HOST_PRIVATE_STATE_ROOT = private_root
        paths.HOST_LOCK_ROOT = lock_root
        paths.MCODE_PROFILES_HOME = profiles_home


def isolate_fixed_paths():
    from agent_box import links, paths

    # These defaults deliberately use passwd home in production, not env paths.
    directory = Path(os.environ["AGENT_BOX_STATE_DIR"]).parent
    links.LINKS_RUNTIME_DIR = directory / "links"
    paths.HOST_PRIVATE_STATE_ROOT = directory / "private-host-state"
    paths.HOST_LOCK_ROOT = directory / "host-locks"
    paths.MCODE_PROFILES_HOME = directory
    # Fixtures may create a handoff before running the launcher's first admission.
    paths.HOST_LOCK_ROOT.mkdir(mode=0o700, exist_ok=True)


def run_child(arguments):
    import unittest

    sys.path.insert(0, str(ROOT))
    isolate_fixed_paths()
    unittest.main(module=None, argv=[sys.argv[0], *arguments])


def main(arguments):
    with tempfile.TemporaryDirectory(prefix="agent-box-tests-") as tmp:
        # A test that reaches the real podman passes only where Podman happens
        # to work, as launch tests did until CI ran on a host without it.
        podman = Path(tmp) / "guard-bin" / "podman"
        podman.parent.mkdir()
        podman.write_text("#!/bin/sh\necho 'a test reached the real podman; patch it out' >&2\nexit 127\n")
        podman.chmod(0o755)
        command = [sys.executable, str(Path(__file__).resolve()), "--child",
                   *(arguments or ["discover", "-s", "tests"])]
        # Pipes keep the suite noninteractive even when this wrapper has a PTY;
        # individual terminal tests create their own PTYs.
        with subprocess.Popen(command, cwd=ROOT, env=isolated_environment(Path(tmp)),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT) as process:
            for line in process.stdout:
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
            return process.wait()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        run_child(sys.argv[2:])
    else:
        raise SystemExit(main(sys.argv[1:]))
