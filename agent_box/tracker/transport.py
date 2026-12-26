"""One HTTPS connection for the requests a command makes to the same server.

urllib closes its connection after every request, so each read paid a new TLS
handshake, which took longer than the request itself. A connection is used
again only after the previous reply was read to its end, while the server has
neither closed it nor left it idle for long. Nothing is ever sent twice: a
repeated request could repeat a write, so a failure is reported as before.
"""
import http.client
import select
import threading
import time
import urllib.error
import urllib.request

#: Servers and proxies drop idle connections. Requests of one command follow each other closely,
#: so anything older is not worth the risk of a write failing on a connection that just closed.
IDLE_SECONDS = 5

# Per thread: http.client connections serve one request at a time.
_LOCAL = threading.local()


class _Response(http.client.HTTPResponse):
    finished = None

    def read(self, amt=None):
        data = super().read(amt)
        if amt is None:
            self.finished = time.monotonic()
        return data


def _reusable(connection, response):
    if response.finished is None or time.monotonic() - response.finished > IDLE_SECONDS or connection.sock is None:
        return False
    # Between requests a live server sends nothing: readable means it closed the connection.
    return not select.select([connection.sock], [], [], 0)[0]


class KeepAliveHandler(urllib.request.HTTPSHandler):
    """``https_open`` of urllib, without ``Connection: close``."""
    connection_class = http.client.HTTPSConnection

    def https_open(self, req):
        if not req.host:
            raise urllib.error.URLError("no host given")
        headers = dict(req.unredirected_hdrs)
        headers.update(req.headers)
        headers = {name.title(): value for name, value in headers.items()}
        # A proxy's login opens its tunnel and must not reach the server behind it.
        tunnel_headers = ({"Proxy-Authorization": headers.pop("Proxy-Authorization")}
                          if req._tunnel_host and "Proxy-Authorization" in headers else {})
        key = (self.connection_class, req.host, req._tunnel_host, *tunnel_headers.values())
        pool = _LOCAL.__dict__.setdefault("connections", {})
        connection, previous = pool.pop(key, (None, None))
        if connection is not None and not _reusable(connection, previous):
            connection.close()
            connection = None
        if connection is None:
            options = {"context": self._context} if self.connection_class is http.client.HTTPSConnection else {}
            connection = self.connection_class(req.host, timeout=req.timeout, **options)
            connection.response_class = _Response
            if req._tunnel_host:
                connection.set_tunnel(req._tunnel_host, headers=tunnel_headers)
        else:
            connection.timeout = req.timeout
            connection.sock.settimeout(req.timeout)
        try:
            try:
                connection.request(req.get_method(), req.selector, req.data, headers,
                                   encode_chunked=req.has_header("Transfer-encoding"))
            except OSError as exc:
                raise urllib.error.URLError(exc) from exc
            response = connection.getresponse()
        except BaseException:
            connection.close()
            raise
        pool[key] = connection, response
        response.url = req.get_full_url()
        response.msg = response.reason  # What urllib's error handlers expect here.
        return response


def build_opener(*handlers):
    """urllib's ``open`` with these handlers, keeping the connection for the next request."""
    return urllib.request.build_opener(KeepAliveHandler(), *handlers).open
