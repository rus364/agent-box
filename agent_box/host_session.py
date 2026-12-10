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
    box = sys.argv[1] in ("--capture", "--box-pane")
    overlay = sys.argv[1] in ("--overlay", "--overlay-git")
    source, *command = sys.argv[2:] if overlay or box else sys.argv[1:]
    if box:
        import re
        if not re.fullmatch("[0-9a-f]{32}", source):
            raise SystemExit("Invalid Herdr pane reference")
        # Container-local FIFO. No environment bytes are ever stored on disk,
        # including when tmux fails while another pane keeps the box alive.
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from agent_box.paths import CONTAINER_HERDR_IPC
        CONTAINER_HERDR_IPC.mkdir(mode=0o700, exist_ok=True)
        fifo = CONTAINER_HERDR_IPC / (source + ".fifo")
        if sys.argv[1] == "--capture":
            import subprocess
            import threading
            def write_environment():
                try:
                    with fifo.open("w") as stream:
                        json.dump(dict(os.environ), stream, ensure_ascii=True)
                except (BrokenPipeError, FileNotFoundError):
                    pass
            os.mkfifo(fifo, 0o600)
            try:
                threading.Thread(target=write_environment, daemon=True).start()
                rc = subprocess.call(command)
                raise SystemExit(128 - rc if rc < 0 else rc)
            finally:
                fifo.unlink(missing_ok=True)
        with fifo.open() as stream:
            environment = json.load(stream)
        fifo.unlink(missing_ok=True)
    elif source == "--direct":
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
