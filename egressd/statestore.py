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
import re
import time
from collections import deque

from . import gate as _gate
from .gate import GateState, fx, unfx
from .policy import canonical_sha256

STATE_VERSIONS = ("l0.1", "l0.2")     # 載入准許；寫入一律 l0.2（l0.1 走遷移）
STATE_VERSION = "l0.2"
INTENT_NAME = "transition-intent.json"

# 事件型別（單字元，省體積）
EV_ACQ, EV_DEN, EV_CMP, EV_THR, EV_BRK, EV_LXP, EV_GEP = "a", "d", "c", "t", "B", "x", "G"

FSYNC_KINDS = {EV_BRK, EV_GEP}
# 兩級 403（Ed 12-26 定案）：板凳級軟熔斷用掉後，此秒數窗內再被標 → 直接硬鎖
# 階梯（一日一個板凳名額）。core 判升級、replay 由 su_w 還原，單一來源在此。
SOFT_REARM_S = 86_400.0
COMPACT_LINES = 50_000
COMPACT_SECS = 900.0
COMPACT_CHECK_EVERY = 256


def _w2m(mono: float, wall: float, t_w):
    """牆鐘時間戳 → 本進程 monotonic 基準（重放用）。"""
    return None if t_w is None else mono - (wall - float(t_w))


def _event_wall(w, now_wall):
    """Recognize old journals whose `w` was accidentally monotonic uptime.

    Their event order and explicitly stored token balance remain authoritative,
    but no Unix time can be reconstructed from an uptime across restarts.
    """
    value = float(w)
    return value if 946684800 <= value <= now_wall + 86400 else None


def _event_mono(mono, wall, w):
    event_wall = _event_wall(w, wall)
    return mono if event_wall is None else _w2m(mono, wall, event_wall)


