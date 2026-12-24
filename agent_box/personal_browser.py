"""Connect through the official extension on the local desktop."""
from contextlib import contextmanager, suppress
from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import sys
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from .errors import AgentBoxError
from .extension_token import EXTENSION, read_token
from .paths import STATE_ROOT, browser_user_data_dir

SERVER = "agent_box_personal_browser"
STORE = f"https://chromewebstore.google.com/detail/playwright-extension/{EXTENSION}"
MANAGE_URL = f"chrome-extension://{EXTENSION}/manage.html"
OPENER_SHUTDOWN_TIMEOUT = 3
TOKEN_ENV = "PLAYWRIGHT_MCP_EXTENSION_TOKEN"
TOKEN_PLACEHOLDER = "agent-box-host-token-placeholder"
TOKEN_ARGUMENT = f"--env={TOKEN_ENV}={TOKEN_PLACEHOLDER}"
# Leaves time to load a closed profile, wait for a new token and still approve the consent page.
CONNECT_TIMEOUT = 45
CONNECT_ARGUMENT = f"--env=PLAYWRIGHT_MCP_CDP_TIMEOUT={CONNECT_TIMEOUT * 1000}"
# Without a token a person approves the consent page, whenever they get to it.
CONSENT_ARGUMENT = "--env=PLAYWRIGHT_MCP_CDP_TIMEOUT=0"
TOKEN_POLL_TIMEOUT = 10
# A browser writing to its storage during the scan makes one read inconclusive.
TOKEN_RETRY_TIMEOUT = 1.5
TOKEN_TIMEOUT = f"Playwright extension did not connect within {CONNECT_TIMEOUT}s after opening the connect page."

# The pinned MCP runtime invokes this as its browser executable. Only the
# connection URL crosses the socket; the host alone selects browser and profile.
OPENER = """#!/usr/bin/env node
const net = require('node:net');
const url = process.argv.at(-1);
const s = net.createConnection('/agent-box-opener/open.sock');
s.setTimeout(5000, () => s.destroy());
s.on('connect', () => s.end(JSON.stringify({url})));
s.on('error', () => process.exitCode = 1);
"""


BROWSERS = {"chrome": ("google-chrome-stable", "google-chrome"), "chromium": ("chromium", "chromium-browser")}
ALL = "all"
#: The browser holds this lock while a profile is loaded, whether or not a window is visible.
PROFILE_LOCK = "Extension State/LOCK"
PROFILE_START_TIMEOUT = 20
#: A freshly loaded profile registers its extensions a moment after taking the lock.
EXTENSION_START_DELAY = 3


def require_desktop():
    """Fail before image work when no local desktop can grant consent."""
    from .runtime import inside_box
    if (inside_box() or any(os.environ.get(k) for k in
            ("SSH_CONNECTION", "SSH_TTY", "CODER_AGENT_URL", "CODER_WORKSPACE_NAME", "CODESPACES", "FLATPAK_ID", "SNAP", "AGENT_BOX_SYNC_EXECUTOR"))
            or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))):
        raise AgentBoxError("personal browser needs a local graphical host session; "
                            "remote, nested and headless sessions are unsupported")


def preferred_browsers(browser):
    """Browsers to try for a bare directory or the last-used profile."""
    if browser == "auto":
        return list(BROWSERS)
    if browser not in BROWSERS:
        raise AgentBoxError("choose auto, chrome or chromium in Host > Personal browser")
    return [browser]


def executable(names):
    """The first installed browser of ``names`` as ``(name, path)``."""
    found = next(((name, path) for name in names for program in BROWSERS[name] if (path := shutil.which(program))), None)
    if found is None:
        raise AgentBoxError("desktop Chrome/Chromium not found; install it and its official "
                            f"Playwright extension: {STORE}")
    name, path = found[0], Path(found[1]).resolve()
    if any(part in {"snap", "flatpak"} for part in path.parts):
        raise AgentBoxError("Snap/Flatpak browsers are unsupported; select a native Chrome/Chromium installation")
    return name, str(path)


def valid_directory(value):
    return (isinstance(value, str) and bool(value) and value not in {".", ".."}
            and not any(char in value for char in "/\\\0\n\r,:"))


