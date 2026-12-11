"""Consume one launch's private environment for a pane or a direct box process."""
import json
import os
from pathlib import Path
import sys


def main():
    if sys.argv[1] == "--gate":
        fd = int(sys.argv[2])
        with os.fdopen(fd, "r+b", buffering=0) as gate:
            request = gate.read(1)
            if request not in (b"1", b"2"):
                return
            # A successful exec closes this descriptor. A failed exec must
            # signal the error before the runner itself closes it.
            os.set_inheritable(fd, False)
            if request == b"2":
                gate.write(b"1")
            try:
                os.execvpe(sys.argv[3], sys.argv[3:], os.environ)
            except BaseException as exc:
                if request == b"2":
                    gate.write(b"0")
                if isinstance(exc, OSError):
                    print(f"agent-box: cannot start {sys.argv[3]}: {exc.strerror}", file=sys.stderr)
                    raise SystemExit(127 if isinstance(exc, FileNotFoundError) else 126) from None
                raise
    confirmation = None
    if sys.argv[1] == "--confirm":
        confirmation = Path(sys.argv[2])
        del sys.argv[1:3]
    overlay = sys.argv[1] in ("--overlay", "--overlay-git", "--overlay-direct")
    source, *command = sys.argv[2:] if overlay else sys.argv[1:]
    if source == "--direct":
        environment = dict(os.environ)
    else:
        path = Path(source)
        try:
            environment = json.loads(path.read_text())
        finally:
            path.unlink(missing_ok=True)
        if overlay:
            inherited = dict(os.environ)
            if sys.argv[1] == "--overlay-git":
                inherited = {key: value for key, value in inherited.items() if not key.startswith("GIT_")}
            environment = inherited | environment
    # These identify the new pane, not the caller's possibly nested tmux.
    if sys.argv[1] != "--overlay-direct":
        for name in ("TERM", "TMUX", "TMUX_PANE"):
            if name in os.environ:
                environment[name] = os.environ[name]
    if not overlay and "AGENT_BOX_HOST_CLUSTER" in environment:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from agent_box import host_k3s
        raise SystemExit(host_k3s.run(command, environment))
    if confirmation is not None:
        import signal
        import subprocess
        child = subprocess.Popen(command, env=environment)
        # The foreground process group receives terminal signals together.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            confirmation.touch(mode=0o600, exist_ok=False)
        except OSError as exc:
            print(f"agent-box: cannot confirm child startup: {exc}", file=sys.stderr)
        status = child.wait()
        raise SystemExit(status if status >= 0 else 128 - status)
    os.execvpe(command[0], command, environment)


if __name__ == "__main__":
    main()
