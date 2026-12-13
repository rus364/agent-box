"""Private stdio MCP server for a single managed MiniMax role. Runs under python -I -S."""
import contextlib
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import subprocess
import sys
import tempfile


def tools(role):
    def tool(name, description, required, **fields):
        return dict(name=name, description=description, inputSchema=dict(
            type="object", required=required, additionalProperties=False,
            properties={k: {"type": v} for k, v in fields.items()}))
    result = [tool("inspect_path", "List a directory or read numbered UTF-8 lines. Start at line 1. Resume with start and character offset.",
                   ["path"], path="string", start="integer", limit="integer", offset="integer")]
    if role == "worker":
        result.append(tool("save_file", "Create or replace a project text file. Parent directories may be new.",
                           ["path", "text"], path="string", text="string", executable="boolean"))
        result.append(tool("remove_file", "Remove a regular project file.", ["path"], path="string"))
        result.append(tool("move_file", "Move a regular project file to a new path.",
                           ["path", "destination"], path="string", destination="string"))
    if role in ("reviewer", "sync"):
        result.append(tool("history", "List commits, optionally base..head, or show one commit patch. Full IDs. "
                           "Skip commits with skip. Page with start (line 1) and character offset.",
                           [], base="string", head="string", commit="string", skip="integer", start="integer", offset="integer"))
    if role == "sync":
        result.append(tool("tracker", "Use get, comments, search (task = query), comment (text), or update (text and revision).",
                           ["action", "task"], action="string", task="string", text="string", revision="string", include_done="boolean", comments="boolean"))
    return result


def history(root, args):
    def oid(key):
        value = args[key]
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value):
            raise ValueError
        return value

    skip = args.get("skip", 0)
    if type(skip) is not int or skip < 0:
        raise ValueError
    if "commit" in args:
        options = ["-1", "-p", "--diff-merges=first-parent", oid("commit")]
    else:
        options = ["--name-only", "-100", f"--skip={skip}"]
        if "base" in args or "head" in args:
            options.append(oid("base") + ".." + oid("head"))
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as out:
        # Resolve only system tools. Ambient Git settings could redirect even a
        # read-only query to a different checkout or trigger an external helper.
        env = dict(PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_ALLOW_PROTOCOL="")
        subprocess.run(["git", "--git-dir=.git", "--work-tree=.", "--no-pager", "--no-replace-objects",
                        "-c", "core.fsmonitor=false", "log", "--no-ext-diff", "--no-textconv", "--no-show-signature",
                        "--no-color", "--format=%H %s", *options, "--"], cwd=root,
                       stdout=out, stderr=subprocess.DEVNULL, env=env, timeout=20, check=True)
        out.seek(0)
        return page(out, args)


def tracker(root, config, args):
    action, task = args["action"], args["task"]
    if not isinstance(task, str) or not task or task.startswith("-"):
        raise ValueError
    cmd = [*config["launcher"], "tracker", action, task]
    if action == "get":
        cmd.append("--comments" if args.get("comments") else "--no-comments")
    elif action == "search":
        if args.get("include_done"):
            cmd.append("--include-done")
    elif action == "comment":
        cmd.extend(["--file", "-"])
    elif action == "update" and args.get("revision"):
        cmd.extend(["--revision", args["revision"], "--description-file", "-"])
    elif action != "comments":
        raise ValueError
    data = args["text"] if action in ("comment", "update") else ""
    env = dict(os.environ, **config["environment"])
    env.pop("AGENT_BOX_EXTERNAL_API_KEY", None)
    env["PATH"] = os.defpath
    env["AGENT_BOX_SYNC_EXECUTOR"] = "1"
    if action in ("comment", "update"):
        failed = Path(config["failed"])
        if failed.exists() or any(failed.parent.glob("pending-read-*")):
            raise ValueError
        env["AGENT_BOX_SYNC_PARENT"] = config["assignment"]["parent"]
    pending = None
    if action in ("get", "comments", "search"):
        key = hashlib.sha256(json.dumps(cmd).encode()).hexdigest()
        pending = Path(config["failed"]).with_name("pending-read-" + key)
    try:
        result = subprocess.run(cmd, cwd=root, env=env, input=data, text=True, capture_output=True, timeout=90)
        if result.returncode:
            raise ValueError
    except (OSError, ValueError, subprocess.SubprocessError):
        if pending is None:
            raise
        # MiniMax permanently fails a turn on an MCP tool error. Return a
        # diagnostic as data, and require this read to succeed before acceptance.
        pending.touch()
        return "Tracker read failed. Retry the same read before proceeding."
    if pending is not None:
        pending.unlink(missing_ok=True)
    return result.stdout