def split_choice(choice):
    """``chrome:Profile 1`` names the browser; a bare directory belongs to the preferred one."""
    browser, separator, directory = choice.partition(":")
    return (browser, directory) if separator else ("", choice)


def explain_timeout(message, ident, label):
    """Replace the pinned MCP error in place while preserving other results and protocol traffic."""
    if not isinstance(message, dict) or "method" in message:
        return False
    fields = [(message.get("error"), "message")]
    result = message.get("result")
    if isinstance(result, dict) and result.get("isError") is True and isinstance(result.get("content"), list):
        fields.extend((entry, "text") for entry in result["content"])
    changed = False
    for entry, key in fields:
        value = entry.get(key) if isinstance(entry, dict) else None
        if isinstance(value, str) and TOKEN_TIMEOUT in value:
            # The rest is advice about options the agent cannot set, followed by a call log.
            entry[key] = value[:value.index(TOKEN_TIMEOUT)] + (
                f"The Playwright extension in profile {label} ({ident}) did not connect within {CONNECT_TIMEOUT}s. Approve the "
                "consent page if it is asking in that profile and check that the extension is enabled and up to date. "
                "If its token was rotated within the last minute, wait a minute. Then repeat the call.")
            changed = True
    return changed


def connection_policy(profile, config):
    profile["auto_connect"] = config.auto_connect and bool(profile["directory"])
    return profile


def local_state(root):
    """Profile names and the last-used directory; ValueError when the browser's own file is unreadable."""
    try:
        data = json.loads((root / "Local State").read_text())["profile"]
        names = {directory: entry.get("name") if isinstance(entry, dict) else None
                 for directory, entry in data.get("info_cache", {}).items() if valid_directory(directory)}
    except FileNotFoundError:
        return {}, ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise ValueError(f"cannot read profile names from {root / 'Local State'}") from None
    last = data.get("last_used")
    return names, last if valid_directory(last) else ""


def discover():
    """Every profile of the installed browsers: ``[(id, name, extension status)]`` and what could not be read."""
    found, problems = [], []
    for name in BROWSERS:
        try:
            root = browser_user_data_dir(executable([name])[1])
            names, _ = local_state(root) if root is not None else ({}, "")
        except AgentBoxError:
            continue  # Not installed, or a sandboxed build that cannot be used.
        except ValueError as exc:
            problems.append(str(exc))
            continue
        for directory in sorted(names, key=lambda item: (item != "Default", len(item), item)):
            label = names[directory] if isinstance(names[directory], str) and names[directory] else directory
            found.append((f"{name}:{directory}", label, extension_status(root / directory)))
    return found, problems


def canonical(chosen, browser="auto"):
    """Add the browser a bare directory stands for, so the menu ticks the row it means."""
    try:
        preferred = executable(preferred_browsers(browser))[0]
    except AgentBoxError:
        return list(chosen)
    return list(dict.fromkeys(choice if choice == ALL or ":" in choice else f"{preferred}:{choice}" for choice in chosen))


STATUS_HELP = {"registered": "Playwright Extension is registered.",
               "missing": f"Playwright Extension is not installed in this profile. Install it there: {STORE}",
               "disabled": "Playwright Extension is disabled. Enable it at chrome://extensions in this profile.",
               "unknown": "Could not read whether Playwright Extension is installed."}


#: The menu row that opens a text field, for a browser whose own files cannot be read.
MANUAL = "manual"


def names(text):
    """A typed or command-line list."""
    return [item.strip() for item in text.split(",") if item.strip()]


def choices(chosen):
    """Menu options, their labels, details, marks and problems, like the other host pickers."""
    found, problems = discover()
    ready = sum(status == "registered" for _, _, status in found)
    options, labels = [ALL], ["All profiles"]
    details = ["Every detected profile, including ones you add later. One without the extension offers to install it on first use."]
    marks = [f"{ready} ready"]
    for ident, label, status in found:
        options.append(ident)
        labels.append(f"{label} ({ident})")
        details.append(f"{label}\n{ident}\n{STATUS_HELP[status]}")
        marks.append("ready" if status == "registered" else f"extension {status}")
    for ident in chosen:
        if ident not in options:
            options.append(ident)
            labels.append(ident)
            details.append("Selected earlier but not found on this computer; untick it to drop it.")
            marks.append("missing")
    options.append(MANUAL)
    labels.append("Type profile names…")
    details.append("\n".join([*problems, "Name a profile that is not listed: its directory from Profile Path at "
                              "chrome://version, such as chrome:Profile 2."]))
    marks.append("some could not be read" if problems else "")
    return options, labels, details, marks, problems


