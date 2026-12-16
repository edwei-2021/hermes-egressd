"""Governor：桶（bucket）速率治理＋熔斷（breaker）＋許可證（permit）生命週期。

設計要點
- 控制面與流量面分離：本模組只做「准不准、等多久」，不碰任何 HTTP。
- 政策檔是唯一參數來源，支援熱重載（mtime 偵測，非法政策保留舊版並記錄）。
- 錯誤分類正典（上層只認這四类）：
    RETRY_AFTER   → 暫時沒額度/沒槽位（result.deny.reason ∈ rate_exhausted/no_slot）
    BLOCKED       → 熔斷或預算用盡（result.deny.reason ∈ breaker_open/daily_budget）
    DENY_POLICY   → 協議層拒絕（未知桶、參數非法、政策非法）
    DATA_MISMATCH → 引詢不存在（unknown_permit 等）
- 熔斷狀態機（每桶）：CLOSED →(窗內 429 達 trip_count)→ OPEN →(protected=false 到
  open_until)→ HALF_OPEN(放行 1 張探測證) →(探測成功)→ CLOSED ／(再 429)→ OPEN(level+1)
  protected=true 的桶永不自動半開，必須人工 breaker_reset（fail-closed）。
- 許可證有租約（lease_s）：逾時未歸證＝違規（violations+1、稽核 lease_expired、槽位釋放）。
"""
from __future__ import annotations

import os
import random
import threading
import time
import uuid
from collections import deque

from . import __version__, INTERFACE_VERSION
from .policy import load as policy_load, PolicyError, canonical_sha256
from .gate import GateState, fx
from .statestore import (NullStore, StateError,          # noqa: F401 再匯出 StateError
                         EV_ACQ, EV_BRK, EV_CMP, EV_DEN, EV_LXP, EV_THR)


class RpcError(Exception):
    def __init__(self, cls: str, code: str, message: str):
        super().__init__(message)
        self.cls, self.code, self.message = cls, code, message

    def to_dict(self):
        return {"class": self.cls, "code": self.code, "message": self.message}


class BucketState:
    def __init__(self, name: str, cfg: dict):
        self.name = name
        self.cfg = cfg
        self.tokens = float(cfg["burst"])
        self.last_refill = time.monotonic()
        self.permits: dict[str, dict] = {}          # 生效中的證
        self.closed: deque = deque(maxlen=2000)      # 已結案 permit_id → 記錄（供 late 判定）
        self.active = 0                              # 佔用中的併發槽
        self.date = _today()
        self.daily_used = 0
        self.throttles: deque = deque()              # 最近 429 時刻（window 內計數）
        self.level = 0                               # 熔斷層級（0=未熔斷）
        self.open_until: float | None = None         # 熔斷開啟至（monotonic）
        self.opened_at_wall: float | None = None
        self.probe_outstanding = False
        self.active_probe_id: str | None = None   # 唯一有效探測證（H0-01）
        self.give_up = False                      # 冷卻到 max_s 頂＝停探測等人工（H1-02）
        self.violations = 0
        self.counters = {"acquired": 0, "denied": 0, "throttle": 0,
                         "completed": 0, "errors": 0}

    def lease_s(self, default_lease: float) -> float:
        return float(self.cfg.get("lease_s", default_lease))


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _seconds_to_midnight() -> float:
    now = time.localtime()
    return max(1.0, 86400 - (now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec))


