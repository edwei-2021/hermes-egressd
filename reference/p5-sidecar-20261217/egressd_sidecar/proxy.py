"""Authenticated loopback HTTP proxy with opaque HTTPS CONNECT tunneling.

The proxy verifies a *connection* identity and host mapping. It cannot inspect
or count requests inside HTTPS tunnels and must never claim per-request permit
enforcement. That obligation belongs to a verified Chromium interceptor using
PairingLedger. No TLS certificate generation, decryption, or MITM is present.

This reference intentionally accepts only HTTP/1.1 proxy requests with a
Content-Length body (or no body); chunked client upload and Upgrade are
rejected. They must be implemented and tested before claiming general HTTP
browser compatibility. Responses may be streamed in any HTTP/1.1 framing.
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import re
import secrets
from dataclasses import dataclass
from urllib.parse import urlsplit

from .governor import GovernorDenied, UnixGovernor

MAX_HEADER = 16384
MAX_BODY = 8 * 1024 * 1024
_TOKEN = re.compile(rb"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")


@dataclass(frozen=True)
class ProxyCredential:
    username: str
    password: str


class SessionRegistry:
    """Short-lived credentials scoped to a browser context, never origin HTTP."""

    def __init__(self):
        self._sessions: dict[str, tuple[str, str]] = {}

    def create(self, context_id: str) -> ProxyCredential:
        if not context_id:
            raise ValueError("missing context id")
        username = secrets.token_urlsafe(16)
        password = secrets.token_urlsafe(32)
        self._sessions[username] = (password, context_id)
        return ProxyCredential(username, password)

    def verify(self, value: str | None) -> str | None:
        if value is None or not value.lower().startswith("basic "):
            return None
        try:
            raw = base64.b64decode(value[6:].strip(), validate=True).decode("utf-8")
            username, password = raw.split(":", 1)
        except (ValueError, UnicodeDecodeError):
            return None
        record = self._sessions.get(username)
        if record and hmac.compare_digest(password, record[0]):
            return record[1]
        return None

    def revoke(self, credential: ProxyCredential) -> None:
        self._sessions.pop(credential.username, None)


class ProxyRequestError(ValueError):
    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status, self.reason = status, reason


def _parse_header(raw: bytes) -> tuple[str, str, list[tuple[str, str]]]:
    """Parse only the HTTP/1.1 proxy request head; reject ambiguous framing."""
    if len(raw) > MAX_HEADER or not raw.endswith(b"\r\n\r\n"):
        raise ProxyRequestError(400, "bad_header")
    lines = raw[:-4].split(b"\r\n")
    try:
        method, target, version = lines[0].decode("ascii").split(" ")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ProxyRequestError(400, "bad_request_line") from exc
    if version != "HTTP/1.1" or not method.isalpha():
        raise ProxyRequestError(400, "unsupported_request")
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if b":" not in line:
            raise ProxyRequestError(400, "bad_header")
        name, value = line.split(b":", 1)
        if not _TOKEN.fullmatch(name):
            raise ProxyRequestError(400, "bad_header_name")
        headers.append((name.decode("ascii").lower(),
                        value.strip().decode("latin-1")))
    return method.upper(), target, headers


def _single(headers: list[tuple[str, str]], name: str) -> str | None:
    values = [v for k, v in headers if k == name]
    if len(values) > 1:
        raise ProxyRequestError(400, "duplicate_" + name)
    return values[0] if values else None


def _authority(target: str) -> tuple[str, int]:
    """Parse an HTTP CONNECT authority, including bracketed IPv6 literals."""
    try:
        parsed = urlsplit("//" + target)
        if (parsed.username is not None or parsed.password is not None or
                parsed.path or parsed.query or parsed.fragment or
                not parsed.hostname or parsed.port is None):
            raise ValueError
        return parsed.hostname.lower().rstrip("."), parsed.port
    except ValueError as exc:
        raise ProxyRequestError(400, "bad_connect_authority") from exc


class AuthenticatedProxy:
    def __init__(self, governor: UnixGovernor, sessions: SessionRegistry,
                 *, log=None, connect_timeout_s: float = 5.0,
                 max_connections: int = 256):
        if max_connections < 1:
            raise ValueError("max_connections must be positive")
        self.gov, self.sessions = governor, sessions
        self.log = log or (lambda event, **fields: None)
        self.connect_timeout_s = connect_timeout_s
        self._capacity = asyncio.Semaphore(max_connections)
        self.server: asyncio.AbstractServer | None = None

    async def start(self, port: int = 0) -> int:
        if self.server is not None:
            raise RuntimeError("proxy already started")
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", port,
                                                  limit=MAX_HEADER + 1)
        return self.server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    async def _reply(self, writer: asyncio.StreamWriter, status: int,
                     reason: str, *, challenge=False) -> None:
        phrase = {400: "Bad Request", 403: "Forbidden", 407: "Proxy Authentication Required",
                  413: "Content Too Large", 501: "Not Implemented",
                  502: "Bad Gateway"}.get(status, "Error")
        headers = f"HTTP/1.1 {status} {phrase}\r\nContent-Length: 0\r\nConnection: close\r\n"
        if challenge:
            headers += 'Proxy-Authenticate: Basic realm="Hermes"\r\n'
        writer.write((headers + "\r\n").encode("ascii"))
        await writer.drain()
        self.log("proxy_reject", status=status, reason=reason)

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        if self._capacity.locked():
            await self._reply(writer, 502, "proxy_capacity")
            writer.close()
            await writer.wait_closed()
            return
        await self._capacity.acquire()
        try:
            try:
                raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
                method, target, headers = _parse_header(raw)
                auth = _single(headers, "proxy-authorization")
                context_id = self.sessions.verify(auth)
                if context_id is None:
                    # A first Basic challenge may be normal Chromium behavior;
                    # operational dashboards should separate challenge from
                    # repeated invalid credentials to avoid false positives.
                    self.log("ANOMALY untagged_connect", authenticated=False)
                    await self._reply(writer, 407, "proxy_auth_required", challenge=True)
                    return
                if method == "CONNECT":
                    host, port = _authority(target)
                    await self._allow(host, "https", port)
                    await self._connect(reader, writer, host, port, context_id)
                else:
                    await self._http(reader, writer, method, target, headers,
                                     context_id)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError,
                    asyncio.TimeoutError, UnicodeDecodeError) as exc:
                await self._reply(writer, 400, type(exc).__name__)
            except ProxyRequestError as exc:
                await self._reply(writer, exc.status, exc.reason)
            except GovernorDenied as exc:
                self.log("ANOMALY unmapped_connect", reason=exc.code)
                await self._reply(writer, 403, exc.code)
            except (OSError, RuntimeError) as exc:
                self.log("proxy_error", error=type(exc).__name__)
                await self._reply(writer, 502, "upstream_unavailable")
        finally:
            self._capacity.release()
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def _allow(self, host: str, scheme: str, port: int) -> None:
        if not 1 <= port <= 65535:
            raise ProxyRequestError(400, "bad_port")
        authority = f"[{host}]" if ":" in host else host
        await self.gov.bucket_for(f"{scheme}://{authority}:{port}/")

    async def _connect(self, reader, writer, host, port, context_id):
        upstream_r, upstream_w = await asyncio.wait_for(
            asyncio.open_connection(host, port), self.connect_timeout_s)
        self.log("proxy_connect", context=context_id, host=host, port=port)
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()

        async def copy(src, dst):
            try:
                while True:
                    data = await asyncio.wait_for(src.read(65536), timeout=120)
                    if not data:
                        break
                    dst.write(data)
                    await dst.drain()
            except (OSError, asyncio.TimeoutError):
                pass
            finally:
                try:
                    dst.write_eof()
                except (OSError, RuntimeError):
                    pass

        try:
            await asyncio.gather(copy(reader, upstream_w),
                                 copy(upstream_r, writer))
        finally:
            upstream_w.close()
            await upstream_w.wait_closed()

    async def _http(self, reader, writer, method, target, headers, context_id):
        try:
            url = urlsplit(target)
            if (url.scheme != "http" or not url.hostname or
                    url.username is not None or url.password is not None):
                raise ValueError
            host, port = url.hostname.lower().rstrip("."), (url.port or 80)
        except ValueError as exc:
            raise ProxyRequestError(400, "bad_absolute_url") from exc
        await self._allow(host, "http", port)
        if _single(headers, "transfer-encoding") or _single(headers, "upgrade"):
            raise ProxyRequestError(501, "unsupported_transfer_or_upgrade")
        length_text = _single(headers, "content-length")
        try:
            length = int(length_text) if length_text is not None else 0
        except ValueError as exc:
            raise ProxyRequestError(400, "bad_content_length") from exc
        if length < 0 or length > MAX_BODY:
            raise ProxyRequestError(413, "body_limit")
        host_header = _single(headers, "host")
        expected_host = url.netloc.lower()
        if not host_header or host_header.lower() != expected_host:
            raise ProxyRequestError(400, "host_mismatch")
        path = url.path or "/"
        if url.query:
            path += "?" + url.query
        upstream_r, upstream_w = await asyncio.wait_for(
            asyncio.open_connection(host, port), self.connect_timeout_s)
        try:
            # Never forward a proxy secret to the origin. Force one request
            # per upstream connection; response bytes are otherwise opaque.
            skipped = {"proxy-authorization", "proxy-connection", "connection",
                       "keep-alive", "te", "trailer"}
            head = f"{method} {path} HTTP/1.1\r\n".encode("ascii")
            for name, value in headers:
                if name not in skipped:
                    head += f"{name}: {value}\r\n".encode("latin-1")
            upstream_w.write(head + b"Connection: close\r\n\r\n")
            await upstream_w.drain()
            remaining = length
            while remaining:
                block = await asyncio.wait_for(reader.readexactly(min(65536, remaining)), 30)
                upstream_w.write(block)
                await upstream_w.drain()
                remaining -= len(block)
            self.log("proxy_http", context=context_id, host=host, port=port)
            while True:
                block = await asyncio.wait_for(upstream_r.read(65536), 120)
                if not block:
                    break
                writer.write(block)
                await writer.drain()
        finally:
            upstream_w.close()
            await upstream_w.wait_closed()