def extension_status(profile):
    """Inspect registration, not runtime readiness; split prefs can hold either copy."""
    records = []
    settings_seen = False
    for filename in ("Preferences", "Secure Preferences"):
        try:
            data = json.loads((profile / filename).read_text())
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return "unknown"
        if not isinstance(data, dict) or not isinstance(data.get("extensions", {}), dict):
            return "unknown"
        extensions = data.get("extensions", {})
        settings = extensions.get("settings", {})
        if not isinstance(settings, dict):
            return "unknown"
        settings_seen |= "settings" in extensions
        if EXTENSION in settings:
            records.append(settings[EXTENSION])
    if not records:
        return "missing" if settings_seen else "unknown"
    if any(record != records[0] for record in records):
        return "unknown"
    entry = records[0]
    if not isinstance(entry, dict) or not entry:
        return "unknown"
    if entry.get("state") == 0 or entry.get("disable_reasons"):
        return "disabled"
    return "registered"


def last_used(root):
    """Freeze the browser's last-used profile for one launch, not in saved config."""
    try:
        return local_state(root)[1] if root is not None else ""
    except ValueError:
        return ""


def resolve(choice, browser):
    """One selected profile as the opener needs it, with its extension status."""
    prefix, directory = split_choice(choice)
    name, path = executable([prefix] if prefix else preferred_browsers(browser))
    root = browser_user_data_dir(path)
    directory = directory or last_used(root)
    label = directory or "last-used profile"
    if root is not None and directory:
        with suppress(ValueError):
            label = local_state(root)[0].get(directory) or directory
        folder = root / directory
        status = extension_status(folder) if folder.is_dir() else "absent"
    else:
        folder, status = None, "unknown"
    return {"id": f"{name}:{directory}" if directory else name, "label": str(label),
            "argv": [path, *([f"--profile-directory={directory}"] if directory else [])],
            "directory": str(folder) if folder is not None else ""}, status


def prepare(config):
    """Keep profile metadata and installation UI on the host in both launch modes."""
    if not config.enabled:
        return {}, ""
    require_desktop()
    if problems := config.validate():
        raise AgentBoxError(problems[0])
    if len(config.profiles) > 1 or config.profiles == [ALL]:
        return prepare_several(config)
    profile, status = resolve(config.profiles[0] if config.profiles else "", config.browser)
    return prepare_single(connection_policy(profile, config), status)


def prepare_single(profile, status, note=""):
    selection = {"profiles": [profile], "note": note}
    suffix = f". {note}" if note else ""
    name = f"{profile['label']!r} ({profile['id']})"
    if status == "absent":
        raise AgentBoxError(f"profile {profile['id']} no longer exists; choose another in agent-box config")
    if status == "missing":
        action = "opened its installation page" if open_store(profile) else "could not open its installation page"
        raise AgentBoxError(f"Playwright extension is not registered in profile {name}; {action}. "
                            f"Install it there, then start a new agent-box session: {STORE}{suffix}")
    if status == "disabled":
        raise AgentBoxError(f"Playwright extension is disabled in profile {name}; "
                            f"enable it at chrome://extensions, then start a new agent-box session{suffix}")
    access = (f"Profile {name} connects without confirmation" if profile["auto_connect"] else
              f"Profile {name} asks you to approve access when its consent page opens")
    if status == "unknown":
        return selection, ("could not verify extension registration; install/enable Playwright Extension "
                           f"in the selected profile: {STORE}. {access}{suffix}")
    return selection, f"Playwright Extension is registered. {access}{suffix}"


def open_store(profile):
    try:
        launch_browser(profile, STORE)
    except OSError:
        return False
    return True


#: What the agent and the launch message say about a profile that cannot connect yet.
NOT_READY = {"missing": "extension not installed", "disabled": "extension disabled", "absent": "no longer exists"}


def readiness(profile):
    """The profile's state now: the user may install the extension while the session runs."""
    if not profile["directory"]:
        return "unknown"
    folder = Path(profile["directory"])
    return extension_status(folder) if folder.is_dir() else "absent"


