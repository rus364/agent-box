"""Consume one launch's private environment inside an existing tmux server."""
import json
import os
from pathlib import Path
import sys


def main():
    if sys.argv[1] == "--gate":
        fd = int(sys.argv[2])
        try:
            admitted = os.read(fd, 1) == b"1"
        finally:
            os.close(fd)
        if admitted:
            os.execvpe(sys.argv[3], sys.argv[3:], os.environ)
        return
    if sys.argv[1] == "--capture":
        path = Path(sys.argv[2])
        # This exec owns the handoff until it starts tmux. Its environment includes
        # the image defaults and this invocation's secret-by-name forwarding.
        with path.open("r+") as stream:
            environment = dict(os.environ) | json.load(stream)
            stream.seek(0)
            json.dump(environment, stream, ensure_ascii=True)
            stream.truncate()
        os.execvp(sys.argv[3], sys.argv[3:])
    overlay = sys.argv[1] in ("--overlay", "--overlay-git")
    source, *command = sys.argv[2:] if overlay or sys.argv[1] == "--box-pane" else sys.argv[1:]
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
    for name in ("TERM", "TMUX", "TMUX_PANE"):
        if name in os.environ:
            environment[name] = os.environ[name]
    if not overlay and sys.argv[1] != "--box-pane" and "AGENT_BOX_HOST_CLUSTER" in environment:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from agent_box import host_k3s
        raise SystemExit(host_k3s.run(command, environment))
    os.execvpe(command[0], command, environment)


if __name__ == "__main__":
    main()
