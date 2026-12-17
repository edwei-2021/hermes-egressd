"""Deterministic self-tests; no external site, Chromium, or socket required."""
import asyncio
import base64
import json
import unittest
from unittest.mock import patch

from egressd_sidecar.browser_gate import BrowserGate
from egressd_sidecar.governor import (AcquireUncertain, GovernorDenied, Grant,
                                     UnixGovernor)
from egressd_sidecar.ledger import PairingError, PairingLedger
from egressd_sidecar.proxy import (_authority, _parse_header, ProxyRequestError,
                                   SessionRegistry, AuthenticatedProxy)


class FakeGovernor:
    def __init__(self):
        self.acquires = []
        self.completions = []
        self.fail_complete = False
        self.pending = None

    async def bucket_for(self, url):
        if "unmapped" in url:
            raise GovernorDenied("no_bucket_map")
        return "fixture"

    async def acquire(self, bucket, op, trace_id, timeout_s):
        self.acquires.append((bucket, trace_id))
        if self.pending is not None:
            await self.pending.wait()
        if "deny" in trace_id:
            raise GovernorDenied("rate_exhausted", 0.5)
        if "uncertain" in trace_id:
            raise AcquireUncertain("acquire_uncertain")
        return Grant(f"p{len(self.acquires)}", bucket, 30)

    async def complete(self, grant, *, status=None, error=None):
        self.completions.append((grant.permit_id, status, error))
        if self.fail_complete:
            raise RuntimeError("journal unavailable")


class _FakeUDSSocket:
    def __init__(self, reply):
        self.reply = reply
        self.sent = b""
        self.connects = 0

    def __enter__(self): return self
    def __exit__(self, *args): pass
    def settimeout(self, seconds): pass
    def connect(self, path): self.connects += 1
    def sendall(self, payload): self.sent += payload
    def recv(self, count):
        data, self.reply = self.reply, b""
        return data


class GovernorWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_jsonl_domain_lookup_uses_existing_rpc(self):
        reply = (json.dumps({"id": 1, "result": {"domains": {
            "*.fixture.test": "fixture"}}}) + "\n").encode()
        sock = _FakeUDSSocket(reply)
        with patch("egressd_sidecar.governor.socket.socket", return_value=sock):
            bucket = await UnixGovernor("/tmp/fixture.sock").bucket_for(
                "https://a.fixture.test/one")
        self.assertEqual(bucket, "fixture")
        self.assertEqual(json.loads(sock.sent)["method"], "domains")
        self.assertEqual(sock.connects, 1)

    async def test_lost_acquire_reply_is_uncertain_without_retry(self):
        sock = _FakeUDSSocket(b"")
        with patch("egressd_sidecar.governor.socket.socket", return_value=sock):
            with self.assertRaises(AcquireUncertain):
                await UnixGovernor("/tmp/fixture.sock").acquire(
                    "fixture", "get", "trace-1")
        self.assertEqual(sock.connects, 1)


class FakePaused:
    def __init__(self, key, url="https://fixture.test/a"):
        self.key, self.context_id, self.url, self.method = key, "c1", url, "GET"
        self.continues = self.aborts = 0

    async def continue_request(self):
        self.continues += 1

    async def abort_request(self):
        self.aborts += 1


class LedgerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.gov = FakeGovernor()
        self.ledger = PairingLedger(self.gov, per_context=2, global_cap=3)
        self.gate = BrowserGate(self.ledger)

    async def test_grant_status_and_duplicate_terminal(self):
        req = FakePaused("ok")
        self.assertTrue(await self.gate.on_paused(req))
        self.assertEqual(req.continues, 1)
        await self.gate.on_finished("ok", 429)
        self.assertEqual(self.gov.completions, [("p1", 429, None)])
        with self.assertRaises(PairingError):
            await self.gate.on_finished("ok", 429)

    async def test_denied_and_unmapped_never_continue(self):
        a = FakePaused("deny")
        b = FakePaused("missing", "https://unmapped.test/")
        self.assertFalse(await self.gate.on_paused(a))
        self.assertFalse(await self.gate.on_paused(b))
        self.assertEqual((a.aborts, b.aborts), (1, 1))
        self.assertEqual((a.continues, b.continues), (0, 0))
        self.assertEqual(self.gov.completions, [])

    async def test_capacity_is_reserved_before_acquire(self):
        self.gov.pending = asyncio.Event()
        a = asyncio.create_task(self.ledger.acquire("a", "c1", "https://fixture.test/a", "get"))
        b = asyncio.create_task(self.ledger.acquire("b", "c1", "https://fixture.test/b", "get"))
        await asyncio.sleep(0)
        with self.assertRaises(PairingError) as err:
            await self.ledger.acquire("overflow", "c1", "https://fixture.test/c", "get")
        self.assertEqual(err.exception.code, "pairing_overflow")
        self.gov.pending.set()
        await asyncio.gather(a, b)
        self.assertEqual(len(self.gov.acquires), 2)

    async def test_cancel_during_acquire_settles_known_grant(self):
        self.gov.pending = asyncio.Event()
        task = asyncio.create_task(self.ledger.acquire("slow", "c1",
                                                       "https://fixture.test/a", "get"))
        await asyncio.sleep(0)
        await self.ledger.cancel("slow")
        self.gov.pending.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.gov.completions, [("p1", None,
                                                 "canceled_before_send")])

    async def test_complete_failure_keeps_permit_for_same_id_retry(self):
        await self.ledger.acquire("a", "c1", "https://fixture.test/a", "get")
        self.gov.fail_complete = True
        with self.assertRaises(RuntimeError):
            await self.ledger.settle("a", error="network_failed")
        self.assertEqual((await self.ledger.snapshot())["a"]["state"], "UNRESOLVED")
        self.gov.fail_complete = False
        await self.ledger.settle("a", error="network_failed")
        self.assertEqual(self.gov.completions[0][0], self.gov.completions[1][0])
        self.assertEqual(await self.ledger.snapshot(), {})

    async def test_lease_expiry_aborts_before_settlement(self):
        events = []
        clock = [100.0]
        ledger = PairingLedger(self.gov, clock=lambda: clock[0])
        await ledger.acquire("a", "c1", "https://fixture.test/a", "get")
        clock[0] += 30
        async def abort(key):
            events.append("abort")
        self.gov.complete = self._complete_record(events)
        self.assertEqual(await ledger.expire(abort), 1)
        self.assertEqual(events, ["abort", "complete"])

    @staticmethod
    def _complete_record(events):
        async def complete(grant, *, status=None, error=None):
            events.append("complete")
        return complete