def require_extension(profile, asked):
    """Refuse a first call at once with the way out; its consent page would only time out.

    ``asked`` holds the profiles whose installation page this session has opened:
    an agent that repeats the call must not fill the browser with tabs.
    """
    status = readiness(profile)
    if status == "missing":
        opened = profile["id"] in asked or open_store(profile)
        if opened:
            asked.add(profile["id"])
        raise AgentBoxError(
            "Playwright Extension is not installed in it. "
            + ("Its installation page is open in this profile. " if opened else "")
            + f"Ask the user to install it there from {STORE}, then repeat the call; no new session is needed. "
            "The browser may save the installation up to 10 seconds later")
    if status == "disabled":
        raise AgentBoxError("Playwright Extension is disabled in it. Ask the user to enable it at chrome://extensions "
                            "in this profile, then repeat the call; no new session is needed")
    if status == "absent":
        raise AgentBoxError("it no longer exists on this computer")


def prepare_several(config):
    """Profiles without the extension stay selectable: their first call helps the user install it."""
    wanted, problems = config.profiles, []
    if wanted == [ALL]:
        found, problems = discover()
        wanted = [ident for ident, _, _ in found]
        if not wanted:
            return prepare(replace(config, profiles=[]))
    chosen, skipped, waiting = {}, list(problems), []
    for choice in wanted:
        try:
            profile, status = resolve(choice, config.browser)
        except AgentBoxError as exc:
            skipped.append(f"{choice}: {exc}")
            continue
        if profile["id"] in chosen:
            continue
        name = f"{profile['id']} ({profile['label']})"
        if status == "absent":
            skipped.append(f"{name}: {NOT_READY[status]}")
            continue
        chosen[profile["id"]] = connection_policy(profile, config), status
        if status in NOT_READY:
            waiting.append(f"{name}: {NOT_READY[status]}")
    if not chosen:
        raise AgentBoxError(f"no selected browser profile is usable. {'; '.join(skipped)}. "
                            "Choose others in agent-box config")
    note = "Not available: " + "; ".join(skipped) if skipped else ""
    if len(chosen) == 1:
        profile, status = next(iter(chosen.values()))
        return prepare_single(profile, status, note)
    automatic = [ident for ident, (profile, _) in chosen.items() if profile["auto_connect"]]
    consent = [ident for ident in chosen if ident not in automatic]
    notice = []
    if automatic:
        notice.append(f"Connect without confirmation: {', '.join(automatic)}")
    if consent:
        notice.append(f"Approve access when the consent page opens for: {', '.join(consent)}")
    if waiting:
        notice.append(f"Needs attention on first use: {'; '.join(waiting)}")
    return {"profiles": [profile for profile, _ in chosen.values()], "note": note}, ". ".join([*notice, *([note] if note else [])])