def _fsync_dir(dir_path: str) -> None:
    fd = os.open(dir_path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class StateError(Exception):
    """持久化層致命錯誤：code ∈ {locked, corrupt, io}。上層 exit 3。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class NullStore:
    journal_ok = True   # 旁路模式無日誌可言，恒真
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

    def __init__(self, dir_path, audit, clock=None):
        # clock=None 於**建構當下**解析 time.time：def 期預設值會
        # 凍結舊引用，monkeypatch 時間模組（時鐘注入）無效
        # （與引擎修正 B 同根因）。
        self.clock = clock if clock is not None else time.time  # Unix wall time
        self.dir = str(dir_path)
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
        self.journal_ok = True               # 落盤失敗即 False（SPEC §6.7.3）
        self._gep_epochs: set[int] = set()   # 本輪重放見到的 GEP epoch
        self._needs_migration = False        # l0.1 快照 → 首個快照改寫 l0.2

    # ---------------- 寫入路徑 ----------------
    def _journal(self):
        if self._j is None:
            self._j = open(self.jpath, "a", encoding="utf-8")
        return self._j

    def append(self, kind, **fields):
        self.seq += 1
        rec = {"s": self.seq, "t": kind, "w": round(self.clock(), 3)}
        rec.update(fields)
        try:
            j = self._journal()
            j.write(json.dumps(rec, ensure_ascii=False,
                               separators=(",", ":")) + "\n")
            j.flush()                   # 進核心頁快取：擋得住 kill -9
            if kind in FSYNC_KINDS:
                os.fsync(j.fileno())    # 熔斷轉換：代價可接受（設計稿 §5）
                self._fsync_b += 1
        except OSError as e:
            # 落盤失敗：journal_ok 永久 False，決策端據此 fail-closed（exit 3）
            self.journal_ok = False
            raise StateError("io", f"日誌落盤失敗：{e}")
        self.lines += 1

    # ---------------- l0.2：轉換意圖＋GEP（提案 §8 邊界） ----------------
    def _intent_path(self):
        return os.path.join(self.dir, INTENT_NAME)

    def write_intent(self, meta: dict):
        """原子意圖檔：寫新檔 → fsync → replace → fsync 目錄。"""
        tmp = self._intent_path() + ".new"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(meta, sort_keys=True))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._intent_path())
            _fsync_dir(self.dir)
        except OSError as e:
            raise StateError("io", f"轉換意圖寫入失敗：{e}")

    def read_intent(self):
        p = self._intent_path()
        if not os.path.exists(p):
            return None
        try:
            with open(p, encoding="utf-8") as f:
                meta = json.load(f)
            assert isinstance(meta, dict) and "epoch" in meta \
                and "sha256" in meta and "action" in meta
            return meta
        except (OSError, ValueError, AssertionError) as e:
            raise StateError("corrupt", f"轉換意圖損壞（拒服待修）：{e}")

    def clear_intent(self):
        p = self._intent_path()
        try:
            if os.path.exists(p):
                os.unlink(p)
                _fsync_dir(self.dir)
        except OSError as e:
            raise StateError("io", f"轉換意圖清除失敗：{e}")

    def transition(self, gov, action: str, *, sha256: str, effective: dict,
                   post_tokens):
        """epoch 轉換唯一通道：intent → GEP(fsync) → 記憶體效果 → 清 intent。

        模糊寫入（任何一步失敗）→ journal_ok=False 並向上抛（fail-closed）。
        enable 起新 epoch 從滿新 burst；reload 挾到 clamp 後餘額；disable 落 null。
        """
        g = gov.gate
        if action not in ("enable", "reload", "disable"):
            raise ValueError(f"未知轉換動作 {action!r}")
        epoch = g.epoch + 1
        gate_cfg = effective.get("egress_gate")
        if action != "disable":
            if gate_cfg is None:
                raise ValueError("啟用/重載需 effective.egress_gate")
            gate_rec = {"rate": float(gate_cfg["rate_per_min"]),
                        "burst": int(gate_cfg["burst"]),
                        "post_tokens": fx(post_tokens)}
        else:
            gate_rec = None
        self.write_intent({"epoch": epoch, "sha256": sha256, "action": action})
        try:
            self.append(EV_GEP, epoch=epoch, action=action,
                        policy_sha256=sha256, effective_policy=effective,
                        gate=gate_rec)
        except (StateError, OSError) as e:
            self.journal_ok = False
            g.journal_ok = False
            gov.audit.emit("gate_journal_failed", action=action, epoch=epoch)
            if isinstance(e, OSError):
                raise StateError("io", f"GEP journal write failed: {e}") from e
            raise
        if action == "disable":
            g.disable(sha256, epoch)
        else:
            if gate_cfg is None:
                raise ValueError("啟用/重載需 effective.egress_gate")
            g.enable(gate_cfg["rate_per_min"], gate_cfg["burst"],
                     sha256, epoch)
            g.tokens = float(post_tokens)     # reload：clamp 後水位
            # 水位時刻是 gov 框架的單值欄位，必須寫 gov 同鐘
            # （core.py 同鐘契約）；store 的 wall 單值直寫會讓常數
            # 差永不抵消→reload 後補水凍結（kit legacy 抓到）。
            g.last_refill = gov._now()
        gov._install_effective_policy(effective)
        if action == "disable":
            gov._cancel_gate_disabled_waiters()
        self.clear_intent()
        gov.audit.emit({"enable": "gate_enabled", "reload": "gate_reloaded",
                        "disable": "gate_disabled"}[action],
                       epoch=epoch, policy_sha256=sha256,
                       post_tokens=None if post_tokens is None
                       else fx(post_tokens))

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
        buckets = {name: self._bucket_snap(b, mono, wall)
                   for name, b in gov.state.items()}
        # 第 5 步 B（§9）：退役世代帳簿入快照（cfg 一併帶回，deny 需 protected）
        retired = []
        for (name, gen), b in gov.retired.items():
            retired.append(dict(self._bucket_snap(b, mono, wall),
                                name=name, retired_at_w=b.retired_at_wall,
                                cfg=b.cfg))
        return {"state_version": STATE_VERSION, "ts_w": round(wall, 3),
                "seq_applied": self.seq, "buckets": buckets,
                "retired": retired,
                "gate": self._serialize_gate(gov, mono, wall)}

    @staticmethod
    def _bucket_snap(b, mono: float, wall: float):
        return {
            "base": b.base,                    # B 案：基名＋出口欄（REQ §2）
            "egress": b.egress,
            "incident_w": b.last_incident_wall,
            "incident_h": b.last_incident_code,
            "generation": b.generation,
            "tokens": b.tokens,
            "refill_w": wall - (mono - b.last_refill),
            "date": b.date, "daily_used": b.daily_used,
            "level": b.level,
            "until_w": None if b.open_until is None
                      else wall - (mono - b.open_until),
            "opened_at_w": b.opened_at_wall,
            "probe_out": b.probe_outstanding, "active_probe": b.active_probe_id,
            "give_up": b.give_up, "violations": b.violations,
            "soft_open": b.soft_open,
            "soft_used_w": None if b.soft_used_until is None
                         else wall - (mono - b.soft_used_until),
            "counters": dict(b.counters),
            "throttles_w": [wall - (mono - t) for t in b.throttles],
            "permits": {pid: {"probe": p.get("probe"),
                              "exp_w": p["expires_at"],
                              "trace_id": p.get("trace_id"),
                              "op": p.get("op"),
                              "phase": p.get("_phase", "per_request"),
                              "page_id": p.get("_page_id")}
                        for pid, p in b.permits.items()},
            "closed": [{k: v for k, v in r.items() if k != "page_capability"}
                       for r in b.closed],   # R1 防衛深度：bearer 不落盤
        }

    def _serialize_gate(self, gov, mono: float, wall: float):
        g = gov.gate
        return {"epoch": g.epoch, "enabled": g.enabled, "denied": g.denied,
                "sha256": g.policy_sha256, "rate": g.rate_per_min,
                "burst": g.burst,
                "tokens": None if g.tokens is None else fx(g.tokens),
                "refill_w": None if g.tokens is None
                            else wall - (mono - g.last_refill)}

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
            _fsync_dir(self.dir)
            if truncate_journal:
                if self._j is not None:
                    self._j.close()
                    self._j = None
                with open(self.jpath, "w") as journal:
                    journal.flush()
                    os.fsync(journal.fileno())
                _fsync_dir(self.dir)
                self.lines = 0
                self.snap_seq = self.seq
                self.last_snap = time.time()
        except OSError as e:
            raise StateError("io", f"快照寫入失敗：{e}")
        self.audit.emit("state_snapshot_written",
                        seq=self.seq, truncated=bool(truncate_journal))

    # ---------------- 載入路徑 ----------------
    def load(self, gov):
        file_pol = gov.policy                 # 現行政策檔＝服務基準
        intent = self.read_intent()           # 損壞即 corrupt（拒服）
        snap = self._load_snapshot()
        base_seq = 0
        if snap is not None:
            base_seq = int(snap.get("seq_applied", 0))
            self._apply_snapshot(gov, snap)
        events, tail = self._read_journal()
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
        if tail:
            # 末行截斷的舊丟棄規則（H0-02）**僅在**無待決 intent 且末行
            # 不屬 GEP 時成立——部分 GEP 絕不可當普通尾巴丟（提案 §8）。
            if intent is not None or re.search(rb'"t"\s*:\s*"G"', tail):
                raise StateError(
                    "corrupt", "存在待決轉換意圖或不完整的 GEP 末行："
                               "拒絕啟服，保留檔案待人工判定")
            self.audit.emit("journal_tail_dropped", dropped=len(tail))
        self.audit.emit("state_replay", snapshot=snap is not None,
                        lines=applied, seq=self.seq)
        # 跨日重放收尾：換日則歸零 daily（當日續算是設計要求）
        for b in gov.state.values():
            gov._rollover(b)
        # l0.1 快照遷移：重放完成、GEP 之前，先原子改寫 l0.2（提案 §8）
        if self._needs_migration:
            self.write_snapshot(gov, truncate_journal=False)
            self._needs_migration = False
            self.audit.emit("state_migrated", to_version=STATE_VERSION)
        self._gate_boot(gov, intent, file_pol)

    def _gate_boot(self, gov, intent, file_pol):
        """開機六態矩陣（提案 §8）＋保守 rebase。socket 開啟前跑完。

        重放期間 gov.policy 會被 GEP 記錄態暫時覆蓋（重建用）；服務基準
        一律回到現行政策檔，再決定是否轉換。
        """
        g = gov.gate
        gov.policy = file_pol
        gov._build_states()
        if intent is not None:
            if intent["epoch"] not in self._gep_epochs:
                raise StateError(
                    "corrupt",
                    f"待決轉換意圖 epoch={intent['epoch']} 找不到相符的完整 "
                    f"GEP：拒絕啟服，保留檔案待人工修復")
            if g.policy_sha256 != intent.get("sha256"):
                raise StateError("corrupt", "轉換意圖雜湊與已落帳 GEP 不一致")
            self.clear_intent()
        # Replayed credit is a committed waterline, not a wall-clock refill
        # base. Rebase before a changed-policy boot invokes g.refill().
        g.rebase_startup()
        gate_cfg = gov.policy.get("egress_gate")
        cur_sha = canonical_sha256(gov.policy)
        if gate_cfg is not None:
            if not g.enabled:
                # 冷啟動啟用（epoch=1）或停用→啟用：新 epoch、滿新 burst
                self.transition(gov, "enable", sha256=cur_sha,
                                effective=gov.policy,
                                post_tokens=float(gate_cfg["burst"]))
            elif g.policy_sha256 != cur_sha:
                # 檔改了：以記錄政策重放後，執行一次 staged reload
                g.refill()
                post = min(float(gate_cfg["burst"]), g.tokens)
                self.transition(gov, "reload", sha256=cur_sha,
                                effective=gov.policy, post_tokens=post)
            else:
                gov.audit.emit("gate_restored", epoch=g.epoch)
        elif g.enabled:
            # 政策檔拿掉閘：以新 epoch 停用（回滾正典＝新 epoch 停用）
            self.transition(gov, "disable", sha256=cur_sha,
                            effective=gov.policy, post_tokens=None)
        # Enabling/reloading already anchors the new epoch to this process.

    def _load_snapshot(self):
        path = os.path.join(self.dir, "state.json")
        if not os.path.exists(path):
            return None
        try:
            with open(path, encoding="utf-8") as f:
                snap = json.load(f)
        except (OSError, ValueError) as e:
            raise StateError("corrupt", f"快照損壞（fail-closed 拒啟）：{e}")
        if snap.get("state_version") not in STATE_VERSIONS:
            raise StateError(
                "corrupt",
                f"快照 state_version={snap.get('state_version')!r} ∉ "
                f"{list(STATE_VERSIONS)}（schema 變更須經顯式遷移）")
        if snap.get("state_version") == "l0.1":
            self._needs_migration = True
        return snap

    def _read_journal(self):
        """回（事件列表, 未完成的末行 bytes）。中損=corrupt；末行由 load() 判定。"""
        if not os.path.exists(self.jpath):
            return [], b""
        with open(self.jpath, "rb") as f:
            data = f.read()
        if not data:
            return [], b""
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
        return out, (partial if partial.strip() else b"")

    # ---------------- 事件重放 ----------------
    def _apply_snapshot(self, gov, snap):
        mono, wall = time.monotonic(), time.time()
        gblk = snap.get("gate")
        if gblk:
            g = gov.gate
            g.epoch = int(gblk["epoch"])
            g.enabled = bool(gblk["enabled"])
            g.denied = int(gblk.get("denied", 0))
            g.policy_sha256 = gblk.get("sha256")
            g.rate_per_min = gblk.get("rate")
            g.burst = gblk.get("burst")
            tk = gblk.get("tokens")
            g.tokens = None if tk is None else unfx(tk)
            rw = gblk.get("refill_w")
            g.last_refill = _w2m(mono, wall, rw) or mono
        # 快照桶索引：現行世代＋退役世代帳簿（§9）；l0.1 無 gate 塊＝停用態。
        for name, s in snap["buckets"].items():
            b = gov.state.get(name)          # 政策已刪且舊快照無帳簿：忽略（舊口徑）
            if b is None:
                # B 案：舊裸名快照＋政策已拆對 → 遷移繼承：熔斷＋日額抄給每對
                # （保守：拆對不讓當日預算翻倍），計數器∕在途證∕修剪帳只給
                # 主對（清單首位出口＝原單一個體延續身分）。與熱重載同根。
                egs = ((gov.policy.get("buckets") or {}).get(name)
                       or {}).get("egresses")
                pairs = [gov.state.get(f"{name}@{e}") for e in (egs or [])] \
                    if egs and "@" not in name else []
                pairs = [p for p in pairs if p is not None]
                if not pairs:
                    continue
                for i, p in enumerate(pairs):
                    self._fill_bucket(gov, p, s, mono, wall, primary=(i == 0))
                gov.audit.emit("egress_pair_restored", bucket=name,
                               pairs=[p.name for p in pairs])
                continue
            self._fill_bucket(gov, b, s, mono, wall)
        for s in snap.get("retired", []):    # 第 5 步 B：退役世代還原
            from .core import BucketState    # 延後匯入：避免 core↔statestore 循環
            name = s["name"]
            gen = int(s["generation"])
            b = BucketState(name, s.get("cfg", {}), generation=gen)
            b.retired = True
            b.retired_at_wall = s.get("retired_at_w")
            gov.retired[(name, gen)] = b
            self._fill_bucket(gov, b, s, mono, wall)

    def _fill_bucket(self, gov, b, s, mono: float, wall: float,
                     primary: bool = True):
        """快照塊→桶狀態（現行∕退役共用），並重建 permit→世代索引。

        primary=False（B 案拆對遷移的次要對）：只繼承熔斷∕日額∕節拍類狀態，
        計數器∕violations∕在途證∕修剪帳歸主對——一份帳不抄兩份。
        """
        gen = int(s.get("generation", 1))
        b.generation = gen
        gov._gen_used[b.name] = max(gov._gen_used.get(b.name, 0), gen)
        b.tokens = float(s["tokens"])
        b.last_refill = _w2m(mono, wall, s["refill_w"])
        b.date = s["date"]
        b.daily_used = int(s["daily_used"])
        b.level = int(s["level"])
        b.open_until = _w2m(mono, wall, s["until_w"])
        b.opened_at_wall = s.get("opened_at_w")
        b.probe_outstanding = bool(s["probe_out"])
        b.active_probe_id = s["active_probe"]
        b.give_up = bool(s["give_up"])
        b.soft_open = bool(s.get("soft_open"))          # 舊快照相容＝False
        b.soft_used_until = _w2m(mono, wall, s.get("soft_used_w"))
        b.last_incident_wall = s.get("incident_w")
        b.last_incident_code = s.get("incident_h")
        if primary:
            b.violations = int(s["violations"])
            b.counters.update(s["counters"])
        b.throttles = deque(
            (t for t in (_w2m(mono, wall, x) for x in s["throttles_w"]) if t is not None),
            maxlen=1024)
        if primary:
            b.permits = {}
            lease = b.lease_s(gov.default_lease())
            for pid, p in s["permits"].items():
                b.permits[pid] = {
                    "permit_id": pid, "bucket": b.name, "op": p.get("op", "?"),
                    "trace_id": p.get("trace_id"), "issued_at": wall,
                    "expires_at": float(p["exp_w"]),
                    "lease_s": lease, "probe": p.get("probe"),
                    "_deadline": mono + max(0.0, float(p["exp_w"]) - wall),
                    "_phase": p.get("phase", "per_request"),
                    "_page_id": p.get("page_id")}
                gov.permit_index[pid] = (b.name, b.generation)
            b.active = sum(p["_phase"] == "per_request"
                           for p in b.permits.values())
            b.closed = deque(dict(r) for r in s["closed"])  # 手動修剪（§9）
            for r in b.closed:
                r.pop("page_capability", None)  # R1：舊快照消毒
                gov.permit_index.setdefault(r["permit_id"],
                                            (b.name, b.generation))

    def _apply_event(self, gov, ev):
        mono, wall = time.monotonic(), time.time()
        t = ev["t"]
        if t == EV_GEP:
            self._apply_gep(gov, ev, mono, wall)
            return
        b = gov._resolve_bucket(ev.get("b"))   # §9：現行∕退役世代皆可對應
        if b is None:
            if t == EV_ACQ:   # 政策已刪名的發證：合成退役世代接帳
                b = gov._adopt_unknown_bucket(ev.get("b"))
            if b is None:
                return
        if t == EV_ACQ:
            pid = ev["id"]
            b.permits[pid] = {
                "permit_id": pid, "bucket": b.name, "op": "?",
                "trace_id": None,
                "issued_at": _event_wall(ev["w"], wall) or wall,
                "expires_at": float(ev["exp"]),
                "lease_s": b.lease_s(gov.default_lease()),
                "probe": ev.get("p"),
                "_deadline": mono + max(0.0, float(ev["exp"]) - wall),
                "_phase": ev.get("ph", "per_request"),
                "_page_id": ev.get("pg")}
            gov.permit_index[pid] = (b.name, b.generation)   # §9 索引重建
            if ev.get("ph", "per_request") == "per_request":
                b.active += 1
            b.daily_used += 1
            b.counters["acquired"] += 1
            tk = ev.get("tk")
            if tk:
                b.tokens = float(tk[0])
                b.last_refill = _event_mono(mono, wall, tk[1])
            # l0.2：帶 epoch＋發證後全局餘額（定點整數）；pre-gate 舊行無此欄
            if "g" in ev:
                if ev.get("e") != gov.gate.epoch:
                    raise StateError(
                        "corrupt",
                        f"日誌 s={ev['s']}：acquire 引用未知 epoch "
                        f"{ev.get('e')!r}（拒服待修）")
                gov.gate.tokens = unfx(ev["g"])
                # 水位時刻須錨在**事件當下**（與快照 refill_w 同法）；
                # 若錨在重播處理時刻，事件間距的補水會被整段抹除，
                #  reload 費率情境重播後餘額偏低→假拒（legacy 抓到）。
                gov.gate.last_refill = _event_mono(mono, wall, ev["w"])
        elif t == EV_DEN:
            b.counters["denied"] += 1
            if "g" in ev:                    # l0.2：拒證當下全域水位定點
                if ev.get("e") != gov.gate.epoch:
                    raise StateError(
                        "corrupt",
                        f"日誌 s={ev['s']}：deny 引用未知 epoch "
                        f"{ev.get('e')!r}（拒服待修）")
                gov.gate.tokens = unfx(ev["g"])
                gov.gate.last_refill = _event_mono(mono, wall, ev["w"])
        elif t == EV_CMP:
            pid = ev["id"]
            if ev.get("dup"):
                return                          # 重複歸證：不計（與 live 一致）
            if pid in b.permits:
                permit = b.permits.pop(pid)
                if permit.get("_phase", "per_request") == "per_request":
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
            # Unknown legacy event time is retained as recent, conservatively.
            b.throttles.append(_event_mono(mono, wall, ev["w"]))
        elif t == EV_BRK:
            evk = ev["ev"]
            if evk == "open":
                b.level = int(ev["lvl"])
                b.open_until = mono + max(0.0, float(ev["until_w"]) - wall)
                b.opened_at_wall = _event_wall(ev["w"], wall) or wall
                b.give_up = bool(ev.get("gu"))
                b.probe_outstanding = False
                b.active_probe_id = None
                # 軟熔斷（Ed 12-26 兩級制）：soft 旗＋升級窗口一併還原，
                # 否則重啟後第二次 403 會誤判「首次」再給一次板凳。
                b.soft_open = bool(ev.get("soft"))
                b.soft_used_until = (
                    mono + max(0.0, float(ev["su_w"]) - wall)
                    if ev.get("soft") else b.soft_used_until)
            elif evk == "halfopen":
                b.probe_outstanding = True
                b.active_probe_id = ev["ap"]
            else:                               # close / reset
                b.level = 0
                b.open_until, b.opened_at_wall = None, None
                b.probe_outstanding, b.active_probe_id = False, None
                b.give_up = False
                b.soft_open = False   # 名額窗口（soft_used_until）不清
                b.throttles.clear()
        elif t == EV_LXP:
            if ev["id"] in b.permits:
                permit = b.permits.pop(ev["id"])
                if permit.get("_phase", "per_request") == "per_request":
                    b.active -= 1
                b.violations += 1
                gov._closed_append(b, {"permit_id": ev["id"], "bucket": b.name,
                                       "probe": bool(ev.get("pr")),
                                       "settled": False, "reaped": True,
                                       "trace_id": None})   # §9 統一進帳
                if ev.get("pr"):                # 探測證被收：清在途旗（與 live 一致）
                    b.probe_outstanding = False
                    b.active_probe_id = None

    def _apply_gep(self, gov, ev, mono: float, wall: float):
        """完整 GEP 一律套用（hash 比對不足以取代）；epoch 必為連續遞增。"""
        g = gov.gate
        epoch = int(ev["epoch"])
        if epoch != g.epoch + 1:
            raise StateError(
                "corrupt",
                f"GEP epoch 序列非法：{epoch} ≠ {g.epoch + 1}"
                f"（s={ev['s']}，疑跳號或日誌錯序）")
        eff = ev["effective_policy"]
        if not isinstance(eff, dict) or "buckets" not in eff:
            raise StateError("corrupt", f"GEP s={ev['s']}：effective_policy 不完整")
        gov._install_effective_policy(eff)
        g.epoch = epoch
        g.policy_sha256 = ev["policy_sha256"]
        gate = ev.get("gate")
        if gate is None:                          # disable
            g.enabled, g.rate_per_min = False, None
            g.burst, g.tokens = None, None
        else:
            g.enabled = True
            g.rate_per_min = float(gate["rate"])
            g.burst = int(gate["burst"])
            g.tokens = unfx(gate["post_tokens"])
            # GEP 的 post_tokens 對應「寫入當下」，重播須錨回事件時間
            # （同 ACQ 全域欄修法），否則 reload→重播補水區間失真。
            g.last_refill = _event_mono(mono, wall, ev["w"])
        self._gep_epochs.add(epoch)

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
        failure = None
        try:
            if self._j is not None:
                self._j.close()
                self._j = None
        except OSError as e:
            failure = e
        try:
            self._lockf.close()
        except OSError as e:
            failure = failure or e
        if failure is not None:
            raise StateError("io", f"state store close failed: {failure}") from failure
