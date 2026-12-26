"""The host broker admits launch targets and accepts only scoped outbound notices."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, contextmanager, nullcontext
from dataclasses import asdict, replace
import http.client
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from queue import Queue
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread, current_thread
import time
import unittest
from unittest import mock
from urllib.response import addinfourl

from agent_box import cli, notify, notify_service, paths, runtime, sessions, telegram_control
from agent_box.config import AgentProxyConfig, Config
from agent_box.errors import AgentBoxError
from agent_box.workspace import Workspace


def telegram_response(stream):
    response = addinfourl(stream, {}, "", code=200)
    response.msg = "OK"
    return response


def fixture_route(*, container=False, inherited=False):
    root = paths.CONTAINER_NOTIFY_EVENTS if container else Path("/fixture/notify")
    token = "a" * 64
    if inherited:
        token += notify_service.INHERITED_ROUTE_SUFFIX
    return {notify_service.ROUTE_ENV: token, notify_service.SOCKET_ENV: str(root / "events.sock")}


@contextmanager
def fixture_notification_launch(origin, credentials, *, proxy=""):
    yield fixture_route(container=bool(origin.container)) if credentials else {}


def planned_notification_launch(call):
    """Evaluate the launch callback that runs after the box has been admitted."""
    if "prepare_notifications" not in call.kwargs:
        return call
    with (call.kwargs["prepare_notifications"]("1" * 64),
          mock.patch.object(runtime, "announce_existing_sessions"),
          mock.patch.object(runtime.herdr, "codex_args", side_effect=lambda command, **_: command)):
        command, flags, env, pane_env = call.kwargs["prepare_invocation"]()
        return mock.call(*call.args, command, flags, env, pane_env=pane_env)


class NotificationServiceTests(unittest.TestCase):
    def test_concurrent_launches_deliver_with_trusted_origins_and_keep_detached_panes(self):
        """Detached panes keep their grants, and nested notices cannot target them."""
        with TemporaryDirectory(prefix="ab-notify-") as tmp:
            root = Path(tmp)
            locks = root / "locks"
            locks.mkdir(mode=0o700)
            state = root / "state"
            live = {"claude-" + "a" * 12, "agy-" + "b" * 32}
            delivered = Queue()
            probes = Queue()
            box_probe_fails = Event()
            processes = []

            def sink(origin, agent, kind, detail, credentials, *, proxy, display_project, session_id):
                delivered.put((origin, agent, kind, detail, credentials))
                notify.deliver_event(origin, agent, kind, detail, credentials,
                                     proxy=proxy, display_project=display_project, session_id=session_id)

            def https_open(_handler, request):
                wire.put((request.host, json.loads(request.data), request.get_header("Proxy-authorization")))
                return telegram_response(BytesIO(b'{"ok":true}'))

            def pane_list(container, **kwargs):
                probes.put((container, kwargs["desktop"], kwargs["host_root"]))
                if container and box_probe_fails.is_set():
                    raise AgentBoxError("temporary tmux failure")
                return live.copy()

            def start(*_args, **_kwargs):
                server = Thread(target=notify_service.run, args=(locks,), daemon=True)
                processes.append(server)
                server.start()
                return mock.Mock(poll=lambda: None if server.is_alive() else 0)

            wire = Queue()
            host = notify_service.Origin("claude", "trusted-host", "a" * 16, "claude-" + "a" * 12,
                                         host_root="/fixture/host")
            box = notify_service.Origin("agy", "trusted-box", "b" * 16, "agy-" + "b" * 32,
                                        desktop=True, container="1" * 64, executable="/fixture/podman")
            direct = notify_service.Origin("codex", "trusted-direct", "c" * 16)
            other = replace(box, workspace="e" * 16, container="2" * 64, target="")
            mounted = root / "notify-events"

            configured = AgentProxyConfig(True, "http://host-proxy:8888", "test@user", "p: s")
            ambient = {"HTTPS_PROXY": "http://box-proxy:9999"}
            proxies = (
                notify.telegram_proxy(configured, {"NO_PROXY": "*"}),
                notify.telegram_proxy(AgentProxyConfig(), ambient),
                notify.telegram_proxy(AgentProxyConfig(), ambient | {"no_proxy": ".telegram.org"}),
            )

            def enter(origin, credentials, proxy):
                context = notify_service.launch(origin, credentials, proxy=proxy)
                self.addCleanup(context.__exit__, None, None, None)
                return context, context.__enter__()

            # The process stub runs the real socket service on an isolated path.
            with (mock.patch.object(paths, "HOST_LOCK_ROOT", locks),
                  mock.patch.object(paths, "CONTAINER_NOTIFY_EVENTS", mounted),
                  mock.patch.object(runtime, "STATE_ROOT", state),
                  mock.patch.object(runtime, "inside_box", return_value=False),
                  mock.patch.object(notify_service.subprocess, "Popen", side_effect=start) as popen,
                  mock.patch.object(notify_service, "Service", return_value=notify_service.Service(deliver=sink)),
                  mock.patch.object(notify_service.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=b"running")),
                  mock.patch.object(sessions, "tmux_sessions", side_effect=pane_list),
                  mock.patch.object(notify.urllib.request.HTTPSHandler, "https_open", autospec=True, side_effect=https_open),
                  mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://bootstrap-proxy", "NO_PROXY": "*",
                                               "SSL_CERT_FILE": "certs/telegram.pem"}),
                  ThreadPoolExecutor(max_workers=3) as pool):
                box_directory = paths.workspace_notify_events_root(state, box.workspace)
                other_directory = paths.workspace_notify_events_root(state, other.workspace)
                box_endpoint = box_directory / notify_service.SOCKET_NAME
                other_endpoint = other_directory / notify_service.SOCKET_NAME
                listener = paths.notify_events_root(locks) / notify_service.SOCKET_NAME
                # A short alias simulates the in-box destination for the deep host path.
                mounted.symlink_to(box_directory)
                other_mount = root / "other-events"
                other_mount.symlink_to(other_directory)
                for directory in (box_directory, other_directory):
                    notify_service.prepare_workspace_event_directory(directory)
                    self.assertEqual(list(directory.iterdir()), [])
                # A killed service can leave its hard link in a running box's directory.
                stale = root / "stale.sock"
                with notify_service._listener(stale, socket.SOCK_STREAM):
                    os.link(stale, box_endpoint)
                self.assertTrue(box_endpoint.is_socket())
                destinations = ((host, ("bot-host", "host-chat")), (box, ("bot-box", "box-chat")),
                                (direct, ("bot-direct", "direct-chat")))
                futures = [pool.submit(enter, origin, credentials, proxy)
                           for (origin, credentials), proxy in zip(destinations, proxies)]
                (host_ctx, host_route), (box_ctx, box_route), (direct_ctx, direct_route) = (
                    future.result(timeout=6) for future in futures
                )
                popen.assert_called_once()
                self.assertNotIn("HTTPS_PROXY", popen.call_args.kwargs["env"])
                self.assertEqual(popen.call_args.kwargs["env"]["SSL_CERT_FILE"],
                                 str(Path.cwd() / "certs/telegram.pem"))
                self.assertNotIn("test%40user", str(popen.call_args))
                self.assertEqual(len({route[notify_service.ROUTE_ENV] for route in
                                      (host_route, box_route, direct_route)}), 3)
                for route in (host_route, box_route, direct_route):
                    self.assertTrue(set(route).isdisjoint(notify.BOT_KEYS))
                    self.assertNotIn("chat", str(route))
                    self.assertNotIn("proxy", str(route))

                self.assertTrue(box_endpoint.samefile(listener))
                with notify_service.launch(other, None) as denied:
                    self.assertEqual(denied, {})
                self.assertEqual(list(other_directory.iterdir()), [])

                # Another grant in the same box shares its socket and can end first.
                with notify_service.launch(replace(box, target=""), ("bot-second", "second-chat")) as second:
                    self.assertNotEqual(second[notify_service.ROUTE_ENV], box_route[notify_service.ROUTE_ENV])
                    self.assertTrue(box_endpoint.samefile(listener))
                self.assertTrue(box_endpoint.samefile(listener))

                # Relaunch after an old box is gone, while the service still has its grant.
                with notify_service.launch(other, ("bot-old", "old-chat")) as old:
                    self.assertTrue(other_endpoint.samefile(listener))
                    notify_service.prepare_workspace_event_directory(other_directory)
                    self.assertEqual(list(other_directory.iterdir()), [])
                    self.assertTrue(box_endpoint.samefile(listener))
                    replacement = replace(other, container="3" * 64)
                    with notify_service.launch(replacement, ("bot-next", "next-chat")) as new:
                        self.assertTrue(other_endpoint.samefile(listener))
                        endpoint = {notify_service.SOCKET_ENV: str(other_mount / notify_service.SOCKET_NAME)}
                        notify_service.submit(old | endpoint, "agy", "auth", "expired")
                        notify_service.submit(new | endpoint, "agy", "auth", "current")
                        self.assertEqual(delivered.get(timeout=30)[0], replacement)
                        self.assertEqual(wire.get(timeout=30)[1]["chat_id"], "next-chat")
                    self.assertEqual(list(other_directory.iterdir()), [])
                    self.assertTrue(box_endpoint.samefile(listener))

                # Even a registration-shaped message has no authority on the event socket.
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(30)
                    client.connect(box_route[notify_service.SOCKET_ENV])
                    client.sendall(b'["register","a","b","c"]\n')
                    self.assertEqual(client.recv(1), b"")

                host_ctx.__exit__(None, None, None)
                box_probe_fails.set()
                box_ctx.__exit__(None, None, None)
                expected_probes = {(None, False, Path("/fixture/host")), ("1" * 64, True, None)}
                observed = set()
                for _ in range(4):
                    observed.add(probes.get(timeout=30))
                    if observed == expected_probes:
                        break
                self.assertEqual(observed, expected_probes)

                snapshot = {"AGENT_BOX_RUNTIME_CONFIG": "/fixture/config.json"}
                transcript = root / "rollout.jsonl"
                transcript.write_text('{"type":"session_meta","payload":{"source":"exec"}}\n')
                payload = {"hook_event_name": "Stop", "cwd": "/untrusted/forged",
                           "transcript_path": str(transcript),
                           "last_assistant_message": "**Complete**\n\n" + "x" * 4096}
                with mock.patch.dict(os.environ, snapshot | host_route, clear=True):
                    notify.notify_codex(json.dumps({**payload, "last_assistant_message": "Nested turn."}))
                self.assertEqual(delivered.get(timeout=30)[0], replace(host, target=""))
                self.assertEqual(wire.get(timeout=30)[1]["chat_id"], "host-chat")
                with (mock.patch.dict(os.environ, snapshot | host_route, clear=True),
                      mock.patch.object(notify.sys, "stdin", StringIO(json.dumps(payload)))):
                    notify.notify_claude()
                with mock.patch.dict(os.environ, snapshot | box_route, clear=True):
                    notify.notify_agy(event="blocked", kind="permission")
                with mock.patch.dict(os.environ, snapshot | direct_route, clear=True):
                    notify.notify_codex(json.dumps(payload))
                self.assertEqual([delivered.get(timeout=30)[0] for _ in range(3)], [host, box, direct])
                requests = [wire.get(timeout=30) for _ in range(3)]
                self.assertEqual([data["chat_id"] for _, data, _ in requests], ["host-chat", "box-chat", "direct-chat"])
                self.assertEqual([endpoint for endpoint, _, _ in requests],
                                 ["host-proxy:8888", "box-proxy:9999", "api.telegram.org"])
                self.assertEqual([auth for _, _, auth in requests], ["Basic dGVzdEB1c2VyOnA6IHM=", None, None])
                html = requests[1][1]["text"]
                markdown = requests[2][1]["rich_message"]["markdown"]
                self.assertIn("trusted-box", html)
                self.assertIn(r"trusted\-direct", markdown)
                self.assertIn("**Complete**", markdown)
                self.assertNotIn("forged", markdown)

                # The observer forwards the MiniMax exec cwd independently of its origin.
                minimax = notify_service.Origin("mcode", "launcher-workspace", "d" * 16,
                                                "mcode-" + "d" * 12, host_root="/fixture/host")
                minimax_ctx, minimax_route = enter(minimax, ("bot-mcode", "mcode-chat"), "")
                with mock.patch.dict(os.environ, snapshot | minimax_route, clear=True):
                    notify.notify_mcode("Stop", "другой проект", "**Finished**")
                origin, agent, event, _, _ = delivered.get(timeout=30)
                self.assertEqual((origin, agent, event), (minimax, "MiniMax", "finished"))
                _, data, _ = wire.get(timeout=30)
                self.assertEqual(data["chat_id"], "mcode-chat")
                self.assertEqual(data["rich_message"]["markdown"],
                                 "✅ **Turn finished · 🔴 MiniMax**\nдругой проект\n\n**Finished**")
                notify_service.retire_host_target(minimax)
                minimax_ctx.__exit__(None, None, None)

                inherited = notify_service.route_environment(box_route, inherited=True)
                with mock.patch.dict(os.environ, snapshot | inherited, clear=True):
                    notify.notify_agy(event="blocked", kind="auth")
                    notify.notify_codex(json.dumps({**payload, "last_assistant_message": "Nested turn."}))
                for label, kind in (("Antigravity", "auth"), ("Codex", "finished")):
                    origin, agent, event, _, credentials = delivered.get(timeout=30)
                    self.assertEqual((origin, agent, event, credentials),
                                     (replace(box, target=""), label, kind, ("bot-box", "box-chat")))
                    self.assertEqual(wire.get(timeout=30)[1]["chat_id"], "box-chat")

                direct_ctx.__exit__(None, None, None)
                with mock.patch.dict(os.environ, snapshot | box_route | {notify.NOTIFY_OFF_ENV: "1"}, clear=True):
                    notify.notify_agy(event="blocked", kind="permission")
                notify_service.submit(direct_route, "codex", "finished", "expired")
                # Closing one pane leaves the other registered.
                live.remove(host.target)
                notify_service.retire_host_target(host)
                notify_service.submit(host_route, "claude", "failed", "retired target")
                notify_service.submit(box_route, "agy", "auth", "")
                self.assertEqual(delivered.get(timeout=30)[0], box)
                self.assertEqual(wire.get(timeout=30)[1]["chat_id"], "box-chat")
                live.clear()
                box_probe_fails.clear()
                processes[0].join(6)
                self.assertFalse(processes[0].is_alive())
                self.assertFalse(notify_service.control_path(locks).exists())
                self.assertFalse(listener.exists())
                self.assertEqual(list(box_directory.iterdir()), [])
                self.assertTrue(delivered.empty())

    def test_killed_service_restores_only_live_grants_in_one_replacement(self):
        """Both launchers must recover their original routes, including private Codex control."""
        root = Path(self.enterContext(TemporaryDirectory(prefix="ab-restart-")))
        self.enterContext(mock.patch.object(paths, "HOST_LOCK_ROOT", root))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(sessions, "tmux_sessions", return_value=[]))
        credentials = ("fake", "-101", 202)
        proxy = "http://fixture"
        claude = notify_service.Origin("claude", "project", "id", "pane-a", host_root=str(root))
        codex = notify_service.Origin("codex", "project", "b" * 16, "pane-b",
                                      container="1" * 64, provider_remote=True)
        state = root / "state"
        mounted = root / "notify-events"
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", state))
        self.enterContext(mock.patch.object(paths, "CONTAINER_NOTIFY_EVENTS", mounted))
        directory = paths.workspace_notify_events_root(state, codex.workspace)
        notify_service.prepare_workspace_event_directory(directory)
        mounted.symlink_to(directory)
        endpoint = str(root / "server.sock")
        delivered = Queue()
        service = notify_service.Service(deliver=lambda *args, **kw: delivered.put((args, kw)))
        self.enterContext(mock.patch.object(notify_service, "Service", return_value=service))
        poller = self.enterContext(mock.patch.object(telegram_control.Bot, "start"))
        popen = subprocess.Popen
        processes = []
        servers = []

        def start(_command, **options):
            if not processes:
                # Kill a separate process so its sockets vanish without cleanup.
                # Disable the network and allow the suite itself to run in a box.
                bootstrap = """
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from agent_box import notify, notify_service, paths, runtime, telegram_control
paths.HOST_LOCK_ROOT = Path(sys.argv[2])
runtime.inside_box = lambda: False
telegram_control.Bot.start = lambda self: None
notify.deliver_event = lambda *args, **kwargs: None
notify_service.run(paths.HOST_LOCK_ROOT)
"""
                process = popen([sys.executable, "-I", "-S", "-c", bootstrap,
                                 str(paths.PACKAGE_ROOT.parent), str(root)], **options)
                processes.append(process)
                return process
            # Keep the replacement in process to inspect control and turn state.
            server = Thread(target=notify_service.run, args=(root,), daemon=True)
            servers.append(server)
            server.start()
            return mock.Mock(poll=lambda: None if server.is_alive() else 0)

        def cleanup():
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
            with service.lock:
                service.bots.clear()  # The stub poller cannot retire itself.
            for server in servers:
                server.join(5)
                self.assertFalse(server.is_alive())

        self.enterContext(mock.patch.object(subprocess, "Popen", side_effect=start))
        self.addCleanup(cleanup)
        with notify_service.launch(replace(claude, target=""), credentials) as released:
            self.assertTrue(notify_service.submit(released, "claude", "started", ""))
        routes = [self.enterContext(notify_service.launch(origin, credentials, proxy=proxy))
                  for origin in (claude, codex)]
        tokens = [route[notify_service.ROUTE_ENV] for route in routes]
        self.assertTrue(notify_service.submit(routes[1], "codex", notify_service.CODEX_ENDPOINT, endpoint))
        for route, agent in zip(routes, ("claude", "codex")):
            self.assertTrue(notify_service.submit(route, agent, "started", ""))

        race = Barrier(2)
        register = notify_service._register

        def recover(request, *, stopped):
            race.wait(timeout=5)
            return register(request, stopped=stopped)

        self.enterContext(mock.patch.object(notify_service, "_register", side_effect=recover))
        processes[0].kill()
        processes[0].wait(timeout=5)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            with service.lock:
                if set(service.registrations) == set(tokens) and service.registrations[tokens[1]].codex_endpoint:
                    break
            time.sleep(0.025)
        self.assertEqual(len(servers), 1)
        self.assertEqual(set(service.registrations), set(tokens))
        poller.assert_called_once()
        bot = service.bots["fake"]
        self.assertEqual(len(bot.entries()), 2)
        for token, origin in zip(tokens, (claude, codex)):
            entry = service.registrations[token]
            self.assertEqual(entry.origin, origin)
            self.assertEqual(entry.credentials, credentials[:2])
            self.assertEqual(entry.control_user, credentials[2])
            self.assertEqual(entry.control_marker, notify_service.pane_marker(token))
            self.assertEqual(entry.proxy, proxy)
            self.assertIs(entry.turn, notify_service.Turn.UNKNOWN)
            self.assertIsNone(entry.dialog_notice)
        remote = service.registrations[tokens[1]]
        self.assertEqual(remote.codex_endpoint, endpoint)
        self.assertTrue(Path(routes[1][notify_service.SOCKET_ENV]).samefile(routes[0][notify_service.SOCKET_ENV]))
        self.assertFalse(notify_service.submit(released, "claude", "started", ""))
        self.assertTrue(notify_service.submit(routes[0], "claude", "finished", "restored"))
        args, kwargs = delivered.get(timeout=30)
        self.assertEqual(args, (claude, "Claude", "finished", "restored", credentials[:2]))
        self.assertEqual(kwargs["proxy"], proxy)
        completed = service.registrations[tokens[0]]
        self.assertIs(completed.turn, notify_service.Turn.WAITING)

        # A retry after a lost reply must preserve the completed turn and the live watcher.
        duplicate = ["register", tokens[0], asdict(claude), credentials, completed.owner, proxy, ""]
        self.assertTrue(notify_service._control(root, duplicate))
        self.assertIs(service.registrations[tokens[0]], completed)
        self.assertIs(completed.turn, notify_service.Turn.WAITING)
        poller.assert_called_once()

        bot.request = mock.Mock(return_value={"result": {"message_id": 1}})
        with mock.patch.object(telegram_control, "pane_fields", return_value={"session_attached": "1"}):
            for message_id, command in enumerate(("/help", "/menu"), 1):
                bot.handle({"message": {
                    "message_id": message_id, "date": int(time.time()), "text": command,
                    "from": {"id": 202, "is_bot": False}, "chat": {"id": -101},
                }}, started=0)
        help_reply, listing = [call.args[2]["text"] for call in bot.request.call_args_list]
        self.assertEqual(help_reply, telegram_control.HELP)
        for token in tokens:
            self.assertIn(notify_service.pane_marker(token)[:12], listing)

        # Restored grants can deliver text before receiving a fresh turn hook.
        with mock.patch.object(telegram_control, "_codex_turn", return_value="sent") as send:
            bot.accept_text(remote, "continue", 3)
        send.assert_called_once_with(codex, endpoint, "continue")
        self.assertEqual(bot.request.call_args.args[2]["text"], "Delivered.")

    def test_release_waits_for_registration_already_in_flight(self):
        """An acknowledgement crossing session exit must never restore the token after release."""
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(mock.patch.object(paths, "HOST_LOCK_ROOT", root))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        launcher, service = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        replacement, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        for channel in (launcher, service, replacement, peer):
            self.addCleanup(channel.close)
        reconnecting = Event()
        actions = []

        def register(request, *, stopped=None):
            if stopped is None:
                return launcher
            reconnecting.set()
            stopped.wait(5)
            actions.append(request[:2])
            return replacement

        def release(_root, request):
            actions.append(request)

        with (mock.patch.object(notify_service, "_register", side_effect=register),
              mock.patch.object(notify_service, "_control", side_effect=release)):
            origin = notify_service.Origin("claude", "project", "id")
            with notify_service.launch(origin, ("fake", "chat")) as route:
                token = route[notify_service.ROUTE_ENV]
                service.close()
                self.assertTrue(reconnecting.wait(4))
        self.assertEqual(actions, [["register", token], ["release", token]])
        self.assertEqual(replacement.fileno(), -1)

    def test_relative_host_origin_addresses_same_tmux_server_from_service_cwd(self):
        """The service must find the launcher's private tmux server after detach."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = Workspace(root, root)
            session = runtime.TmuxSession("claude-" + "a" * 12, root / "pane.status")
            host_root = Path("host-sessions")
            with chdir(root):
                origin = runtime.notification_origin(workspace, "claude", session, host_root=host_root)
                launch_probe = sessions.tmux_argv("list-sessions", host_root=host_root)
            with chdir("/"):
                service_probe = sessions.tmux_argv("list-sessions", host_root=Path(origin.host_root))
            self.assertEqual(service_probe, launch_probe)

    def test_truncated_telegram_response_does_not_drop_next_notice(self):
        """A short response must leave the shared sender available for queued notices."""
        service = notify_service.Service()
        entry = notify_service.Registration(
            notify_service.Origin("claude", "project", "id"), ("token", "chat"), None,
        )
        service.deliveries.put((entry, "claude", "failed", "first error", ""))
        service.deliveries.put((entry, "claude", "failed", "second error", ""))
        service.deliveries.put(None)

        class ShortResponse(BytesIO):
            def read(self, *args):
                raise http.client.IncompleteRead(b'{"ok":', 5)

        with mock.patch.object(
            notify.urllib.request.HTTPSHandler, "https_open", autospec=True,
            side_effect=[telegram_response(ShortResponse()), telegram_response(BytesIO(b'{"ok":true}'))],
        ) as https_open:
            service.send_events()

        self.assertEqual(
            [json.loads(call.args[1].data)["text"].splitlines()[-1]
             for call in https_open.call_args_list],
            ["first error", "second error"],
        )

    def test_held_dialogs_get_their_own_notices_after_local_answers(self):
        """Selection and status changes keep the first dialog active, but local answers need no new signal."""
        service = notify_service.Service(deliver=mock.Mock())
        entry = notify_service.Registration(
            notify_service.Origin("codex", "project", "id", "target"), ("fake", "101"), None,
            control_user=101, control_marker="marker", codex_endpoint="/fixture/socket",
        )
        bot = telegram_control.Bot(service, "fake", 101, 101, "", request=mock.Mock())
        service.registrations["id"] = entry
        service.bots["fake"] = bot
        fields = dict.fromkeys(telegram_control._FORMATS, "0")
        screen = telegram_control.Screen(fields | {"pane_width": "80", "pane_height": "12", "cursor_y": "9"})
        first = ("spinner a\n● Running… · 5s\nWould you like to run the following command?\n  $ make check\n"
                 "› 1. Yes\n  2. No\nPress enter to confirm or esc to cancel\n12:01\n").encode()
        frame = first
        captures = Queue()
        main = current_thread()

        def capture(_entry):
            if current_thread() is not main:
                captures.put((current_thread(), frame))
            return screen, frame

        def signal(detail):
            with service.lock:
                service.queue_dialog_locked(entry, "codex", "terminal-permission", detail)

        def pending():
            return service.deliveries.get(timeout=30)[-1]

        with (mock.patch.object(telegram_control, "capture", side_effect=capture),
              mock.patch.object(telegram_control, "SAMPLE_PAUSE", 0),
              mock.patch.object(notify_service, "DIALOG_WATCH_INTERVAL", 0.02, create=True),
              mock.patch.object(bot, "send_picture", return_value=71) as send):
            watcher = None
            try:
                signal("make check")
                signal("make test")
                service.send_dialog(entry, "codex", pending())
                moved = (first.replace("› 1. Yes\n  2. No".encode(), "  1. Yes\n\x1b[1m› 2. No\x1b[0m".encode())
                         .replace(b"5s", b"9s").replace(b"12:01", b"12:02"))
                frame = moved
                signal("make install")
                service.send_dialog(entry, "codex", pending())
                self.assertEqual([call.args[0].detail for call in send.call_args_list], ["make check"])
                for _ in range(2):
                    while True:
                        watcher, seen = captures.get(timeout=30)
                        if seen == moved:
                            break
                self.assertTrue(service.deliveries.empty())

                frame = "›".encode()
                notice = pending()
                self.assertTrue(notice.possible)
                self.assertEqual(notice.detail, "make test")
                frame = first.replace(b"make check", b"make test")
                service.send_dialog(entry, "codex", notice)

                frame = first.replace(b"make check", b"make install")
                service.send_dialog(entry, "codex", pending())
                self.assertEqual([call.args[0].detail for call in send.call_args_list],
                                 ["make check", "make test", "make install"])
                watcher.join(timeout=30)
                self.assertFalse(watcher.is_alive())
                self.assertTrue(service.deliveries.empty())
            finally:
                service.stopped.set()
                if watcher:
                    watcher.join(timeout=30)

    def test_resizing_a_dialog_keeps_the_next_notice_held(self):
        """A resize cannot label the visible dialog with a queued request that the owner has yet to see."""
        service = notify_service.Service(deliver=mock.Mock())
        entry = notify_service.Registration(
            notify_service.Origin("codex", "project", "id", "target"), ("fake", "101"), None,
            control_user=101, control_marker="marker",
        )
        bot = telegram_control.Bot(service, "fake", 101, 101, "", request=mock.Mock())
        service.registrations["id"] = entry
        service.bots["fake"] = bot
        fields = dict.fromkeys(telegram_control._FORMATS, "0")
        screen = telegram_control.Screen(fields | {"pane_width": "80", "pane_height": "12"})
        resized = replace(screen, fields=screen.fields | {"pane_width": "40", "pane_height": "14"})
        first = b"Would you like to run the following command?\n  $ make check\n  1. Yes\nEnter to confirm"

        with (mock.patch.object(telegram_control, "capture", return_value=(screen, first)) as capture,
              mock.patch.object(telegram_control, "SAMPLE_PAUSE", 0),
              mock.patch.object(service, "start_dialog_watch_locked"),
              mock.patch.object(bot, "send_picture", return_value=71) as send):
            for detail in ("make check", "make test"):
                with service.lock:
                    service.queue_dialog_locked(entry, "codex", "terminal-permission", detail)
                service.send_dialog(entry, "codex", service.deliveries.get_nowait()[-1])

            def ticks():
                capture.return_value = resized, first.replace(b"run the following", b"run\nthe following")
                yield False
                self.assertTrue(service.deliveries.empty())
                self.assertEqual(entry.dialog_picture.screen, resized)
                capture.return_value = resized, "›".encode()
                yield False
                yield True

            with mock.patch.object(service.stopped, "wait", side_effect=ticks()):
                service.watch_dialog(entry)
            notice = service.deliveries.get_nowait()[-1]
            capture.return_value = resized, first.replace(b"make check", b"make test")
            service.send_dialog(entry, "codex", notice)
            self.assertEqual([call.args[0].detail for call in send.call_args_list], ["make check", "make test"])
            self.assertTrue(service.deliveries.empty())

    def test_dialog_signal_after_resize_waits_only_if_the_same_dialog_is_visible(self):
        """Height and footer changes must not steal a request's caption or delay a visible replacement."""
        service = notify_service.Service(deliver=mock.Mock())
        entry = notify_service.Registration(
            notify_service.Origin("codex", "project", "id", "target"), ("fake", "101"), None,
            control_user=101, control_marker="marker",
        )
        bot = telegram_control.Bot(service, "fake", 101, 101, "", request=mock.Mock())
        service.registrations["id"] = entry
        service.bots["fake"] = bot
        fields = dict.fromkeys(telegram_control._FORMATS, "0")
        screen = telegram_control.Screen(fields | {"pane_width": "80", "pane_height": "12"})
        resized = replace(screen, fields=screen.fields | {"pane_height": "14"})
        first = b"Would you like to run the following command?\n  $ make check\n  1. Yes\nEnter to confirm\n12:01"

        def signal(detail):
            with service.lock:
                service.queue_dialog_locked(entry, "codex", "terminal-permission", detail)
            service.send_dialog(entry, "codex", service.deliveries.get_nowait()[-1])

        with (mock.patch.object(telegram_control, "capture", return_value=(screen, first)) as capture,
              mock.patch.object(telegram_control, "SAMPLE_PAUSE", 0),
              mock.patch.object(service, "start_dialog_watch_locked"),
              mock.patch.object(bot, "send_picture", return_value=71) as send):
            signal("make check")
            resized_first = first.replace(b"12:01", b"12:02") + b"\n\n"
            capture.return_value = resized, resized_first
            self.assertFalse(entry.dialog_picture.matches(telegram_control.Picture.capture(entry)))
            signal("make test")
            send.assert_called_once()
            self.assertEqual([notice.detail for notice in entry.dialog_queue], ["make test"])

            # The next request can replace the answered one with no editor frame in between.
            second = resized_first.replace(b"make check", b"make test")
            capture.return_value = resized, second
            with mock.patch.object(service.stopped, "wait", side_effect=[False, True]):
                service.watch_dialog(entry)
            service.send_dialog(entry, "codex", service.deliveries.get_nowait()[-1])

            third = first.replace(b"make check", b"make install")
            capture.return_value = screen, third
            signal("make install")
            self.assertEqual([(call.args[0].detail, call.args[1].raw) for call in send.call_args_list],
                             [("make check", first), ("make test", second), ("make install", third)])
            self.assertFalse(entry.dialog_queue)
            self.assertTrue(service.deliveries.empty())

    def test_target_state_distinguishes_paused_stopped_removed_and_unknown(self):
        """A failed tmux listing gives no proof of a live pane or a closed container."""
        origin = notify_service.Origin("claude", "project", "id", "target", container="box", executable="/podman")
        states = notify_service.TargetState
        with mock.patch.object(sessions, "tmux_sessions", return_value=[]):
            self.assertIs(notify_service._target_live(origin, {}), states.CLOSED)

        results = (
            ((mock.Mock(returncode=0, stdout=b"paused"),), states.PAUSED),
            ((mock.Mock(returncode=0, stdout=b"exited"),), states.CLOSED),
            ((mock.Mock(returncode=125), mock.Mock(returncode=1)), states.CLOSED),
            ((mock.Mock(returncode=125), mock.Mock(returncode=125)), states.UNKNOWN),
            ((mock.Mock(returncode=0, stdout=b"running"),), states.UNKNOWN),
        )
        with mock.patch.object(sessions, "tmux_sessions", side_effect=AgentBoxError("could not list sessions")):
            for answers, expected in results:
                with self.subTest(expected=expected), mock.patch.object(
                    notify_service.subprocess, "run", side_effect=answers,
                ):
                    self.assertIs(notify_service._target_live(origin, {}), expected)

    def test_unverified_route_expires(self):
        """A prolonged probe failure must not keep a detached route indefinitely."""
        service = notify_service.Service()
        origin = notify_service.Origin("claude", "project", "id", "target")
        token = "a" * 64
        service.registrations[token] = notify_service.Registration(origin, ("bot", "chat"), None)
        with (mock.patch.object(notify_service, "_target_live", return_value=notify_service.TargetState.UNKNOWN),
              mock.patch.object(notify_service.time, "monotonic", return_value=0) as now,
              mock.patch.object(service.stopped, "wait", side_effect=[False, True, False, True])):
            service.retire_closed()
            self.assertIn(token, service.registrations)
            now.return_value = notify_service.TARGET_PROBE_GRACE
            service.retire_closed()
            self.assertNotIn(token, service.registrations)

    def test_host_recovery_releases_old_grant_before_reusing_pane_name(self):
        """Recovery in the same PID releases the old route before opening a replacement."""
        actions = []

        @contextmanager
        def registration(origin, _credentials, *, proxy):
            self.assertTrue(origin.provider_remote)
            actions.append("register")
            yield fixture_route()
            actions.append("release")

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (mock.patch.object(runtime, "HOST_SESSIONS_ROOT", root / "host"),
                  mock.patch.object(runtime, "inside_box", return_value=False),
                  mock.patch.object(paths, "private_host_tmux_socket", return_value=root / "tmux"),
                  mock.patch.object(runtime, "private_host_launch_root", return_value=root),
                  mock.patch.object(runtime, "record_workspace_path"),
                  mock.patch.object(runtime, "tmux_sessions", return_value=[]),
                  mock.patch.object(runtime, "write_session_environment"),
                  mock.patch.object(runtime, "retire_finished_handoff"),
                  mock.patch.object(runtime.shutil, "which", return_value="/bin/bash"),
                  mock.patch.object(runtime.subprocess, "call", return_value=0),
                  mock.patch.object(runtime.TmuxSession, "finish", return_value=0),
                  mock.patch.object(runtime.host_k3s, "admission_lock", side_effect=nullcontext),
                  mock.patch.object(runtime.herdr, "clear_status"),
                  mock.patch.object(runtime.herdr, "recovering", side_effect=[False, True]),
                  mock.patch.object(runtime.herdr, "recorded_exit", side_effect=[1, 0]),
                  mock.patch.object(notify_service, "launch", side_effect=registration),
                  mock.patch.object(notify_service, "retire_host_target", side_effect=lambda _: actions.append("retire")),
                  mock.patch.object(runtime.herdr, "recover_crash") as recover):
                def launch():
                    return runtime.host_tmux_launch(Workspace(root, root), "claude", ["claude"], {},
                                                    "/bin/tmux", herdr_key="a" * 32, provider_remote=True)
                recover.side_effect = lambda *_: launch()
                self.assertEqual(launch(), 0)
        self.assertEqual(actions, ["register", "release", "retire", "register", "release"])

    def test_notify_test_uses_host_proxy_policy(self):
        """The manual test uses the launcher's transport rule and honors shell opt-outs."""
        config = Config()
        config.host.notifications.enabled = True
        config.host.notifications.telegram_token = "bot-test"
        config.host.notifications.telegram_chat_id = "123"
        config.agents.proxy = AgentProxyConfig(True, "http://test-proxy:8888", no_proxy=".telegram.org")
        with (mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch.object(cli, "load_config", return_value=config),
              mock.patch.object(notify, "telegram_send", return_value=True) as send,
              mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://ambient-proxy"}, clear=True),
              mock.patch("builtins.print")):
            cli.notify_command(["test"])
            self.assertEqual(send.call_args.kwargs["proxy"], "")
            config.agents.proxy.enabled = False
            cli.notify_command(["test"])
            self.assertEqual(send.call_args.kwargs["proxy"], "http://ambient-proxy")
            send.reset_mock()
            os.environ[notify.NOTIFY_OFF_ENV] = "1"
            with self.assertRaises(SystemExit):
                cli.notify_command(["test"])
            send.assert_not_called()

    def test_disabled_launch_leaves_no_socket_and_does_not_start_service(self):
        """A missing destination or opt-out requires only the normal launch path."""
        with mock.patch.object(notify_service, "_register") as register:
            with notify_service.launch(notify_service.Origin("codex", "project", "id"), None) as env:
                self.assertEqual(env, {})
        register.assert_not_called()

    def test_prepare_empty_workspace_event_directory_skips_retirement(self):
        """An opted-out box can relaunch while the idle notification service exits."""
        with (TemporaryDirectory(prefix="ab-notify-") as tmp,
              mock.patch.object(notify_service, "_control", side_effect=ConnectionResetError) as control):
            directory = Path(tmp) / "events"
            directory.mkdir(mode=0o700)
            notify_service.prepare_workspace_event_directory(directory)
            self.assertEqual(list(directory.iterdir()), [])
        control.assert_not_called()

    def test_unretired_previous_box_does_not_block_the_next_launch(self):
        """Notifications are optional, so a service that cannot drop old grants costs a warning only."""
        for outcome in ({"return_value": False}, {"side_effect": TimeoutError}):
            with (self.subTest(outcome=outcome), TemporaryDirectory(prefix="ab-notify-") as tmp,
                  mock.patch.object(notify_service, "_control", **outcome),
                  mock.patch.object(runtime, "warn") as warn):
                directory = Path(tmp) / "events"
                directory.mkdir(mode=0o700)
                (directory / notify_service.SOCKET_NAME).write_text("")
                notify_service.prepare_workspace_event_directory(directory)
                self.assertEqual(list(directory.iterdir()), [])
                self.assertIn("did not retire", warn.call_args.args[0])