class Governor:
    def __init__(self, policy_path: str, audit, seed=None, lease_override=None,
                 store=None):
        self.policy_path = policy_path
        self.audit = audit
        self.rng = random.Random(seed)
        self.lease_override = lease_override
        self._lock = threading.Lock()
        self._mtime = 0
        self.policy, self.policy_hash = self._load(strict=True)
        self.state: dict[str, BucketState] = {}
        self._build_states()
        # H1-05：全域出口閘（l0.2）。RESTORED/啟用在 store.load 內的開機矩陣決定
        self.gate = GateState()
        # H0-02：決策即落盤。未給 state-dir → NullStore（行為同 v0.2）
        self.store = store or NullStore()
        self.policy_sha256 = canonical_sha256(self.policy)
        if (self.policy.get("egress_gate") is not None
                and isinstance(self.store, NullStore)):
            raise StateError(
                "corrupt", "啟用出口閘未設定 state-dir：決策狀態無法持久，拒絕啟動")
        self.store.load(self)
        self.started_at = time.time()
        audit.emit("daemon_start", version=__version__, policy_hash=self.policy_hash)
        self._reaper_stop = threading.Event()
        self._reaper = threading.Thread(target=self._reaper_loop, daemon=True)
        self._reaper.start()

    # ---------- 政策 ----------
    def _load(self, strict=True):
        try:
            pol, sha = policy_load(self.policy_path)
        except (PolicyError, OSError, Exception) as e:  # 啟動時 strict 向上抛
            if strict:
                raise
            self.audit.emit("policy_reload_failed", detail=str(e))
            return None, None
        if self.lease_override:
            pol["lease_s"] = float(self.lease_override)
        return pol, sha

    def _build_states(self):
        for name, cfg in self.policy["buckets"].items():
            if name not in self.state:
                self.state[name] = BucketState(name, cfg)
            else:
                self.state[name].cfg = cfg
        self.policy_sha256 = canonical_sha256(self.policy)

    def _install_effective_policy(self, pol: dict):
        """GEP 重放/reload 一律完整套用記錄的 effective 政策（提案 §8：
        只比哈希不足以重建；退役世代重建＝第 5 步）。"""
        self.policy = pol
        self._build_states()

    def default_lease(self) -> float:
        return float(self.policy["lease_s"])

    def reload_if_changed(self, force_audit=False):
        try:
            m = os.stat(self.policy_path).st_mtime_ns
        except OSError:
            return
        if m == self._mtime and not force_audit:
            return
        with self._lock:
            if m == self._mtime:
                return
            pol, sha = self._load(strict=False)
            if pol is None:
                self._mtime = m  # 壞檔也記 mtime，避免每次操作重試刷日誌
                return
            self.policy, self.policy_hash, self._mtime = pol, sha, m
            self._build_states()
            self.audit.emit("policy_reload", policy_hash=sha)

    # ---------- 週期回收 ----------
    def _reaper_loop(self):
        while not self._reaper_stop.wait(1.0):
            with self._lock:
                self._reap_all()
                self.store.compact_check(self)   # H0-02：壓實閘門（設計稿閾值）

    def _reap_all(self):
        now = time.monotonic()
        for b in self.state.values():
            expired = [pid for pid, p in b.permits.items() if p["_deadline"] <= now]
            for pid in expired:
                p = b.permits.pop(pid)
                b.active -= 1
                b.violations += 1
                b.closed.appendleft({"permit_id": pid, "bucket": b.name,
                                     "probe": p["probe"], "reaped": True,
                                     "settled": False,
                                     "trace_id": p.get("trace_id")})
                if p["probe"]:
                    b.probe_outstanding = False
                    b.active_probe_id = None
                self.audit.emit("lease_expired", bucket=b.name, permit_id=pid,
                                trace_id=p.get("trace_id"))
                self.store.append(EV_LXP, b=b.name, id=pid, pr=bool(p["probe"]))

    # ---------- 核心：acquire ----------
    def acquire(self, bucket: str, op: str, timeout_s: float = 0.0,
                trace_id: str | None = None) -> dict:
        if not isinstance(bucket, str):
            raise RpcError("DENY_POLICY", "bad_params", "bucket 需為字串")
        if op is not None and not isinstance(op, str):
            raise RpcError("DENY_POLICY", "bad_params", "op 需為字串或 None")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s < 0 or timeout_s > 3600:
            raise RpcError("DENY_POLICY", "bad_params", "timeout_s 需為 0~3600 的數字")
        if trace_id is not None and not isinstance(trace_id, str):
            raise RpcError("DENY_POLICY", "bad_params", "trace_id 需為字串或 None")
        self.reload_if_changed()
        deadline = time.monotonic() + timeout_s
        waited0 = time.monotonic()
        while True:
            with self._lock:
                b = self.state.get(bucket)
                if b is None:
                    raise RpcError("DENY_POLICY", "unknown_bucket",
                                   f"未註冊的桶 {bucket!r}")
                self._reap_all()
                self._rollover(b)
                deny = self._prechecks(b)
                if deny:
                    return self._deny(b, deny, waited0)
                d = self._try_issue(b, op, trace_id)
                if d.get("permit"):
                    # 回給呼叫端的副本：內部欄 _deadline 不外洩，也不准動到庫存本體
                    d = {"permit": {k: v for k, v in d["permit"].items()
                                    if not k.startswith("_")}}
                    self.audit.emit("acquire_ok", bucket=b.name, op=op,
                                    trace_id=trace_id, permit_id=d["permit"]["permit_id"],
                                    probe=d["permit"]["probe"],
                                    waited_s=round(time.monotonic() - waited0, 3))
                    return d
                reason, retry_after = d["wait"]
            if time.monotonic() >= deadline:
                with self._lock:
                    return self._deny(self.state[bucket], (reason, retry_after), waited0)
            time.sleep(0.02)

    def _rollover(self, b: BucketState):
        today = _today()
        if b.date != today:
            b.date = today
            b.daily_used = 0

    def _prechecks(self, b: BucketState):
        """回傳 (reason, retry_after_s) 表拒絕；None 表可繼續。"""
        now = time.monotonic()
        if b.open_until is not None:
            if b.cfg["protected"] or b.give_up:
                # fail-closed／到頂：一律無倒數，等人工 breaker_reset（H1-02）
                return ("breaker_open", -1.0)
            if now < b.open_until:
                return ("breaker_open", round(b.open_until - now, 3))
            if b.probe_outstanding:
                return ("breaker_open", 0.5)   # 探測證在途，其餘一律候診
        if b.cfg.get("daily") and b.daily_used >= b.cfg["daily"]:
            return ("daily_budget", _seconds_to_midnight())
        return None

    def _try_issue(self, b: BucketState, op: str, trace_id) -> dict:
        now = time.monotonic()
        # H1-05 拒證分階段：全局令牌在桶令牌/探測名額之前（SPEC §6.7.3）。
        # 全局無水時不設探測旗、不扣桶令牌——探測名額不白耗。
        if self.gate.enabled and not self.gate.can_grant(now):
            return {"wait": ("global_rate_exhausted",
                             max(0.05, round(self.gate.seconds_to_next(now), 3)))}
        half_open_probe = (b.open_until is not None and now >= b.open_until
                           and not b.cfg["protected"] and not b.give_up)
        if half_open_probe:
            b.probe_outstanding = True
            b.opened_at_wall = b.opened_at_wall  # 保留
            self.audit.emit("breaker_half_open", bucket=b.name)
            permit = self._issue(b, op, trace_id, probe=True, use_token=False)
            b.active_probe_id = permit["permit_id"]
            self.store.append(EV_BRK, b=b.name, ev="halfopen",
                              ap=permit["permit_id"])
            return {"permit": permit}
        rate = b.cfg["rate_per_min"] / 60.0
        b.tokens = min(float(b.cfg["burst"]), b.tokens + (now - b.last_refill) * rate)
        b.last_refill = now
        if b.tokens < 1.0:
            return {"wait": ("rate_exhausted", round((1.0 - b.tokens) / rate, 3))}
        if b.active >= int(b.cfg["concurrency"]):
            earliest = min((p["_deadline"] for p in b.permits.values()), default=now)
            return {"wait": ("no_slot", round(max(0.05, earliest - now), 3))}
        b.tokens -= 1.0
        return {"permit": self._issue(b, op, trace_id, probe=False)}

    def _issue(self, b: BucketState, op, trace_id, probe: bool, use_token=True) -> dict:
        pid = uuid.uuid4().hex
        lease = b.lease_s(self.default_lease())
        now_wall = time.time()
        permit = {"permit_id": pid, "bucket": b.name, "op": op,
                  "trace_id": trace_id, "issued_at": round(now_wall, 3),
                  "expires_at": round(now_wall + lease, 3),
                  "lease_s": lease, "probe": probe,
                  "_deadline": time.monotonic() + lease}
        b.permits[pid] = permit
        b.active += 1
        b.daily_used += 1
        b.counters["acquired"] += 1
        # H1-05：每張已提交證恰扣全局一次（含探測證）。同鎖窗內已先行
        # can_grant 檢查；失敗＝不變式被破壞，fail closed。
        gate_fields: dict = {}
        if self.gate.enabled:
            if not self.gate.try_debit(now=time.monotonic()):
                raise StateError("corrupt", "全域閘扣帳不一致（不變式破坏）")
            gate_fields = {"e": self.gate.epoch, "g": fx(self.gate.tokens)}
        # H0-02：領證即落盤（tk＝當下桶水位＋換算 wall 的補充基準）
        self.store.append(EV_ACQ, b=b.name, id=pid, p=probe,
                          exp=permit["expires_at"],
                          tk=[round(b.tokens, 6),
                              round(time.time() - (time.monotonic()
                                                   - b.last_refill), 3)],
                          **gate_fields)
        return permit

    def _deny(self, b: BucketState, deny, waited0) -> dict:
        reason, retry_after = deny
        b.counters["denied"] += 1
        if reason == "global_rate_exhausted" and self.gate.enabled:
            self.gate.denied += 1     # gate_state.denied：只計全局水拒證
        out = {"deny": {"reason": reason,
                        "retry_after_s": (None if retry_after < 0 else round(retry_after, 3)),
                        "protected": bool(b.cfg["protected"]),
                        "waited_s": round(time.monotonic() - waited0, 3)}}
        self.audit.emit("acquire_deny", bucket=b.name, reason=reason,
                        retry_after_s=out["deny"]["retry_after_s"])
        self.store.append(EV_DEN, b=b.name)
        return out

    # ---------- 核心：complete ----------
    def complete(self, permit_id: str, outcome: dict | None = None,
                 error: str | None = None) -> dict:
        if not isinstance(permit_id, str):
            raise RpcError("DENY_POLICY", "bad_params", "permit_id 需為字串")
        if error is not None and not isinstance(error, str):
            raise RpcError("DENY_POLICY", "bad_params", "error 需為字串或 None")
        hs = None
        if outcome is not None:
            if not isinstance(outcome, dict):
                raise RpcError("DATA_MISMATCH", "bad_params", "outcome 需為映射")
            if "http_status" not in outcome:
                raise RpcError("DATA_MISMATCH", "bad_params", "outcome 必填 http_status")
            if isinstance(outcome["http_status"], bool) or not isinstance(outcome["http_status"], int):
                raise RpcError("DATA_MISMATCH", "bad_params", "http_status 需為整數")
            hs = outcome["http_status"]
        if outcome is None and error is None:
            raise RpcError("DATA_MISMATCH", "bad_params", "outcome 與 error 至少給一個")
        self.reload_if_changed()
        with self._lock:
            self._reap_all()
            b = None
            for bb in self.state.values():
                if permit_id in bb.permits:
                    b, from_permits = bb, True
                    break
                rec = next((r for r in bb.closed if r["permit_id"] == permit_id), None)
                if rec:
                    b, from_permits = bb, False
                    break
            else:
                raise RpcError("DATA_MISMATCH", "unknown_permit",
                               f"permit {permit_id!r} 不存在")
            if from_permits:
                rec = b.permits.pop(permit_id)
                b.active -= 1
                late = False
            else:
                late = True
                if rec.get("settled"):   # 重複歸證：不再重複計入熔斷/槽位
                    self.audit.emit("complete", bucket=b.name, permit_id=permit_id,
                                    duplicate=True)
                    self.store.append(EV_CMP, b=b.name, id=permit_id, dup=1)
                    return {"ok": True, "late": True, "duplicate": True}
            rec = dict(rec, settled=True)
            probe = rec.get("probe", False)
            b.closed.appendleft(rec)
            b.counters["completed"] += 1
            if probe and permit_id != b.active_probe_id:
                # 過期世代的探測結果：只留稽核，絕不动当前熔斷（H0-01）
                if error is not None:
                    b.counters["errors"] += 1
                elif hs == 429:
                    b.counters["throttle"] += 1
                elif hs is not None and hs >= 500:
                    b.counters["errors"] += 1
                self.audit.emit("probe_stale", bucket=b.name, permit_id=permit_id,
                                http_status=hs, error=error, late=late or None)
                self.store.append(EV_CMP, b=b.name, id=permit_id, h=hs, e=error)
                return {"ok": True, "late": late, "probe_stale": True}
            if error is not None:
                b.counters["errors"] += 1
                if probe:
                    self._close_breaker(b, via="probe_error")
            elif hs == 429:
                self._on_throttle(b, probe)
            elif hs >= 500:
                b.counters["errors"] += 1
                if probe:
                    self._close_breaker(b, via="probe_5xx")
            else:
                if probe:
                    self._close_breaker(b, via="probe_ok")
            self.audit.emit("complete", bucket=b.name, permit_id=permit_id,
                            http_status=hs, error=error, late=late or None,
                            latency_ms=(outcome or {}).get("latency_ms"),
                            bytes=(outcome or {}).get("bytes"),
                            trace_id=rec.get("trace_id"))
            self.store.append(EV_CMP, b=b.name, id=permit_id, h=hs, e=error)
            return {"ok": True, "late": late}

    def _on_throttle(self, b: BucketState, probe: bool):
        now = time.monotonic()
        b.counters["throttle"] += 1
        w = b.cfg["breaker"]["window_s"]
        b.throttles.append(now)
        self.store.append(EV_THR, b=b.name)
        while b.throttles and b.throttles[0] < now - w:
            b.throttles.popleft()
        if probe:
            self._open_breaker(b, reason="probe_429")
            return
        if b.open_until is None and len(b.throttles) >= int(b.cfg["breaker"]["trip_count"]):
            self._open_breaker(b, reason="trip")

    def _open_breaker(self, b: BucketState, reason: str):
        br = b.cfg["breaker"]
        b.level += 1
        raw = float(br["base_s"]) * (2 ** (b.level - 1))
        if raw >= float(br["max_s"]):
            b.give_up = True      # 冷卻到頂：之後停自動探測，只准人工 reset（H1-02）
        cooldown = min(raw * (1.0 + self.rng.uniform(0.0, float(br["jitter"]))),
                       float(br["max_s"]))    # jitter 後仍不得超過 max_s
        b.open_until = time.monotonic() + cooldown
        b.opened_at_wall = time.time()
        b.probe_outstanding = False
        b.active_probe_id = None
        b.throttles.clear()
        self.audit.emit("breaker_open", bucket=b.name, level=b.level,
                        cooldown_s=round(cooldown, 3), reason=reason,
                        give_up=b.give_up)
        self.store.append(EV_BRK, b=b.name, ev="open", lvl=b.level,
                          until_w=round(time.time() + cooldown, 3),
                          gu=b.give_up, reason=reason)

    def _close_breaker(self, b: BucketState, via: str):
        if b.open_until is not None:
            self.audit.emit("breaker_close", bucket=b.name, via=via, level=b.level)
        b.open_until = None
        b.level = 0
        b.probe_outstanding = False
        b.active_probe_id = None
        b.give_up = False
        b.throttles.clear()
        self.store.append(EV_BRK, b=b.name, ev="close", via=via)

    # ---------- 查詢與管理 ----------
    def state_snapshot(self, bucket: str | None = None) -> dict:
        self.reload_if_changed()
        with self._lock:
            self._reap_all()
            names = list(self.state) if bucket is None else None
            if bucket is not None:
                if bucket not in self.state:
                    raise RpcError("DENY_POLICY", "unknown_bucket", f"未註冊的桶 {bucket!r}")
                names = [bucket]
            now = time.monotonic()
            out = {}
            for n in names:
                b = self.state[n]
                out[n] = {
                    "policy": b.cfg,
                    "breaker": {"open": b.open_until is not None and now < (b.open_until or 0),
                                "level": b.level,
                                "open_until_in_s": (round(b.open_until - now, 3)
                                                    if b.open_until and b.open_until > now else None),
                                "protected": b.cfg["protected"],
                                "probe_outstanding": b.probe_outstanding,
                                "give_up": b.give_up},
                    "daily": {"used": b.daily_used, "limit": b.cfg.get("daily"), "date": b.date},
                    "concurrency": {"in_use": b.active, "limit": int(b.cfg["concurrency"])},
                    "tokens": round(b.tokens, 3),
                    "violations": b.violations,
                    "counters": dict(b.counters),
                    "outstanding": sorted(b.permits),
                }
            return out if bucket is None else out[bucket]

    def breaker_reset(self, bucket: str, reason: str) -> dict:
        if not isinstance(bucket, str) or bucket not in self.state:
            raise RpcError("DENY_POLICY", "unknown_bucket", f"未註冊的桶 {bucket!r}")
        if not isinstance(reason, str) or not reason.strip():
            raise RpcError("DENY_POLICY", "bad_params", "breaker_reset 必附非空 reason（人工核准留痕）")
        with self._lock:
            b = self.state[bucket]
            was = {"level": b.level, "open_until": b.open_until is not None}
            self._close_breaker(b, via="manual_reset")
            self.audit.emit("breaker_reset", bucket=bucket, reason=reason, was=was)
            return {"ok": True, "was": was}

    def domains_map(self) -> dict:
        """資料面专用的唯讀域名冊（客戶端逐跳定桶用，不回其他政策內容）。"""
        self.reload_if_changed()
        with self._lock:
            return {"domains": dict(self.policy.get("domains", {}))}

    def policy_get(self) -> dict:
        self.reload_if_changed()
        with self._lock:
            return {"version": 1, "path": self.policy_path,
                    "interface_version": INTERFACE_VERSION,
                    "hash": self.policy_hash, "policy": self.policy}

    def health(self) -> dict:
        return {"status": "ok", "version": __version__,
                "interface_version": INTERFACE_VERSION,
                "uptime_s": round(time.time() - self.started_at, 1),
                "buckets": sorted(self.state), "policy_hash": self.policy_hash}

    def shutdown(self):
        self._reaper_stop.set()
        # H0-02：優雅關機＝落完整快照＋截日誌 → 重啟零重放
        try:
            with self._lock:
                self.store.final_snapshot(self)
        except StateError as e:
            self.audit.emit("state_snapshot_failed", code=e.code,
                            detail=e.message)
        self.audit.emit("shutdown")
