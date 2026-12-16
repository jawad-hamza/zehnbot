"""Outbound HTTP for knowledge ingestion, hardened against SSRF.

Tenants are untrusted and can ask the server to fetch arbitrary URLs, so every hop
(including redirects) must resolve to a public address, and downloads are size-capped.

Checking a name and then connecting to it are two separate DNS lookups, and whoever owns the name can answer
them differently: a public address for the check, an internal one for the connection. So the check also sits
where the connection is made. `connect_public` looks the name up once and connects to exactly what it checked."""
import ipaddress
import socket
from typing import List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpcore2
import httpx2
import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

USER_AGENT = "ChatBotKnowledgeBot/1.0"
MAX_REDIRECTS = 5
ALLOWED_PORTS = {None, 80, 443, 8080, 8443}


class UnsafeURLError(ValueError):
    pass


def _is_public(ip_text: str) -> bool:
    ip = ipaddress.ip_address(ip_text)
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global


def _resolve_public(host: str, port: int) -> List[tuple]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        raise UnsafeURLError("Host could not be resolved")
    if not infos or not all(_is_public(info[4][0].split("%")[0]) for info in infos):
        raise UnsafeURLError("That address is not publicly routable")
    return infos


def connect_public(host: str, port: int, timeout: Optional[float] = None, source_address=None, socket_options=None) -> socket.socket:
    """Like socket.create_connection, but only ever to a public address."""
    error: Optional[OSError] = None
    for family, kind, proto, _, address in _resolve_public(host.strip("[]"), port):
        sock = socket.socket(family, kind, proto)
        try:
            for option in socket_options or ():
                sock.setsockopt(*option)
            sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(address)
            return sock
        except OSError as exc:
            error = exc
            sock.close()
    raise error


# ---------- the same rule for `requests` (knowledge import, website colours) ----------

class _PublicOnly:
    """Everything else (TLS, certificate checks, the Host header) still uses the real host name."""

    def _new_conn(self):
        try:
            return connect_public(self._dns_host, self.port, self.timeout, self.source_address, self.socket_options)
        except socket.timeout as exc:
            raise ConnectTimeoutError(self, f"Connection to {self.host} timed out") from exc
        except OSError as exc:
            raise NewConnectionError(self, f"Failed to establish a new connection: {exc}") from exc


class _PublicHTTPConnection(_PublicOnly, HTTPConnection):
    pass


class _PublicHTTPSConnection(_PublicOnly, HTTPSConnection):
    pass


class _PublicHTTPPool(HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class PublicOnlyAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _PublicHTTPPool, "https": _PublicHTTPSPool}


# ---------- the same rule for `httpx2`, which the OpenAI SDK uses (a customer's own AI endpoint) ----------

class _PublicOnlyBackend(httpcore2.SyncBackend):
    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        options = [(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1), *(socket_options or ())]
        source = (local_address, 0) if local_address else None
        try:
            sock = connect_public(host, port, timeout, source, options)
        except socket.timeout as exc:
            raise httpcore2.ConnectTimeout(str(exc)) from exc
        except OSError as exc:
            raise httpcore2.ConnectError(str(exc)) from exc
        return _stream(sock)


def _stream(sock: socket.socket) -> httpcore2.NetworkStream:
    from httpcore2._backends.sync import SyncStream
    return SyncStream(sock)


class PublicOnlyTransport(httpx2.HTTPTransport):
    def __init__(self):
        super().__init__(trust_env=False)
        self._pool.close()
        self._pool = httpcore2.ConnectionPool(ssl_context=httpx2.create_ssl_context(trust_env=False), network_backend=_PublicOnlyBackend())


def assert_public_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURLError("URL must start with http:// or https://")
    if parsed.username or parsed.password:
        raise UnsafeURLError("URLs with embedded credentials are not allowed")
    host = parsed.hostname
    if not host:
        raise UnsafeURLError("URL has no host")
    try:
        port = parsed.port
    except ValueError:
        raise UnsafeURLError("URL has an invalid port")
    if port not in ALLOWED_PORTS:
        raise UnsafeURLError("That port is not allowed")
    _resolve_public(host, port or (443 if parsed.scheme == "https" else 80))


def safe_get(url: str, timeout: float, max_bytes: int) -> Tuple[str, int, str, bytes]:
    """GET `url`, following redirects manually with re-validation.
    Returns (final_url, status_code, content_type, body truncated to max_bytes)."""
    session = requests.Session()
    session.trust_env = False   # ignore proxy env vars; they would bypass the address check
    session.mount("http://", PublicOnlyAdapter())
    session.mount("https://", PublicOnlyAdapter())
    try:
        for _ in range(MAX_REDIRECTS + 1):
            assert_public_url(url)
            resp = session.get(
                url,
                timeout=timeout,
                headers={"User-Agent": USER_AGENT},
                allow_redirects=False,
                stream=True,
            )
            try:
                if resp.is_redirect or resp.is_permanent_redirect:
                    location = resp.headers.get("location")
                    if not location:
                        raise UnsafeURLError("Redirect without a location")
                    url = urljoin(url, location)
                    continue
                body = b""
                for block in resp.iter_content(chunk_size=65536):
                    body += block
                    if len(body) >= max_bytes:
                        body = body[:max_bytes]
                        break
                return url, resp.status_code, resp.headers.get("content-type", ""), body
            finally:
                resp.close()
        raise UnsafeURLError("Too many redirects")
    finally:
        session.close()
