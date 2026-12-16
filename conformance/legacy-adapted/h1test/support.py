"""Adapters for the existing Governor API and the newline-delimited UDS RPC.

Only this file knows the current Hermes process/API layout. If Hermes changes
the internal constructor while preserving the external contract, update the
adapter here. The independent oracle and its self-tests must remain unchanged.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time as real_time

import yaml


def policy(gate_rate: float = 120, gate_burst: float = 5,
           weights: tuple[int, int] = (1, 1)) -> dict:
    """Build a local-only policy with two unconstrained child buckets.

    The high local limits isolate the parent gate in global tests. Individual
    tests replace these values to check local/global composition.
    """
    return {
        "version": 1,
        "lease_s": 10,
        "breaker": {"window_s": 60, "trip_count": 100,
                    "base_s": 2, "max_s": 8, "jitter": 0},
        "egress_gate": {"rate_per_min": gate_rate, "burst": gate_burst},
        "buckets": {
            "a": {"rate_per_min": 60000, "burst": 100,
                  "concurrency": 32, "daily": 1000,
                  "gate_weight": weights[0]},
            "b": {"rate_per_min": 60000, "burst": 100,
                  "concurrency": 32, "daily": 1000,
                  "gate_weight": weights[1]},
        },
        "domains": {},
    }


class MemoryAudit:
    def __init__(self):
        self.records: list[tuple[str, dict]] = []

    def emit(self, event: str, **fields) -> None:
        self.records.append((event, fields))


class FakeClock:
    """Virtual monotonic time for exact credit-boundary tests.

    The wall time starts at local noon to avoid accidental daily rollover.
    Only the core module is patched; the persistent store is intentionally
    disabled in these tests. No production source file is edited.
    """
    def __init__(self):
        self.now = 1000.0
        self.wall_base = real_time.mktime((2025, 1, 15, 12, 0, 0, 0, 0, -1))

    def monotonic(self):
        return self.now

    def monotonic_ns(self):
        return int(self.now * 1_000_000_000)

    def time(self):
        return self.wall_base + self.now - 1000.0

    def strftime(self, fmt):
        return real_time.strftime(fmt, real_time.localtime(self.time()))

    def localtime(self):
        return real_time.localtime(self.time())

    def sleep(self, seconds):
        self.advance(seconds)

    def advance(self, seconds):
        if seconds < 0:
            raise ValueError("virtual clock cannot move backward")
        self.now += seconds


class DirectGovernor:
    """Context manager for pure admission tests; no server/socket is needed."""
    def __init__(self, configuration: dict):
        self.temp = tempfile.TemporaryDirectory(prefix="h1-gate-model-")
        self.path = Path(self.temp.name) / "policy.yaml"
        self.path.write_text(yaml.safe_dump(configuration), encoding="utf-8")
        self.clock = FakeClock()
        self.audit = MemoryAudit()
        self.core = None
        self.old_time = None
        self.gov = None

    def __enter__(self):
        import egressd.core as core  # delayed until runner adds the repo path
        self.core = core
        self.old_time = core.time
        core.time = self.clock
        try:
            # 【本檔為 adapted 版唯一改動】對接 l0.2 新構造器：啟用
            # egress_gate 必須提供 state-dir（決策狀態可持久才准啟動，
            # SPEC v0.4  Validator 行為）。僅補接線，不改任何斷言／
            # oracle。原始包完好置於 ../hermes-h1-05-consolidated-testkit/。
            from egressd.statestore import StateStore
            store = StateStore(str(Path(self.temp.name) / "state"),
                               self.audit)
            self.gov = core.Governor(str(self.path), self.audit,
                                     seed=20261216, store=store)
        except BaseException:
            core.time = self.old_time
            self.temp.cleanup()
            raise
        return self

    def __exit__(self, *_exc):
        if self.gov is not None:
            self.gov._reaper_stop.set()
            self.gov._reaper.join(timeout=2)
            self.gov.store.close()
        self.core.time = self.old_time
        self.temp.cleanup()

    def request(self, bucket: str):
        result = self.gov.acquire(bucket, "h1-model", timeout_s=0)
        if "permit" in result:
            # Completing releases the child concurrency slot. Tokens remain
            # spent, so the next request tests refill rather than slot waits.
            self.gov.complete(result["permit"]["permit_id"],
                              {"http_status": 200})
        return result


class Daemon:
    """One real daemon with a private policy, state directory and UDS pair."""
    def __init__(self, root: Path, configuration: dict, *, rewrite=True,
                 extra_env: dict[str, str] | None = None):
        self.root = root
        self.sock = str(root / "egressd.sock")
        self.admin = self.sock + ".admin"
        self.audit_file = root / "audit.jsonl"
        self.policy_file = root / "policy.yaml"
        if rewrite:
            self.policy_file.write_text(yaml.safe_dump(configuration), encoding="utf-8")
        repo = os.environ["HERMES_REPO"]
        env = dict(os.environ, PYTHONPATH=repo + os.pathsep + os.environ.get("PYTHONPATH", ""))
        # Fault injection and per-test process settings are confined to this
        # daemon subprocess; they never patch source in the target checkout.
        if extra_env:
            env.update(extra_env)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "egressd", "--socket", self.sock,
             "--policy", str(self.policy_file), "--audit", str(self.audit_file),
             "--state-dir", str(root / "state"), "--seed", "20261216"],
            cwd=repo, env=env, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True)
        for _ in range(160):
            if self.proc.poll() is not None:
                code, error = self.proc.returncode, self.proc.stderr.read()
                self.close()
                raise AssertionError(f"daemon exited {code}: {error}")
            if os.path.exists(self.sock):
                try:
                    self.result("health")
                    break
                except (OSError, ValueError, KeyError):
                    pass
            real_time.sleep(0.05)
        else:
            self.close()
            raise AssertionError("daemon not ready within 8 seconds")

    def rpc(self, method: str, params: dict | None = None, *, admin=False,
            socket_timeout=10.0) -> dict:
        """One request per connection; each waiter occupies a real server handler."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(socket_timeout)
            client.connect(self.admin if admin else self.sock)
            client.sendall((json.dumps({"id": 1, "method": method,
                                        "params": params or {}}) + "\n").encode())
            data = bytearray()
            while not data.endswith(b"\n"):
                chunk = client.recv(65536)
                if not chunk:
                    raise AssertionError(f"connection closed during {method}")
                data.extend(chunk)
        return json.loads(data)

    def result(self, method: str, params: dict | None = None, *, admin=False):
        response = self.rpc(method, params, admin=admin)
        if "result" not in response:
            raise AssertionError(f"{method}: {response}")
        return response["result"]

    def acquire(self, bucket: str, timeout_s=0, trace_id=None):
        return self.result("acquire", {"bucket": bucket, "op": "h1-contract",
                                       "timeout_s": timeout_s,
                                       "trace_id": trace_id})

    def complete(self, permit_id: str):
        return self.result("complete", {"permit_id": permit_id,
                                        "outcome": {"http_status": 200}})

    def audit(self):
        if not self.audit_file.exists():
            return []
        return [json.loads(line) for line in self.audit_file.read_text().splitlines()
                if line.strip()]

    def kill9(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)

    def close(self):
        if self.proc.poll() is None:
            try:
                self.result("shutdown", admin=True)
                self.proc.wait(timeout=5)
            except (OSError, ValueError, KeyError, AssertionError,
                    subprocess.TimeoutExpired):
                self.kill9()
        self.proc.stderr.close()