def loaded(directory):
    """Whether the browser has this profile open; None when that cannot be told."""
    try:
        fd = os.open(Path(directory) / PROFILE_LOCK, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        query = fcntl.fcntl(fd, fcntl.F_GETLK, struct.pack("hhqqi4x", fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0))
        return struct.unpack("hhqqi4x", query)[0] != fcntl.F_UNLCK
    except OSError:
        return None
    finally:
        os.close(fd)


def launch_browser(profile, *args):
    env, root = None, Path(profile["directory"]).parent
    # A session's own environment can move the browser's data away from the profile chosen at launch.
    if profile["directory"] and browser_user_data_dir(profile["argv"][0]) != root:
        env = {**os.environ, "CHROME_USER_DATA_DIR": str(root)}
    subprocess.Popen([*profile["argv"], *args], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def open_profile(profile, stopped):
    """Load a closed profile first: its extension page cannot open before the extension is running."""
    directory = profile["directory"]
    if not directory or loaded(directory) is not False:
        return
    launch_browser(profile)
    deadline = time.monotonic() + PROFILE_START_TIMEOUT
    while loaded(directory) is False and time.monotonic() < deadline and not stopped.wait(.25):
        pass
    stopped.wait(EXTENSION_START_DELAY)


def connection_url(value, *, auto_connect=False):
    """A fixed extension page and loopback relay cannot become a general opener."""
    if not isinstance(value, str) or len(value) > 8192 or any(ord(c) < 32 for c in value):
        raise ValueError("invalid extension connection URL")
    parsed = urlsplit(value)
    if (parsed.scheme != "chrome-extension" or parsed.netloc != EXTENSION
            or parsed.path != "/connect.html" or parsed.fragment):
        raise ValueError("not the official extension consent page")
    query = parse_qs(parsed.query, strict_parsing=True, keep_blank_values=True)
    placeholder = query.pop("token", None)
    if placeholder is not None and (not auto_connect or placeholder != [TOKEN_PLACEHOLDER]):
        raise ValueError("unexpected extension connection token")
    if set(query) != {"mcpRelayUrl", "client", "protocolVersion"} or any(len(v) != 1 or not v[0] for v in query.values()):
        raise ValueError("unexpected extension connection parameters")
    relay = urlsplit(query["mcpRelayUrl"][0])
    if (relay.scheme != "ws" or relay.hostname not in {"localhost", "127.0.0.1", "::1"}
            or not relay.port or relay.username or relay.password or relay.query or relay.fragment
            or not re.fullmatch(r"/extension/[0-9a-f-]{36}", relay.path)):
        raise ValueError("extension relay must be a private loopback endpoint")
    if query["protocolVersion"][0] != "3":
        raise ValueError("unsupported extension protocol")
    return parsed._replace(query=urlencode(query, doseq=True)).geturl() if placeholder else value


@contextmanager
def opener(argv, profile):
    """Keep host-opening policy outside the workspace and live only with MCP."""
    if not profile:
        yield argv
        return
    # The real token stays on the host: Podman records its arguments and environment.
    auto_connect = bool(profile.get("auto_connect"))
    root = STATE_ROOT / "runtime/browser-openers"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix="session-", dir=root) as temporary:
        directory = Path(temporary)
        script = directory / "open"
        script.write_text(OPENER)
        script.chmod(0o700)
        listener = socket.socket(socket.AF_UNIX)
        # /proc/self/fd avoids AF_UNIX's pathname limit without process-wide chdir.
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            listener.bind(f"/proc/self/fd/{fd}/open.sock")
        finally:
            os.close(fd)
        (directory / "open.sock").chmod(0o600)
        listener.listen(1)
        listener.settimeout(.25)
        stopped = threading.Event()
        tried_manage = False

        def wait_token(timeout):
            deadline = time.monotonic() + timeout
            while (token := read_token(profile["directory"])) is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or stopped.wait(min(.25, remaining)):
                    break
            return token

        def connect(url, use_token):
            nonlocal tried_manage
            open_profile(profile, stopped)
            if use_token:
                token = wait_token(TOKEN_RETRY_TIMEOUT)
                if token is None and not tried_manage and not stopped.is_set():
                    # The consent page can still work if the management page failed to open.
                    with suppress(OSError):
                        launch_browser(profile, MANAGE_URL)
                        tried_manage = True
                        token = wait_token(TOKEN_POLL_TIMEOUT)
                if token is not None:
                    url += "&" + urlencode({"token": token})
            if not stopped.is_set():
                launch_browser(profile, url)

        def serve():
            while not stopped.is_set():
                try:
                    connection, _ = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                try:
                    with connection:
                        connection.settimeout(2)
                        data = b""
                        while chunk := connection.recv(4096):
                            data += chunk
                            if len(data) > 16384:
                                raise ValueError("oversized opener request")
                        requested = json.loads(data)["url"]
                        url = connection_url(requested, auto_connect=auto_connect)
                    # Finish the client's socket before waiting for the browser or its token.
                    connect(url, use_token=url != requested)
                except (OSError, ValueError, KeyError, TypeError):
                    # URLs contain transient capabilities and must not reach logs.
                    print("agent-box: personal browser could not open its consent page; "
                          "check the selected browser and installed extension", file=sys.stderr)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        # This directory is never mounted into the agent workspace.
        index = argv.index("run") + 1
        policy = [TOKEN_ARGUMENT, CONNECT_ARGUMENT] if auto_connect else [CONSENT_ARGUMENT]
        actual = [*argv[:index], *policy, "--mount",
                  f"type=bind,src={directory},dst=/agent-box-opener,ro=true", *argv[index:]]
        try:
            yield actual
        finally:
            stopped.set()
            listener.close()
            thread.join(timeout=OPENER_SHUTDOWN_TIMEOUT)
