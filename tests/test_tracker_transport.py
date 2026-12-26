"""Lost tracker replies must not invite a duplicate write or look like bad input."""
import contextlib
import http.client
import io
import json
import ssl
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, Mock, patch

from agent_box import workflow
from agent_box.repo_binding import Binding
from agent_box.tracker import cli, core, github_api, transport
from agent_box.tracker.github_api import GitHubClient
from agent_box.tracker.jira_api import JiraClient
from agent_box.tracker.vikunja import VikunjaAdapter
from agent_box.tracker.vikunja_api import APIError, VikunjaClient


class PlainKeepAlive(transport.KeepAliveHandler):
    """The same handling over plain HTTP, so a test server needs no certificate."""
    connection_class = http.client.HTTPConnection
    handler_order = 400  # Ahead of urllib's own HTTP handler.
    http_open = transport.KeepAliveHandler.https_open
    http_request = urllib.request.AbstractHTTPHandler.do_request_


class ConnectionReuseTests(unittest.TestCase):
    def setUp(self):
        test = self
        self.requests, self.connections, self.closed = [], [], threading.Event()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def setup(self):
                super().setup()
                test.connections.append(self.client_address)

            def do_GET(self):
                self.reply()

            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.reply()

            def reply(self):
                test.requests.append((self.command, self.path))
                status = {'/missing': 404, '/moved': 302}.get(self.path, 200)
                self.send_response(status)
                if status == 302:
                    self.send_header('Location', '/target')
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'{}')
                # Dropped without notice, as a server or proxy drops an idle connection.
                self.close_connection = self.path == '/drop'

        class Server(ThreadingHTTPServer):
            def shutdown_request(self, request):
                super().shutdown_request(request)
                test.closed.set()

            def handle_error(self, request, client_address):
                pass  # The client drops connections with replies unread, on purpose.

        server = Server(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.url = f'http://127.0.0.1:{server.server_address[1]}'
        self.open = urllib.request.build_opener(urllib.request.ProxyHandler({}), PlainKeepAlive(),
                                                github_api.NoRedirect()).open

        def stop():
            for connection, _ in transport._LOCAL.__dict__.pop('connections', {}).values():
                connection.close()
            server.shutdown()
            thread.join()
            server.server_close()

        self.addCleanup(stop)

    def get(self, path, data=None):
        with self.open(urllib.request.Request(self.url + path, data=data), timeout=10) as response:
            return response.status, response.read()

    def test_requests_of_one_command_share_a_connection_also_after_an_error_reply(self):
        """A new TLS handshake per request took longer than the requests themselves."""
        self.assertEqual(self.get('/first'), (200, b'{}'))
        with self.assertRaises(urllib.error.HTTPError) as refused:
            self.get('/missing')
        with refused.exception as reply:
            self.assertEqual((reply.code, reply.read()), (404, b'{}'))
        self.assertEqual(self.get('/second', b'{}'), (200, b'{}'))
        self.assertEqual(len(self.connections), 1)

    def test_a_dropped_connection_is_replaced_and_the_write_sent_once(self):
        """Writing into a connection the server closed would report an unknown outcome for nothing."""
        self.get('/drop')
        self.assertTrue(self.closed.wait(10))
        self.assertEqual(self.get('/write', b'{}'), (200, b'{}'))
        self.assertEqual(self.requests.count(('POST', '/write')), 1)
        self.assertEqual(len(self.connections), 2)

    def test_an_unread_reply_or_a_long_idle_connection_is_not_reused(self):
        """Leftover bytes would be read as the next reply, and an old connection may be gone unnoticed."""
        with self.open(self.url + '/unread', timeout=10):
            pass
        self.get('/second')
        self.assertEqual(len(self.connections), 2)
        with patch.object(transport, 'IDLE_SECONDS', -1):
            self.get('/third')
        self.assertEqual(len(self.connections), 3)

    def test_a_redirect_is_still_not_followed(self):
        """The token belongs to the configured endpoint, never a redirect destination."""
        with self.assertRaises(urllib.error.HTTPError) as refused:
            self.get('/moved')
        with refused.exception as reply:
            self.assertEqual(reply.code, 302)
        self.assertEqual(self.requests, [('GET', '/moved')])


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.pauses = self.enterContext(patch.object(core.time, "sleep"))

    def test_a_read_survives_a_dropped_connection_and_a_write_is_sent_once(self):
        """One lost connection used to stop a whole workflow step, although repeating a read is always safe."""
        reply = lambda: io.BytesIO(b'{"data": {}, "id": 7}')
        gateway = lambda: urllib.error.HTTPError("https://example.invalid", 502, "bad gateway", {}, io.BytesIO(b"{}"))
        url = {GitHubClient: "https://api.github.com"}
        clients = ((VikunjaClient, lambda client: client.get("/tasks/7"), lambda client: client.post("/tasks", {})),
                   (JiraClient, lambda client: client.request("GET", "/myself"),
                    lambda client: client.request("POST", "/issue", {})),
                   (GitHubClient, lambda client: client.graphql("query Read { viewer { id } }"),
                    lambda client: client.graphql("mutation Write { noop }")))
        for client_type, read, write in clients:
            for failure in (ConnectionResetError("reset"), gateway()):
                with self.subTest(client=client_type.__name__, failure=type(failure).__name__):
                    response = reply()
                    response.status, response.headers = 200, {}
                    opener = Mock(side_effect=[failure, TimeoutError("timeout"), response])
                    self.assertIsNotNone(read(client_type(url.get(client_type, "https://example.invalid"), "synthetic", opener=opener)))
                    self.assertEqual(opener.call_count, 3)
                    opener = Mock(side_effect=ConnectionResetError("reset"))
                    with self.assertRaises(cli.TrackerError) as caught:
                        write(client_type(url.get(client_type, "https://example.invalid"), "synthetic", opener=opener))
                    self.assertEqual(caught.exception.category, "unknown-outcome")
                    opener.assert_called_once()

    def test_a_read_that_cannot_succeed_or_used_its_time_is_not_repeated(self):
        """A rejected certificate stays rejected, and two full timeouts are enough waiting for one read."""
        certificate = urllib.error.URLError(ssl.SSLCertVerificationError("untrusted"))
        for failure, clock, calls in ((certificate, [0, 0], 1), (TimeoutError("timeout"), [0, 30, 60], 2)):
            opener = Mock(side_effect=failure)
            with self.subTest(failure=type(failure).__name__), patch.object(core.time, "monotonic", side_effect=clock), \
                    self.assertRaises(APIError):
                VikunjaClient("https://example.invalid", "synthetic", timeout=30, opener=opener).get("/tasks")
            self.assertEqual(opener.call_count, calls)

    def test_vikunja_empty_success_cannot_confirm_a_comment_or_authorize_a_retry(self):
        """An accepted POST can have no usable receipt, even with a successful HTTP status."""
        for status, body in ((204, b""), (201, b"{}"), (200, b'{"id":null}'), (200, b'{"id":true}'),
                             (200, b'{"id":0}'), (200, b'{"id":" "}')):
            with self.subTest(status=status, body=body):
                reply = io.BytesIO(body)
                reply.status = status
                opener = Mock(return_value=reply)
                client = VikunjaClient("https://tracker.example", "synthetic", opener=opener)
                tracker = VikunjaAdapter(client.url, client.token, Binding("vikunja", client.url, "1"), client)
                with patch.object(tracker, "get", return_value=cli.Task("21", "1", "Work")):
                    error = self.diagnostic(cli, lambda: tracker.comment("21", "verified"))
                self.assertEqual((error["category"], error["retryable"]), ("unknown-outcome", False))
                opener.assert_called_once()

    def diagnostic(self, command, operation):
        output = io.StringIO()
        redirect = contextlib.redirect_stderr if command is cli else contextlib.redirect_stdout
        with patch.object(command, 'dispatch', side_effect=lambda _: operation()), redirect(output):
            self.assertEqual(command.main(['status'] if command is cli else ['inspect', '1']), 2)
        return json.loads(output.getvalue())

    def test_accepted_write_with_lost_reply_reports_unknown_without_repeating(self):
        """A timeout or empty close-delimited success can follow a committed task creation."""
        for reply in ('headers-timeout', 'body-timeout', 200, 201):
            with self.subTest(reply=reply):
                release = threading.Event()
                received = []

                class Handler(BaseHTTPRequestHandler):
                    def log_message(self, *args):
                        pass

                    def do_POST(self):
                        received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                        if isinstance(reply, int):
                            self.send_response(reply)
                            self.end_headers()
                            return
                        if reply == 'body-timeout':
                            self.send_response(200)
                            self.send_header('Content-Length', '100')
                            self.end_headers()
                            self.wfile.write(b'{')
                            self.wfile.flush()
                        release.wait(2)

                server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
                thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
                thread.start()
                try:
                    client = VikunjaClient(f'http://127.0.0.1:{server.server_port}', 'fixture-secret', timeout=0.1)
                    adapter = VikunjaAdapter(client.url, client.token, Binding('vikunja', client.url, '1'), client)
                    with patch.object(adapter, "board"):
                        result = self.diagnostic(cli, lambda: adapter.create('1', 'fixture'))
                    self.assertEqual(received, [{'title': 'fixture', 'description': '', 'priority': 0}])
                    self.assertEqual((result['category'], result['retryable']), ('unknown-outcome', False))
                    self.assertIn('reread', result['error'])
                finally:
                    release.set()
                    server.shutdown()
                    server.server_close()
                    thread.join()

    def test_network_failures_distinguish_read_retry_from_unknown_write(self):
        """Exception wrapping and response phase cannot change retry safety or leak the token."""
        failures = (TimeoutError('fixture-secret timeout'), ConnectionResetError('fixture-secret reset'),
                    urllib.error.URLError(TimeoutError('fixture-secret timeout')),
                    http.client.RemoteDisconnected('fixture-secret disconnected'),
                    http.client.IncompleteRead(b'fixture-secret', 20))
        for method in ('GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE'):
            for failure in failures:
                for phase in ('open', 'read'):
                    with self.subTest(method=method, failure=type(failure).__name__, phase=phase):
                        opener = Mock()
                        if phase == 'open':
                            opener.side_effect = failure
                        else:
                            response = MagicMock()
                            response.__enter__.return_value = response
                            response.headers = {}
                            response.read.side_effect = failure
                            opener.return_value = response
                        client = VikunjaClient('https://example.invalid', 'fixture-secret', opener=opener)
                        with self.assertRaises(APIError) as caught:
                            client.request(method, '/tasks')
                        read = method in ('GET', 'HEAD')
                        self.assertEqual(caught.exception.category, 'transport' if read else 'unknown-outcome')
                        self.assertEqual(caught.exception.retryable, read)
                        self.assertNotIn('fixture-secret', str(caught.exception))
                        self.assertEqual(opener.call_count, 3 if read else 1)

    def test_http_status_does_not_advertise_repeating_writes(self):
        """A gateway/server failure may follow a write; explicit denials retain their meaning."""
        for method in ('GET', 'POST'):
            for status in (401, 403, 404, 408, 409, 412, 422, 429, 500, 502, 503, 504):
                with self.subTest(method=method, status=status):
                    bodies = [io.BytesIO(b'{"detail":"fixture-secret failed","code":123}') for _ in range(3)]
                    # Unused HTTPError instances can emit a ResourceWarning into a later CLI diagnostic.
                    opener = Mock(side_effect=(urllib.error.HTTPError('https://example.invalid', status, 'failed', {}, body)
                                               for body in bodies))
                    client = VikunjaClient('https://example.invalid', 'fixture-secret', opener=opener)
                    with self.assertRaises(APIError) as caught:
                        client.request(method, '/tasks')
                    found = caught.exception
                    self.assertEqual((found.status, found.code), (status, 123))
                    expected = ('unknown-outcome' if method == 'POST' and (status == 408 or status >= 500) else
                                'authentication' if status in (401, 403) else
                                'conflict' if status in (409, 412) else
                                'transport' if status in (408, 429, 500, 502, 503, 504) else 'provider')
                    self.assertEqual(found.category, expected)
                    self.assertEqual(found.retryable, method == 'GET' and status in (408, 429, 500, 502, 503, 504))
                    self.assertNotIn('fixture-secret', str(found))
                    repeated = method == 'GET' and status in (502, 503, 504)
                    self.assertEqual(opener.call_count, 3 if repeated else 1)
                    self.assertTrue(all(body.closed for body in bodies[:opener.call_count]))

    def test_unreadable_error_body_keeps_received_status(self):
        """A truncated denial must not become an unknown write or bad input."""
        for status, category in ((401, 'authentication'), (409, 'conflict'), (503, 'unknown-outcome')):
            with self.subTest(status=status):
                body = Mock()
                body.read.side_effect = TimeoutError('fixture-secret timeout')
                error = urllib.error.HTTPError('https://example.invalid', status, 'fixture-secret failed', {}, body)
                self.addCleanup(error.close)
                client = VikunjaClient('https://example.invalid', 'fixture-secret', opener=Mock(side_effect=error))
                with self.assertRaises(APIError) as caught:
                    client.post('/tasks', {})
                self.assertEqual((caught.exception.category, caught.exception.retryable), (category, False))
                self.assertNotIn('fixture-secret', str(caught.exception))
                body.close.assert_called()

    def test_invalid_success_payload_is_not_bad_command_input(self):
        """A write can succeed before malformed JSON prevents receipt of its identity."""
        for method in ('GET', 'POST'):
            for payload in (b'', b'{', b'\xff'):
                with self.subTest(method=method, payload=payload):
                    opener = Mock(return_value=io.BytesIO(payload))
                    client = VikunjaClient('https://example.invalid', 'fixture-secret', opener=opener)
                    with self.assertRaises(APIError) as caught:
                        client.request(method, '/tasks')
                    self.assertEqual(caught.exception.category, 'provider' if method == 'GET' else 'unknown-outcome')
                    self.assertFalse(caught.exception.retryable)
                    self.assertEqual(opener.call_count, 1)

    def test_no_content_success_and_head_do_not_require_json(self):
        """An empty delete/update response or HEAD is legitimate, not an uncertain write."""
        for method, status in (('DELETE', 204), ('PUT', 204), ('POST', 205), ('HEAD', 200)):
            with self.subTest(method=method, status=status):
                response = io.BytesIO(b'')
                response.status = status
                opener = Mock(return_value=response)
                client = VikunjaClient('https://example.invalid', 'fixture-secret', opener=opener)
                self.assertIsNone(client.request(method, '/tasks/7'))
                self.assertEqual(opener.call_count, 1)

    def test_cli_and_workflow_preserve_transport_diagnostics(self):
        """Both entrypoints must expose the same safe recovery after a failed request."""
        for command in (cli, workflow):
            for method in ('GET', 'POST'):
                with self.subTest(command=command.__name__, method=method):
                    client = VikunjaClient('https://example.invalid', 'fixture-secret',
                                          opener=Mock(side_effect=TimeoutError('timeout')))
                    result = self.diagnostic(command, lambda: client.request(method, '/tasks'))
                    self.assertEqual(result['category'], 'transport' if method == 'GET' else 'unknown-outcome')
                    self.assertEqual(result['retryable'], method == 'GET')
                    if method == 'GET':
                        self.assertIn('Retry only the failed read', result['error'])
        result = self.diagnostic(cli, Mock(side_effect=FileNotFoundError('missing description')))
        self.assertEqual(result['category'], 'input')

    def test_failed_verification_read_does_not_invite_repeating_the_whole_command(self):
        """A successful write followed by a failed GET must remain a single write."""
        opener = Mock(side_effect=[io.BytesIO(b'{"id":7}'), *[TimeoutError('timeout')] * 3])
        client = VikunjaClient('https://example.invalid', 'fixture-secret', opener=opener)

        def create_then_read():
            created = client.post('/tasks', {'title': 'fixture'})
            return client.get(f"/tasks/{created['id']}")

        result = self.diagnostic(cli, create_then_read)
        self.assertEqual([call.args[0].method for call in opener.call_args_list], ['POST', *['GET'] * 3])
        self.assertTrue(result['retryable'])
        self.assertIn('Retry only the failed read', result['error'])
        self.assertIn('may have completed earlier writes', result['error'])
