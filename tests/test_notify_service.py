"""The host broker admits launch targets and accepts only scoped outbound notices."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import http.client
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from queue import Queue
import socket
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest import mock

from agent_box import notify, notify_service, paths, runtime, sessions


def fixture_route(*, container=False):
    root = paths.CONTAINER_NOTIFY_EVENTS if container else Path("/fixture/notify")
    return {notify_service.ROUTE_ENV: "a" * 64, notify_service.SOCKET_ENV: str(root / "events.sock")}


@contextmanager
def fixture_notification_launch(origin, credentials):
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
        """One service keeps both tmux targets after release and exits when the last closes."""
        with TemporaryDirectory(prefix="ab-notify-") as tmp:
            root = Path(tmp)
            live = {"claude-" + "a" * 12, "agy-" + "b" * 32}
            delivered = Queue()
            probes = Queue()
            processes = []

            def sink(origin, agent, kind, detail, credentials):
                delivered.put((origin, agent, kind, detail, credentials))
                notify.deliver_event(origin, agent, kind, detail, credentials)

            def urlopen(request, **_kwargs):
                wire.put((request.full_url, json.loads(request.data)))
                return BytesIO(b'{"ok":true}')

            def pane_list(container, **kwargs):
                probes.put((container, kwargs["desktop"], kwargs["host_root"]))
                return live.copy()

            def start(*_args, **_kwargs):
                server = Thread(target=notify_service.run, args=(root,), daemon=True)
                processes.append(server)
                server.start()
                return mock.Mock(poll=lambda: None if server.is_alive() else 0)

            wire = Queue()
            host = notify_service.Origin("claude", "trusted-host", "a" * 16, "claude-" + "a" * 12,
                                         host_root="/fixture/host")
            box = notify_service.Origin("agy", "trusted-box", "b" * 16, "agy-" + "b" * 32,
                                        desktop=True, container="1" * 64, executable="/fixture/podman")
            direct = notify_service.Origin("codex", "trusted-direct", "c" * 16)

            def enter(origin, credentials):
                context = notify_service.launch(origin, credentials)
                self.addCleanup(context.__exit__, None, None, None)
                return context, context.__enter__()

            # The process stub runs the real socket service on an isolated path.
            with (mock.patch.object(paths, "HOST_LOCK_ROOT", root),
                  mock.patch.object(paths, "CONTAINER_NOTIFY_EVENTS", paths.notify_events_root(root)),
                  mock.patch.object(runtime, "inside_box", return_value=False),
                  mock.patch.object(notify_service.subprocess, "Popen", side_effect=start) as popen,
                  mock.patch.object(notify_service, "Service", return_value=notify_service.Service(deliver=sink)),
                  mock.patch.object(sessions, "tmux_sessions", side_effect=pane_list),
                  mock.patch.object(notify.urllib.request, "urlopen", side_effect=urlopen),
                  ThreadPoolExecutor(max_workers=3) as pool):
                futures = [pool.submit(enter, origin, credentials) for origin, credentials in
                           ((host, ("bot-host", "host-chat")), (box, ("bot-box", "box-chat")),
                            (direct, ("bot-direct", "direct-chat")))]
                (host_ctx, host_route), (box_ctx, box_route), (direct_ctx, direct_route) = (
                    future.result(timeout=6) for future in futures
                )
                popen.assert_called_once()
                self.assertEqual(len({route[notify_service.ROUTE_ENV] for route in
                                      (host_route, box_route, direct_route)}), 3)
                for route in (host_route, box_route, direct_route):
                    self.assertTrue(set(route).isdisjoint(notify.BOT_KEYS))
                    self.assertNotIn("chat", str(route))

                # Even a registration-shaped message has no authority on the event socket.
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(2)
                    client.connect(box_route[notify_service.SOCKET_ENV])
                    client.sendall(b'["register","a","b","c"]\n')
                    self.assertEqual(client.recv(1), b"")

                host_ctx.__exit__(None, None, None)
                box_ctx.__exit__(None, None, None)
                expected_probes = {(None, False, Path("/fixture/host")), ("1" * 64, True, None)}
                observed = set()
                for _ in range(4):
                    observed.add(probes.get(timeout=3))
                    if observed == expected_probes:
                        break
                self.assertEqual(observed, expected_probes)

                snapshot = {"AGENT_BOX_RUNTIME_CONFIG": "/fixture/config.json"}
                payload = {"hook_event_name": "Stop", "cwd": "/untrusted/forged",
                           "last_assistant_message": "**Complete**\n\n" + "x" * 4096}
                with (mock.patch.dict(os.environ, snapshot | host_route, clear=True),
                      mock.patch.object(notify.sys, "stdin", StringIO(json.dumps(payload)))):
                    notify.notify_claude()
                with mock.patch.dict(os.environ, snapshot | box_route, clear=True):
                    notify.notify_agy(event="blocked", kind="permission")
                with mock.patch.dict(os.environ, snapshot | direct_route, clear=True):
                    notify.notify_codex(json.dumps(payload))
                self.assertEqual([delivered.get(timeout=4)[0] for _ in range(3)], [host, box, direct])
                requests = [wire.get(timeout=4) for _ in range(3)]
                self.assertEqual([data["chat_id"] for _, data in requests], ["host-chat", "box-chat", "direct-chat"])
                html = requests[1][1]["text"]
                markdown = requests[2][1]["rich_message"]["markdown"]
                self.assertIn("trusted-box", html)
                self.assertIn(r"trusted\-direct", markdown)
                self.assertIn("**Complete**", markdown)
                self.assertNotIn("forged", markdown)

                direct_ctx.__exit__(None, None, None)
                with mock.patch.dict(os.environ, snapshot | box_route | {notify.NOTIFY_OFF_ENV: "1"}, clear=True):
                    notify.notify_agy(event="blocked", kind="permission")
                notify_service.submit(direct_route, "codex", "finished", "expired")
                # Closing one pane leaves the other registered.
                live.remove(host.target)
                notify_service.submit(box_route, "agy", "auth", "")
                self.assertEqual(delivered.get(timeout=4)[0], box)
                self.assertEqual(wire.get(timeout=4)[1]["chat_id"], "box-chat")
                live.clear()
                processes[0].join(6)
                self.assertFalse(processes[0].is_alive())
                self.assertFalse(notify_service.control_path(root).exists())
                self.assertFalse((paths.notify_events_root(root) / "events.sock").exists())
                self.assertTrue(delivered.empty())

    def test_truncated_telegram_response_does_not_drop_next_notice(self):
        """A short response must leave the shared sender available for queued notices."""
        service = notify_service.Service()
        entry = notify_service.Registration(
            notify_service.Origin("claude", "project", "id"), ("token", "chat"), None,
        )
        service.deliveries.put((entry, "claude", "failed", "first error"))
        service.deliveries.put((entry, "claude", "failed", "second error"))
        service.deliveries.put(None)

        short_response = mock.MagicMock(spec=BytesIO)
        short_response.__enter__.return_value = short_response
        short_response.read.side_effect = http.client.IncompleteRead(b'{"ok":', 5)
        with mock.patch.object(
            notify.urllib.request, "urlopen", side_effect=[short_response, BytesIO(b'{"ok":true}')],
        ) as urlopen:
            service.send_events()

        self.assertEqual(
            [json.loads(call.args[0].data)["text"].splitlines()[-1]
             for call in urlopen.call_args_list],
            ["first error", "second error"],
        )

    def test_disabled_launch_leaves_no_socket_and_does_not_start_service(self):
        """A missing destination or opt-out requires only the normal launch path."""
        with mock.patch.object(notify_service, "_register") as register:
            with notify_service.launch(notify_service.Origin("codex", "project", "id"), None) as env:
                self.assertEqual(env, {})
        register.assert_not_called()
