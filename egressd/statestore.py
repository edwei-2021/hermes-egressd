"""H0-02：治理狀態持久化 —— 只追加日誌（journal）＋原子快照＋單寫鎖。

正典：docs/DESIGN-state-persistence.md（Ed 准，A 案）：
- 熔斷轉換＝生死事件：寫入後 os.fsync()；
- 高頻事件（acquire/complete/deny/throttle）：write()＋flush()（進核心
  頁快取，擋得住 kill -9；整機斷電可能少最後幾十筆——代價已在設計稿拍定）。

重放模型：日誌是唯一真相，記憶體態只是它的快取。重啟＝載入快照＋重放
快照之後的日誌事件（seq 過濾，杜絕雙計）。時間基底轉換：runtime 用
monotonic，落盤一律 wall clock；重載時以 (wall_now - t_rec) 換算回
monotonic 偏移。

fail-closed（對齊第 1 層「寧可停工、不可無治理」）：
- 同 state-dir 第二個 daemon → StateError("locked")（上層 exit 3）；
- 快照/日誌 schema 不符、日誌中間損壞 → StateError("corrupt")（exit 3）；
- 只有末行被截斷（寫到一半、無換行）→ 丟末行续启 ＋ journal_tail_dropped 稽核。

壓實閾值（可推導）：快照後只重放增量，預算重放 ≤1 秒 ≈ 5 萬行；
距上次快照 >900 秒也壓實（縮短崩潰窗口）。
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from collections import deque

STATE_VERSION = "l0.1"

# 事件型別（單字元，省體積）
EV_ACQ, EV_DEN, EV_CMP, EV_THR, EV_BRK, EV_LXP = "a", "d", "c", "t", "B", "x"

FSYNC_KINDS = {EV_BRK}
COMPACT_LINES = 50_000
COMPACT_SECS = 900.0
COMPACT_CHECK_EVERY = 256


class StateError(Exception):
    """持久化層致命錯誤：code ∈ {locked, corrupt, io}。上層 exit 3。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class NullStore:
    """未啟用持久化時的全域 no-op（行為與 H0-02 之前的 main 完全一致）。"""

    def append(self, kind, **fields):
        pass

    def load(self, gov):
        pass

    def compact_check(self, gov):
        pass

    def final_snapshot(self, gov):
        pass

    def close(self):
        pass