def file_tool(root, paths, name, args, writes=()):
    path = Path(args["path"])
    target = root / path
    write = name != "inspect_path"
    base = next((base for base in ([root] if write else [root, *paths]) if target.is_relative_to(base)), None)
    if base is None:
        raise ValueError
    parts = target.relative_to(base).parts
    if ".." in parts or ".git" in parts or write and not parts:
        raise ValueError
    if write and (".agent-box.json" in parts or not any(target.is_relative_to(root / p) for p in writes)):
        raise ValueError
    create = name in ("save_file", "destination")
    # Keep the directory open across replacement. Never follow a project link
    # or truncate an inode that could have another name outside the checkout.
    with contextlib.ExitStack() as stack:
        fd = None
        for part in [str(base), *parts[:-1]]:
            if create and fd is not None:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, dir_fd=fd)
            fd = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
        leaf = parts[-1] if parts else "."
        try:
            info = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            if not create:
                raise
            info = None
        if info and not stat.S_ISREG(info.st_mode) and (write or not stat.S_ISDIR(info.st_mode)):
            raise ValueError
        if name == "remove_file":
            os.unlink(leaf, dir_fd=fd)
            return "Removed"
        if name == "move_file":
            file_tool(root, paths, "destination", dict(path=args["destination"], source=(fd, leaf)), writes)
            return "Moved"
        if name == "destination":
            # Keep both parent descriptors pinned through one no-replace rename.
            from agent_box.atomicio import _rename_shared_file
            source, old = args["source"]
            _rename_shared_file(f"/proc/self/fd/{source}/{old}", f"/proc/self/fd/{fd}/{leaf}", exchange=False)
            return
        if write:
            tmp, temp = tempfile.mkstemp(dir=f"/proc/self/fd/{fd}")
            try:
                with os.fdopen(tmp, "w", encoding="utf-8") as out:
                    out.write(args["text"])
                    mode = info.st_mode & 0o777 if info else 0o600
                    if "executable" in args:
                        if type(args["executable"]) is not bool:
                            raise ValueError
                        mode = mode | stat.S_IXUSR if args["executable"] else mode & ~0o111
                    os.fchmod(out.fileno(), mode)
                os.replace(temp, leaf, dst_dir_fd=fd)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temp)
            return "Saved"
        src = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        stack.callback(os.close, src)
        if not os.path.samestat(info, os.fstat(src)):
            raise ValueError
        if stat.S_ISDIR(info.st_mode):
            lines = (entry + "\n" for entry in sorted(os.listdir(src)) if entry != ".git")
        else:
            lines = stack.enter_context(os.fdopen(src, encoding="utf-8", closefd=False))
        return page(lines, args)


def page(lines, args):
    start, count = args.get("start", 1), args.get("limit", 200)
    offset = args.get("offset", 0)
    if type(offset) is not int or offset < 0 or start < 1 or not 1 <= count <= 2000:
        raise ValueError
    result = []
    size = 0
    for i, line in enumerate(lines, 1):
        if i < start:
            continue
        if i == start:
            line = line[offset:]
        if i >= start + count or size == 65536:
            result.append(f"[more at line {i}]")
            break
        if size + len(line) > 65536:
            take = 65536 - size
            cursor = take + (offset if i == start else 0)
            result.append(f"{i}\t{line[:take]}\n[more at line {i}, offset {cursor}]")
            break
        result.append(f"{i}\t{line}")
        size += len(line)
    return "".join(result)


def serve(config):
    role = config["role"]
    root = Path(config["root"])
    catalog = tools(role)
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method = request.get("method")
        params = request.get("params", {})
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        if method == "initialize":
            result = dict(protocolVersion=params["protocolVersion"], capabilities={"tools": {}},
                          serverInfo=dict(name="agent-box", version="1"))
        elif method == "tools/list":
            result = {"tools": catalog}
        elif method == "ping":
            result = {}
        elif method == "tools/call":
            try:
                name, args = params["name"], params["arguments"]
                if name not in [tool["name"] for tool in catalog]:
                    raise ValueError
                if name == "tracker":
                    text = tracker(root, config, args)
                elif name == "history":
                    text = history(root, args)
                else:
                    text = file_tool(root, list(map(Path, config["paths"])), name, args,
                                     config["assignment"].get("writes", ()))
                result = {"content": [{"type": "text", "text": text}]}
            except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
                if params.get("name") != "inspect_path":
                    Path(config["failed"]).touch()
                result = {"isError": True, "content": [{"type": "text", "text": "Operation failed or outside scope"}]}
        else:
            reply["error"] = {"code": -32601, "message": "Unknown method"}
            print(json.dumps(reply), flush=True)
            continue
        print(json.dumps({**reply, "result": result}), flush=True)


if __name__ == "__main__":
    # Under -I the installed package root must be explicit, never the caller's cwd.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    serve(json.loads(Path(sys.argv[1]).read_text()))
