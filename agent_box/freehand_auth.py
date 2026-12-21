"""Keep refresh-token rotation in Freehand's shared store, under its own auth.lock."""
import contextlib
from http.server import BaseHTTPRequestHandler
import json
import math
import os
import secrets
import socket
from socketserver import TCPServer
import subprocess
import threading
import time
from urllib.parse import parse_qs

from . import paths
from .atomicio import atomic_write_bytes, atomic_write_json, parse_shared_json, read_owned_file
from .provider_runner import ProviderFailure
from .workflow_state import open_directory


def plan_login(redactions=None):
    missing = ProviderFailure("Sign in to a ChatGPT plan with freehand login", "authentication", stage="preflight")
    try:
        with open_directory(paths.FREEHAND_HOME) as directory:
            if os.fstat(directory).st_uid != os.getuid():
                raise ValueError
            raw = read_owned_file(directory, "auth.json")
            if raw is None:
                raise missing
            data = parse_shared_json(raw)
            subject = data.get("active")
            accounts = data.get("accounts", {})
            account = accounts.get(subject)
            if (not subject or not account or account.get("plan_usage") is not True
                    or not account.get("refresh_token")):
                raise missing
            host_id = read_owned_file(directory, "host_id")
        if (not isinstance(subject, str) or account.get("subject", subject) != subject
                or not host_id or not host_id.strip()
                or not all(isinstance(account.get(key), str) and account[key].strip()
                           for key in ("client_id", "access_token", "refresh_token"))
                or type(account.get("expires_at")) not in (int, float) or not math.isfinite(account["expires_at"])
                or not isinstance(account.get("scopes", []), list)
                or not all(isinstance(scope, str) for scope in account.get("scopes", []))):
            raise ValueError
        if redactions is not None:
            for entry in accounts.values():
                for key in ("access_token", "refresh_token", "id_token"):
                    if isinstance(entry, dict) and isinstance(token := entry.get(key), str) and token:
                        redactions.add(token)
        return subject, account, host_id
    except FileNotFoundError:
        raise missing from None
    except (OSError, ValueError, AttributeError, TypeError, OverflowError):
        raise ProviderFailure("Cannot safely read Freehand plan credentials or host identity",
                              "configuration", stage="preflight") from None


class _TokenRequest(BaseHTTPRequestHandler):
    def log_message(self, *args):
        # The request line and headers are untrusted and may contain tokens.
        pass

    def _reply(self, token=None):
        body = json.dumps(token or {"error": "invalid_grant"}).encode()
        self.send_response(200 if token else 400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_error(self, *args, **kwargs):
        # Unsupported methods and malformed requests get the same refusal.
        self._reply()

    def do_POST(self):
        try:
            length, = self.headers.get_all("Content-Length", [])
            size = int(length)
            # BaseHTTPRequestHandler normalizes a leading double slash in self.path.
            if (self.requestline.split()[1] != "/api/accounts/oauth/token"
                    or "Transfer-Encoding" in self.headers or not 0 < size <= 8192):
                raise ValueError
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError
            form = parse_qs(raw.decode("ascii"), keep_blank_values=True, strict_parsing=True, max_num_fields=8)
            secret, = form.get("refresh_token", [])
            if (form.get("grant_type") != ["refresh_token"] or form.get("client_id") != [self.server.client_id]
                    or not secrets.compare_digest(secret.encode(), self.server.secret.encode())):
                raise ValueError
            token = self.server.refresh()
        except (ValueError, OSError, ProviderFailure, subprocess.SubprocessError):
            token = None
        self._reply(token)


class _Broker(TCPServer):
    # One client, one refresh at a time. Shutdown also interrupts a partial
    # request and stops waiting for a refresh in progress.
    def __init__(self, subject, client_id, secret, binary, cwd, env, redactions):
        self.subject, self.client_id, self.secret = subject, client_id, secret
        self.binary, self.cwd, self.redactions = binary, cwd, redactions
        # Snapshot the filtered transport before the role receives its loopback issuer.
        self.environment = dict(env, HOME=str(paths.HOST_HOME), FREEHAND_HOME=str(paths.FREEHAND_HOME),
                                PATH=os.defpath)
        self.stopping = False
        self.connection = self.process = None
        super().__init__(("127.0.0.1", 0), _TokenRequest)

    def finish_request(self, request, client_address):
        self.connection = request
        try:
            if not self.stopping:
                request.settimeout(3)
                super().finish_request(request, client_address)
        finally:
            self.connection = None

    def handle_error(self, request, client_address):
        # Never print request data or tracebacks on the runner's streams.
        pass

    def stop(self):
        self.stopping = True
        if connection := self.connection:
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
        self.shutdown()

    def account(self):
        subject, account, _ = plan_login(self.redactions)
        if (subject, account["client_id"]) != (self.subject, self.client_id):
            raise ValueError
        return account

    def refresh(self):
        # Check for logout or an account switch both before the refresh and
        # after Freehand has had a chance to replace auth.json.
        self.account()
        # `models` is the command that obtains a current access token through
        # Freehand's own Store (under auth.lock); `status` only reports expiry.
        process = subprocess.Popen([self.binary, "models", "--provider", "openai-responses"], cwd=self.cwd,
                                   env=self.environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        # Never kill it: the server rotates the refresh token before it
        # answers, so an interrupted refresh would sign the shared login out.
        # Cancellation only stops waiting; Freehand bounds its own request.
        deadline = time.monotonic() + 120
        while process.poll() is None:
            if self.stopping or time.monotonic() >= deadline:
                return None
            time.sleep(0.05)
        if process.returncode:
            return None
        account = self.account()
        return dict(access_token=account["access_token"], refresh_token=self.secret,
                    expires_in=max(1, account["expires_at"] - time.time()),
                    token_type=account.get("token_type", "Bearer"), scope=" ".join(account.get("scopes", [])))


@contextlib.contextmanager
def plan_broker(binary, env, cwd, profile, redactions):
    subject, account, host_id = plan_login(redactions)
    secret = secrets.token_urlsafe(32)
    redactions.add(secret)
    private = dict(account, refresh_token=secret)
    atomic_write_json(profile / "auth.json", {"active": subject, "accounts": {subject: private}}, 0o600)
    atomic_write_bytes(profile / "host_id", host_id, 0o600)
    with _Broker(subject, account["client_id"], secret, binary, cwd, env, redactions) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.stop()
            thread.join()