class ProxyParserTests(unittest.TestCase):
    def test_basic_proxy_identity_not_origin_header(self):
        registry = SessionRegistry()
        creds = registry.create("ctx-1")
        encoded = base64.b64encode(f"{creds.username}:{creds.password}".encode()).decode()
        self.assertEqual(registry.verify("Basic " + encoded), "ctx-1")
        self.assertIsNone(registry.verify("Basic " + base64.b64encode(
            f"{creds.username}:wrong".encode()).decode()))
        registry.revoke(creds)
        self.assertIsNone(registry.verify("Basic " + encoded))

    def test_connect_and_strict_header(self):
        method, target, headers = _parse_header(
            b"CONNECT fixture.test:443 HTTP/1.1\r\nHost: fixture.test:443\r\n\r\n")
        self.assertEqual((method, target), ("CONNECT", "fixture.test:443"))
        self.assertEqual(_authority(target), ("fixture.test", 443))
        with self.assertRaises(ProxyRequestError):
            _parse_header(b"GET / HTTP/1.1\r\n Bad-Fold: x\r\n\r\n")


class _MemoryReader:
    def __init__(self, data=b""):
        self.data = data

    async def read(self, count):
        chunk, self.data = self.data[:count], self.data[count:]
        return chunk

    async def readexactly(self, count):
        chunk = await self.read(count)
        if len(chunk) != count:
            raise asyncio.IncompleteReadError(chunk, count)
        return chunk

    async def readuntil(self, delimiter):
        end = self.data.find(delimiter)
        if end < 0:
            raise asyncio.IncompleteReadError(self.data, len(self.data) + 1)
        end += len(delimiter)
        chunk, self.data = self.data[:end], self.data[end:]
        return chunk


class _MemoryWriter:
    def __init__(self):
        self.data = bytearray()

    def write(self, data):
        self.data.extend(data)

    async def drain(self):
        pass

    def write_eof(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass


class ProxyForwardingTests(unittest.IsolatedAsyncioTestCase):
    async def test_untagged_connect_is_rejected_before_upstream(self):
        logs = []
        proxy = AuthenticatedProxy(FakeGovernor(), SessionRegistry(),
                                   log=lambda event, **kw: logs.append(event))
        client = _MemoryWriter()
        async def unexpected_connection(host, port):
            self.fail("unauthenticated CONNECT reached the upstream")
        with patch("egressd_sidecar.proxy.asyncio.open_connection",
                   unexpected_connection):
            await proxy._handle(_MemoryReader(
                b"CONNECT fixture.test:443 HTTP/1.1\r\n"
                b"Host: fixture.test:443\r\n\r\n"), client)
        self.assertIn(b"407 Proxy Authentication Required", client.data)
        self.assertIn("ANOMALY untagged_connect", logs)

    async def test_http_origin_never_receives_proxy_credential(self):
        gov = FakeGovernor()
        proxy = AuthenticatedProxy(gov, SessionRegistry())
        client = _MemoryWriter()
        upstream = _MemoryWriter()
        async def connection(host, port):
            self.assertEqual((host, port), ("fixture.test", 80))
            return _MemoryReader(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK"), upstream
        headers = [("host", "fixture.test"),
                   ("proxy-authorization", "Basic SECRET"),
                   ("content-length", "3")]
        with patch("egressd_sidecar.proxy.asyncio.open_connection", connection):
            await proxy._http(_MemoryReader(b"abc"), client, "POST",
                              "http://fixture.test/p", headers, "ctx-1")
        self.assertIn(b"POST /p HTTP/1.1", upstream.data)
        self.assertTrue(upstream.data.endswith(b"abc"))
        self.assertNotIn(b"SECRET", upstream.data)
        self.assertIn(b"200 OK", client.data)

    async def test_connect_tunnels_opaque_bytes(self):
        gov = FakeGovernor()
        proxy = AuthenticatedProxy(gov, SessionRegistry())
        client = _MemoryWriter()
        upstream = _MemoryWriter()
        async def connection(host, port):
            return _MemoryReader(b"\x16\x03\x03TLS"), upstream
        with patch("egressd_sidecar.proxy.asyncio.open_connection", connection):
            await proxy._connect(_MemoryReader(b"\x16\x03\x03CLIENT"), client,
                                 "fixture.test", 443, "ctx-1")
        self.assertEqual(bytes(upstream.data), b"\x16\x03\x03CLIENT")
        self.assertTrue(bytes(client.data).startswith(b"HTTP/1.1 200"))
        self.assertTrue(bytes(client.data).endswith(b"\x16\x03\x03TLS"))


if __name__ == "__main__":
    unittest.main()