class StateStore:
    """journal＋snapshot 的單一寫入者。所有呼叫都在 Governor._lock 內。"""

    def __init__(self, dir_path: str, audit):
        self.dir = dir_path
        self.audit = audit
        try:
            os.makedirs(dir_path, exist_ok=True)
        except OSError as e:
            raise StateError("io", f"建立 state-dir 失敗：{e}")
        # 單寫鎖：fd 存活整個行程生命週期
        self._lockf = open(os.path.join(dir_path, "state.lock"), "a+")
        try:
            fcntl.flock(self._lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise StateError(
                "locked", f"state-dir 已被另一個 egressd 佔用：{dir_path}")
        self.jpath = os.path.join(dir_path, "journal.jsonl")
        self._j = None
        self.seq = 0            # 最後一個已寫入事件序號
        self.snap_seq = 0       # 快照已涵蓋到的序號
        self.lines = 0          # 快照後的日誌行數
        self.last_snap = time.time()
        self._fsync_b = 0       # 熔斷事件 fsync 計數（除錯用）

    # ---------------- 寫入路徑 ----------------
    def _journal(self):
        if self._j is None:
            self._j = open(self.jpath, "a", encoding="utf-8")
        return self._j

    def append(self, kind, **fields):
        self.seq += 1
        rec = {"s": self.seq, "t": kind, "w": round(time.time(), 3)}
        rec.update(fields)
        j = self._journal()
        j.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        j.flush()                       # 進核心頁快取：擋得住 kill -9
        if kind in FSYNC_KINDS:
            os.fsync(j.fileno())        # 熔斷轉換：代價可接受（設計稿 §5）
            self._fsync_b += 1
        self.lines += 1

    def compact_check(self, gov):
        if self.lines and (
                self.lines > COMPACT_LINES
                or time.time() - self.last_snap > COMPACT_SECS):
            self.write_snapshot(gov, truncate_journal=True)

    def final_snapshot(self, gov):
        """優雅關機：落完整快照＋截日誌 → 重啟零重放（設計稿 §4）。"""
        self.write_snapshot(gov, truncate_journal=True)

    # ---------------- 快照 ----------------
    def _serialize(self, gov):
        mono, wall = time.monotonic(), time.time()
        buckets = {}
        for name, b in gov.state.items():
            buckets[name] = {
                "tokens": b.tokens,
                "refill_w": wall - (mono - b.last_refill),
                "date": b.date, "daily_used": b.daily_used,
                "level": b.level,
                "until_w": None if b.open_until is None
                          else wall - (mono - b.open_until),
                "opened_at_w": b.opened_at_wall,
                "probe_out": b.probe_outstanding, "active_probe": b.active_probe_id,
                "give_up": b.give_up, "violations": b.violations,
                "counters": dict(b.counters),
                "throttles_w": [wall - (mono - t) for t in b.throttles],
                "permits": {pid: {"probe": p.get("probe"),
                                  "exp_w": p["expires_at"],
                                  "trace_id": p.get("trace_id"),
                                  "op": p.get("op")}
                            for pid, p in b.permits.items()},
                "closed": [dict(r) for r in b.closed],
            }
        return {"state_version": STATE_VERSION, "ts_w": round(wall, 3),
                "seq_applied": self.seq, "buckets": buckets}

    def write_snapshot(self, gov, truncate_journal: bool):
        snap_path = os.path.join(self.dir, "state.json")
        tmp = snap_path + ".new"
        payload = json.dumps(self._serialize(gov), ensure_ascii=False)
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, snap_path)          # 原子換檔
            if truncate_journal:
                if self._j is not None:
                    self._j.close()
                    self._j = None
                open(self.jpath, "w").close()   # 截日誌（seq 過濾已防雙計）
                self.lines = 0
                self.snap_seq = self.seq
                self.last_snap = time.time()
        except OSError as e:
            raise StateError("io", f"快照寫入失敗：{e}")
        self.audit.emit("state_snapshot_written",
                        seq=self.seq, truncated=bool(truncate_journal))

    # ---------------- 載入路徑 ----------------
    def load(self, gov):
        snap = self._load_snapshot()
        base_seq = 0
        if snap is not None:
            base_seq = int(snap.get("seq_applied", 0))
            self._apply_snapshot(gov, snap)
        events, tail_dropped = self._read_journal()
        applied = 0
        for ev in events:
            if ev["s"] <= base_seq:
                continue                        # 快照已涵蓋：跳過防雙計
            self._apply_event(gov, ev)
            applied += 1
        self.seq = max(self.seq, base_seq,
                       events[-1]["s"] if events else 0)
        self.snap_seq = base_seq
        self.lines = applied
        if tail_dropped:
            self.audit.emit("journal_tail_dropped", dropped=tail_dropped)
        self.audit.emit("state_replay", snapshot=snap is not None,
                        lines=applied, seq=self.seq)
        # 跨日重放收尾：換日則歸零 daily（當日續算是設計要求）
        for b in gov.state.values():
            gov._rollover(b)

    def _load_snapshot(self):
        path = os.path.join(self.dir, "state.json")
        if not os.path.exists(path):
            return None
        try:
            with open(path, encoding="utf-8") as f:
                snap = json.load(f)
        except (OSError, ValueError) as e:
            raise StateError("corrupt", f"快照損壞（fail-closed 拒啟）：{e}")
        if snap.get("state_version") != STATE_VERSION:
            raise StateError(
                "corrupt",
                f"快照 state_version={snap.get('state_version')!r} ≠ "
                f"{STATE_VERSION!r}（schema 變更須經顯式遷移）")
        return snap

    def _read_journal(self):
        """回（事件列表, 丟棄的末行字數）。中損=corrupt；末行截斷=丟棄。"""
        if not os.path.exists(self.jpath):
            return [], 0
        with open(self.jpath, "rb") as f:
            data = f.read()
        if not data:
            return [], 0
        partial = b""
        if not data.endswith(b"\n"):
            idx = data.rfind(b"\n")
            partial = data[idx + 1:]
            data = data[:idx + 1]
        out = []
        for ln, raw in enumerate(data.split(b"\n")):
            if not raw.strip():
                continue
            try:
                ev = json.loads(raw.decode("utf-8"))
                assert isinstance(ev, dict) and "s" in ev and "t" in ev
            except Exception as e:
                raise StateError(
                    "corrupt",
                    f"日誌第 {ln + 1} 行損壞（fail-closed 拒啟）：{e}")
            out.append(ev)
        return out, (len(partial) if partial.strip() else 0)

    # ---------------- 事件重放 ----------------
    def _apply_snapshot(self, gov, snap):
        mono, wall = time.monotonic(), time.time()
        def w2m(t_w):
            return None if t_w is None else mono - (wall - float(t_w))
        for name, s in snap["buckets"].items():
            b = gov.state.get(name)          # 政策已刪的桶：忽略
            if b is None:
                continue
            b.tokens = float(s["tokens"])
            b.last_refill = w2m(s["refill_w"])
            b.date = s["date"]
            b.daily_used = int(s["daily_used"])
            b.level = int(s["level"])
            b.open_until = w2m(s["until_w"])
            b.opened_at_wall = s.get("opened_at_w")
            b.probe_outstanding = bool(s["probe_out"])
            b.active_probe_id = s["active_probe"]
            b.give_up = bool(s["give_up"])
            b.violations = int(s["violations"])
            b.counters.update(s["counters"])
            b.throttles = deque(
                (t for t in (w2m(x) for x in s["throttles_w"]) if t is not None),
                maxlen=1024)
            b.permits = {}
            lease = b.lease_s(gov.default_lease())
            for pid, p in s["permits"].items():
                b.permits[pid] = {
                    "permit_id": pid, "bucket": name, "op": p.get("op", "?"),
                    "trace_id": p.get("trace_id"), "issued_at": wall,
                    "expires_at": float(p["exp_w"]),
                    "lease_s": lease, "probe": p.get("probe"),
                    "_deadline": mono + max(0.0, float(p["exp_w"]) - wall)}
            b.active = len(b.permits)
            b.closed = deque((dict(r) for r in s["closed"]), maxlen=2000)

    def _apply_event(self, gov, ev):
        mono, wall = time.monotonic(), time.time()
        t = ev["t"]
        b = gov.state.get(ev["b"])
        if b is None:
            return
        if t == EV_ACQ:
            pid = ev["id"]
            b.permits[pid] = {
                "permit_id": pid, "bucket": b.name, "op": "?",
                "trace_id": None, "issued_at": ev["w"],
                "expires_at": float(ev["exp"]),
                "lease_s": b.lease_s(gov.default_lease()),
                "probe": ev.get("p"),
                "_deadline": mono + max(0.0, float(ev["exp"]) - wall)}
            b.active += 1
            b.daily_used += 1
            b.counters["acquired"] += 1
            tk = ev.get("tk")
            if tk:
                b.tokens = float(tk[0])
                b.last_refill = mono - (wall - float(tk[1]))
        elif t == EV_DEN:
            b.counters["denied"] += 1
        elif t == EV_CMP:
            pid = ev["id"]
            if ev.get("dup"):
                return                          # 重複歸證：不計（與 live 一致）
            if pid in b.permits:
                b.permits.pop(pid)
                b.active -= 1
            else:
                rec = next((r for r in b.closed if r["permit_id"] == pid), None)
                if rec is not None:
                    if rec.get("settled"):
                        return                  # 已結案：冪等 no-op
                    rec["settled"] = True
            b.counters["completed"] += 1
            self._count_outcome(b, ev)
        elif t == EV_THR:
            b.throttles.append(mono - (wall - float(ev["w"])))
        elif t == EV_BRK:
            evk = ev["ev"]
            if evk == "open":
                b.level = int(ev["lvl"])
                b.open_until = mono + max(0.0, float(ev["until_w"]) - wall)
                b.opened_at_wall = ev["w"]
                b.give_up = bool(ev.get("gu"))
                b.probe_outstanding = False
                b.active_probe_id = None
            elif evk == "halfopen":
                b.probe_outstanding = True
                b.active_probe_id = ev["ap"]
            else:                               # close / reset
                b.level = 0
                b.open_until, b.opened_at_wall = None, None
                b.probe_outstanding, b.active_probe_id = False, None
                b.give_up = False
                b.throttles.clear()
        elif t == EV_LXP:
            if ev["id"] in b.permits:
                b.permits.pop(ev["id"])
                b.active -= 1
                b.violations += 1
                b.closed.appendleft({"permit_id": ev["id"], "bucket": b.name,
                                     "probe": bool(ev.get("pr")),
                                     "settled": False, "reaped": True,
                                     "trace_id": None})
                if ev.get("pr"):                # 探測證被收：清在途旗（與 live 一致）
                    b.probe_outstanding = False
                    b.active_probe_id = None

    @staticmethod
    def _count_outcome(b, ev):
        """計數規則與 Governor.complete 各分支一一對應（含 stale 分支）。"""
        e, hs = ev.get("e"), ev.get("h")
        if e is not None:
            b.counters["errors"] += 1
        elif hs == 429:
            b.counters["throttle"] += 1
        elif hs is not None and hs >= 500:
            b.counters["errors"] += 1

    def close(self):
        try:
            if self._j is not None:
                self._j.close()
                self._j = None
            self._lockf.close()
        except OSError:
            pass
