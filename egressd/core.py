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

import datetime
import json
import os
import math
import random
import threading
import time
import uuid
from collections import deque
from urllib.parse import urlsplit

from . import __version__, INTERFACE_VERSION
from .policy import (load as policy_load, PolicyError,
                     canonical_sha256, explicit_server, host_to_ascii,
                     EGRESS_DYNAMIC, EGRESS_DYNAMIC_DEFAULT, EGRESS_ID_RE,
                     AUDIT_URL_CAP)
from .gate import GateState, fx
from .statestore import (NullStore, StateError, StateStore,          # noqa: F401 再匯出 StateError
                         EV_ACQ, EV_BRK, EV_CMP, EV_DEN, EV_LXP, EV_THR,
                         SOFT_REARM_S)
from .pageunit import PageKey, PageUnitBook, PageUnitError


def _match_domain(domains: dict, host: str) -> str | None:
    """域名冊最長後綴比對（與客戶端∕governor 同語意）：完全相符優先，
    否則 *.父域取最長。回桶名或 None（L0-1，12-18）。

    比對前 host 經 host_to_ascii 正規化（與登記端同一函數，Ed 12-21 裁定
    配套）；無法正規化＝未在册（fail-closed，維持裁 (b) 的拒發語意）。
    """
    host = host_to_ascii(host or "")
    if host is None:
        return None
    if host in domains:
        return domains[host]
    best: tuple[int, str] | None = None
    for pattern, bucket in domains.items():
        if isinstance(pattern, str) and pattern.startswith("*."):
            suf = pattern[2:]
            if host == suf or host.endswith("." + suf):
                if best is None or len(suf) > best[0]:
                    best = (len(suf), str(bucket))
    return best[1] if best else None


class RpcError(Exception):
    def __init__(self, cls: str, code: str, message: str):
        super().__init__(message)
        self.cls, self.code, self.message = cls, code, message

    def to_dict(self):
        return {"class": self.cls, "code": self.code, "message": self.message}


class BucketState:
    def __init__(self, name: str, cfg: dict, generation: int = 1):
        self.name = name
        # ---- 出口維度 B 案（REQ-egress-dimension.md）：實例鍵 bucket@egress ----
        # 政策已保證基名不含 '@'；無 '@' ＝單一個體、出口歸屬擱置（Ed 裁 (a)）。
        self.base, _, self.egress = name.partition("@")
        # 403/429 事件簿（跨出口同時性偵測用，wall 基準）：REQ §3
        self.last_incident_wall: float | None = None
        self.last_incident_code: int | None = None
        self.cfg = cfg
        # ---- 第 5 步 B（提案 §9）：(name, generation) 帳簿身份 ----
        self.generation = generation
        self.retired = False
        self.retired_at_wall: float | None = None
        self.tokens = float(cfg.get("burst", 0))
        self.last_refill = time.monotonic()
        self.permits: dict[str, dict] = {}          # 生效中的證
        # 已結案 permit_id → 記錄（供 late 判定）；保留 24h∕2000 筆由
        # Governor._prune_closed_and_generations 統一控管（手動修剪才能
        # 同步清 permit 索引，maxlen 靜默擠出會洩漏索引）
        self.closed: deque = deque()
        self.active = 0                              # 佔用中的併發槽
        self.page_book: PageUnitBook | None = None    # page slots live beyond request permits
        self.date = _today()
        self.daily_used = 0
        self.throttles: deque = deque()              # 最近 429 時刻（window 內計數）
        self.forbidden: deque = deque()              # 最近 403 時刻（forbidden_window_s 內計數）
        self.level = 0                               # 熔斷層級（0=未熔斷）
        self.open_until: float | None = None         # 熔斷開啟至（monotonic）
        self.opened_at_wall: float | None = None
        self.probe_outstanding = False
        self.active_probe_id: str | None = None   # 唯一有效探測證（H0-01）
        self.give_up = False                      # 冷卻到 max_s 頂＝停探測等人工（H1-02）
        # ---- 兩級 403 冷卻＋人類節拍（Ed 12-26 定案）----
        self.soft_open = False        # 当前開閘是否「板凳級」軟熔斷（可倒數∕探測）
        self.soft_used_until: float | None = None  # 軟熔斷已用名額有效期至（mono）；
                                                   # 窗內再 403 → 直接硬鎖階梯
        self.next_grant_at: float | None = None    # 人類間隔：最早可發證時刻（mono）
        self.violations = 0
        self.counters = {"acquired": 0, "denied": 0, "throttle": 0,
                         "completed": 0, "errors": 0, "forbidden": 0}

    def lease_s(self, default_lease: float) -> float:
        return float(self.cfg.get("lease_s", default_lease))


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _bucket_instances(name: str, cfg) -> list[str]:
    """出口維度 B 案：桶→實例鍵清單（REQ-egress-dimension.md 第 1 項）。

    宣告 `egresses` → 每個出口一個獨立個體（bucket@egress）；缺席＝單一個體、
    不標出口。雙出口是裝置屬性、非桶屬性：日後任何桶在政策宣告即生效，
    核心代碼不用再動。

    `dynamic`（IP 輪替制，Ed 12-30）：只保底建預設實例（bucket@local＝舊裸名
    時代帳本的延續身分），其餘實例由 acquire 依客戶端宣告的實際 IP 動態立帳。
    """
    egs = cfg.get("egresses") if isinstance(cfg, dict) else None
    if egs == EGRESS_DYNAMIC:
        return [f"{name}@{EGRESS_DYNAMIC_DEFAULT}"]
    return [f"{name}@{e}" for e in egs] if egs else [name]


def _eff_daily(b) -> "int | None":
    """當日有效日額（12-30 IP 輪替制反饋規則，Ed 准）。

    該出口個體終身被標過（403 計數 >0，計數器隨實例持久、新 IP 歸零）→
    日額自動收回收縮值 `daily_after_block`；髒 IP 只收自己那本帳，乾淨
    IP 不受連坐。加量上限因此是被驗證不過就自動收的動態值，不是信仰值。
    """
    d = b.cfg.get("daily")
    if d and b.cfg.get("daily_after_block") \
            and b.counters.get("forbidden", 0) > 0:
        return b.cfg["daily_after_block"]
    return d


def budget_override_validate(raw, buckets_cfg):
    """人工放額驗證（Ed 鐵律 12-31：自家額度閘必能被人工覆寫，
    風險由放額流程告知、閘本身無權阻止）。

    回傳（正規化 dict｜None, 錯誤訊息｜None）。五項有效條件——
    缺項 fail-closed 是防止閘被「忘記開著」，不是限制放的權限：
      enabled 為 true；bucket 為政策存在的基名且有 `daily`；
      extra_daily 為 1..daily 整數——上限推導：最多補回一整日
      「乾淨 IP 額度」，且放額只抬日額閘，rate／人類間隔／熔斷／
      併發全數不動，實體節流閘仍是硬頂；until 為附時區 ISO 時間
      ——不設「永久開著」這種選項，到期是唯一复审點；
      reason 必填（每一筆放額放行都要能在審計裡對到原因）。
    """
    if not isinstance(raw, dict):
        return None, "覆寫檔必須是物件"
    if raw.get("enabled") is not True:
        return None, "enabled 必須為 true"
    base = raw.get("bucket")
    cfg = buckets_cfg.get(base) if isinstance(base, str) else None
    if not cfg:
        return None, "bucket 不存在於政策"
    daily = cfg.get("daily")
    if not isinstance(daily, int) or daily <= 0:
        return None, "該桶未設 daily，無需放額"
    extra = raw.get("extra_daily")
    if not isinstance(extra, int) or isinstance(extra, bool) \
            or not 1 <= extra <= daily:
        return None, f"extra_daily 必須為 1~{daily} 整數"
    try:
        dt = datetime.datetime.fromisoformat(str(raw.get("until")))
    except (TypeError, ValueError):
        return None, "until 必須為附時區 ISO 時間"
    if dt.tzinfo is None:
        return None, "until 必須含時區"
    reason = raw.get("reason")
    if not (isinstance(reason, str) and reason.strip()):
        return None, "reason 必填（審計要求）"
    return {"bucket": base, "extra_daily": extra,
            "until": dt.timestamp(), "reason": reason.strip()}, None


class _EgressAudit:
    """B 案審計包裝：bucket= 為實例鍵時自動注入 `egress` 欄（事件帶出口欄）。

    其餘欄位與事件型別原樣透傳（含 StateStore 的 flush/fsync 路徑）。
    """
    __slots__ = ("_inner",)

    def __init__(self, inner):
        self._inner = inner

    def emit(self, event, **fields):
        bk = fields.get("bucket")
        if isinstance(bk, str):
            _, sep, eg = bk.rpartition("@")
            if sep and eg:
                fields.setdefault("egress", eg)
        self._inner.emit(event, **fields)

    def __getattr__(self, item):
        return getattr(self._inner, item)


# 跨出口同時性窗口（Ed 12-28 定稿 900 秒，REQ-egress-dimension.md §3）。
# 推導：b591 有效節拍 ≈72 秒/頁，12 頁（≈864 秒）內兩條出口都中 403/429
# ＝非行為巧合——板凳是 IP 層、自動處理；兩條同中＝站方打行為/UA 層，必須人看。
CROSS_EGRESS_WINDOW_S = 900.0


# 第 5 步 B（提案 §9）：退役世代帳簿界限
MAX_GENERATIONS_PER_NAME = 1024      # 同名世代上限，超過＝驗證失敗
CLOSED_CAP = 2000                    # 每世代 closed 筆數上限
CLOSED_RETENTION_S = 24 * 3600       # 到期∕結案後 closed 保留 24h

# 稽核 URL/Location 記錄：上限 AUDIT_URL_CAP 在 policy 層（協議常量單一
# 來源，daemon 與 client 共用）；這裡只做防衛正規化。


def _audit_url(raw):
    """complete 回報的 url/location 防衛正規化：非字串→None（靜默忽略，
    歸證路徑絕不因稽核元數據噪聲失敗）；超長截斷。"""
    if not isinstance(raw, str) or not raw:
        return None
    return raw[:AUDIT_URL_CAP]


def _url_host_mismatch(permit_host, url):
    """帳本 URL 與領證 host 錯配偵測（同源原則：比對用域名冊同一顆
    host_to_ascii，稽核時「帳本寫的」與「閘門判的」不會分岔）。
    回 True＝錯配（客戶端誠實性红旗）；無法判定→False（寧漏不误報）。"""
    if not permit_host or not url:
        return False
    try:
        h = host_to_ascii(urlsplit(url).hostname or "")
    except ValueError:
        return False
    return h is not None and h != permit_host


def _seconds_to_midnight() -> float:
    now = time.localtime()
    return max(1.0, 86400 - (now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec))


def _retry_hint(seconds):
    """Ceil positive retry hints to milliseconds without turning them into 0."""
    if seconds is None or seconds < 0:
        return None
    if seconds == 0:
        return 0.0
    return max(0.001, math.ceil(seconds * 1000) / 1000)


class Waiter:
    """l0.2 等待者：單向終態 WAITING→GRANTED|TIMED_OUT|CANCELLED|DENIED。

    所有欄位只在 Governor 鎖內觸碰；handler 醒來只讀 result，不再二次發證。
    last_reason∕last_retry：入隊∕拜訪時記錄的最後軟性理由——停用閘守舊
    （l0.1：到期以最後理由拒）；啟用閘一律 `wait_timeout`（SPEC §3 表）。
    """
    __slots__ = ("seq", "bucket", "op", "trace_id", "deadline", "arrived",
                 "state", "result", "last_reason", "last_retry",
                 "phase", "page_key", "page_capability")

    def __init__(self, seq, bucket, op, trace_id, deadline, arrived,
                 last_reason=None, last_retry=None, phase="per_request",
                 page_key=None, page_capability=None):
        self.seq = seq
        self.bucket = bucket
        self.op = op
        self.trace_id = trace_id
        self.deadline = deadline
        self.arrived = arrived
        self.state = "WAITING"
        self.result = None
        self.last_reason = last_reason
        self.last_retry = last_retry
        self.phase, self.page_key = phase, page_key
        self.page_capability = page_capability


class Governor:
    def __init__(self, policy_path: str, audit, seed=None, lease_override=None,
                 store=None, clock=None, override_path=None):
        # 契約：clock 為 None 時於「建構當下」解析 core.time.monotonic，
        # 不在 def 期綁死——測試以替換 core.time 注入假時鐘（獨立合規閘
        # l0_tests 依賴此契約）。
        if clock is None:
            clock = time.monotonic
        self.policy_path = policy_path
        # B 案：審計出口欄自動注入包裝（StateStore 之外的一切事件經此）
        self.audit = _EgressAudit(audit)
        self.rng = random.Random(seed)
        self.lease_override = lease_override
        self._lock = threading.RLock()          # 可重入：調度 pass 可被外部持鎖呼叫
        self.cond = threading.Condition(self._lock)   # l0.2：唯一喚醒通道
        self._now = clock                             # 測試可注入假時鐘
        self._draining = False            # 優雅關機中：拒新＋遣散等待者
        # ---- l0.2 調度器狀態（全部僅鎖內觸碰） ----
        self._seq = 0
        self.wait_q: dict[str, deque] = {}
        self.waiter_map: dict[int, Waiter] = {}
        self.heap: list[tuple] = []                   # (deadline, seq) 全 WAITING
        self._heap_stale = 0
        self.waiters_total = 0
        self.cursor: str | None = None                # 上一「完成」拜訪
        self.active_bucket: str | None = None         # 跨通知/跨補水持久
        self.remaining_quantum = 0
        self._mtime = 0
        self.policy, self.policy_hash = self._load(strict=True)
        # 人工放額（Ed 鐵律 12-31）：閘必須可被人工覆寫，風險告知是放額
        # 流程的責任、閘本身無權阻止。檔由 admin RPC daily_override 寫入
        # （重啟續存；到期自動失效 fail-closed）。未給 state-dir 不啟用。
        self.override_path = override_path
        self.budget_override = None
        self._ovr_mtime = 0
        self._reload_override()
        self.state: dict[str, BucketState] = {}
        # ---- 第 5 步 B（提案 §9）：退役世代帳簿＋permit→世代索引 ----
        self.retired: dict[tuple[str, int], BucketState] = {}
        self.permit_index: dict[str, tuple[str, int]] = {}
        self._gen_used: dict[str, int] = {}
        # 跨出口同時性警報抑制簿（base→抑制至 wall 時刻）：REQ §3「同窗口只發一則」
        self._cross_alert_until: dict[str, float] = {}
        self._build_states()
        # H1-05：全域出口閘（l0.2）。RESTORED/啟用在 store.load 內的開機矩陣決定
        self.gate = GateState(now=self._now)   # 與調度同基準（可注入假時鐘）
        # H0-02：決策即落盤。未給 state-dir → NullStore（行為同 v0.2）
        self.store = store or NullStore()
        # Journal `w` is a Unix wall timestamp. Keep the store's wall clock
        # separate from the monotonic clock used by gate credit and deadlines.
        self.policy_sha256 = canonical_sha256(self.policy)
        self._server_explicit = explicit_server(self.policy_path)
        if (self.policy.get("egress_gate") is not None
                and isinstance(self.store, NullStore)):
            raise StateError(
                "misconfig",
                "啟用出口閘未設定 state-dir：決策狀態無法持久，拒絕啟動")
        # 重播路徑（GEP→退役→遣散）會經 _notify，契約要求持鎖——
        # 與熱重載走同一把 RLock，啟動/運行兩階段鎖慣例一致。
        with self._lock:
            self.store.load(self)
            for b in self.state.values():
                if b.page_book is not None:
                    b.page_book.generation = b.generation
        # R1（12-17 專家包）：啟動實際分配的有效 server 容量是不可變基準。
        # Daemon 只在構造時依 effective server 配置分配 selector/池/FD，
        # 重載無法長大資源；reload 候選的正規化 server 若與其不同
        # （含「只改閘」使預設值 64/128→280/640 的隱式跳變）＝
        # SPEC §6.7.2「現有進程容量不足→restart_required、舊政策續跑」。
        # 取 store.load 之後的副本：開機調和可能修正有效政策。
        self._server_runtime = dict(self.policy["server"])
        try:  # 開機讀檔基準：首個操作不得把「啟動即變更」誤記為熱重載
            self._mtime = os.stat(self.policy_path).st_mtime_ns
        except OSError:
            pass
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

    def _check_generation_caps(self, pol: dict):
        """世代上限先驗（提案 §9）：任何狀態未動手前判定，超限＝驗證失敗。

        B 案：按實例鍵計（宣告出口的桶，每個組合都是獨立個體）。
        """
        for name, cfg in pol["buckets"].items():
            for inst in _bucket_instances(name, cfg):
                if (inst not in self.state
                        and self._gen_used.get(inst, 0) + 1
                        > MAX_GENERATIONS_PER_NAME):
                    raise StateError(
                        "validation",
                        f"桶 {inst}：世代數將超過 {MAX_GENERATIONS_PER_NAME} 上限")

    def _build_states(self):
        """政策→記憶體桶集。移除即退役（世代帳簿），同名重加＝新世代。

        世代上限（MAX_GENERATIONS_PER_NAME）在動任何狀態前先驗：重載超限
        ＝驗證失敗、現行政策不變（提案 §9）。
        """
        self._check_generation_caps(self.policy)
        # ---- B 案：桶展開為實例鍵（REQ-egress-dimension.md 第 1 項）----
        new_names = {inst for n, c in self.policy["buckets"].items()
                     for inst in _bucket_instances(n, c)}
        # 出口宣告遷移（熱重載把單一個體拆成 {桶 × 出口}）：舊體在退役前先留影，
        # 建對時繼承——熔斷＋日額抄給**每一對**（保守：拆對不得讓當日總預算翻倍），
        # 計數器∕violations 只給主對（清單首位出口＝原單一個體的延續身分）。
        legacy: dict[str, BucketState] = {}
        for name in list(self.state):
            if name in new_names:
                continue
            cfg0 = self.policy["buckets"].get(name)
            if cfg0 and cfg0.get("egresses") and "@" not in name:
                legacy[name] = self.state[name]
        for name in list(self.state):
            if name not in new_names:
                # dynamic 桶的 IP 實例（12-30）：不在政策名冊Expand集合屬常態，
                # 其生命週期隨 IP、不隨政策熱重載——退役會清零在跑 IP 的日額
                # 與熔斷，正是本制度要防的帳本遺忘，一律保留。
                _b0, _, _e0 = name.rpartition("@")
                _c0 = self.policy["buckets"].get(_b0) if _e0 else None
                if _c0 and _c0.get("egresses") == EGRESS_DYNAMIC \
                        and EGRESS_ID_RE.match(_e0):
                    continue
                self._retire_bucket(name)
        for name, cfg in self.policy["buckets"].items():
            for idx, inst in enumerate(_bucket_instances(name, cfg)):
                if inst not in self.state:
                    gen = self._gen_used.get(inst, 0) + 1
                    self._gen_used[inst] = gen
                    st = BucketState(inst, cfg, generation=gen)
                    st.last_refill = self._now()   # 補水基準與治理器同鐘（l0.2）
                    self.state[inst] = st
                    old = legacy.get(name)
                    if old is not None:
                        self._inherit_egress_pair(old, st, primary=(idx == 0))
                else:
                    st = self.state[inst]
                    if st.page_book is not None and any(
                            st.cfg.get(k) != cfg.get(k) for k in
                            ("unit", "page_hard_cap", "child_inflight_cap",
                             "page_lease_s", "concurrency")):
                        st.page_book = None
                    st.cfg = cfg
                if cfg.get("unit") == "page":
                    if st.page_book is None:
                        st.page_book = PageUnitBook(
                            bucket=inst, generation=st.generation,
                            max_pages=int(cfg["concurrency"]),
                            page_hard_cap=cfg["page_hard_cap"],
                            child_inflight_cap=cfg["child_inflight_cap"],
                            page_lease_s=cfg["page_lease_s"], clock=self._now)
                else:
                    st.page_book = None
        self.policy_sha256 = canonical_sha256(self.policy)

    def _inherit_egress_pair(self, old: BucketState, st: BucketState,
                             primary: bool) -> None:
        """單一個體→{桶×出口} 拆對遷移（REQ-egress-dimension.md 第 1 項）。"""
        st.date = old.date
        st.daily_used = old.daily_used
        st.level = old.level
        st.open_until = old.open_until
        st.opened_at_wall = old.opened_at_wall
        st.give_up = old.give_up
        st.soft_open = old.soft_open
        st.soft_used_until = old.soft_used_until
        st.last_incident_wall = old.last_incident_wall
        st.last_incident_code = old.last_incident_code
        if primary:
            st.counters = dict(old.counters)
            st.violations = old.violations
        self.audit.emit("egress_pair_migrated", bucket=st.name,
                        from_bucket=old.name, level=st.level,
                        daily_used=st.daily_used, give_up=st.give_up,
                        primary=primary)

    def _page_reload_guard(self, pol: dict) -> bool:
        """Reject semantic changes while a page or page waiter is live."""
        keys = ("unit", "page_hard_cap", "child_inflight_cap", "page_lease_s",
                "max_page_waiters", "concurrency")
        for name, b in self.state.items():
            new = pol["buckets"].get(name)
            if new is None:
                if b.page_book and b.page_book.slots_used:
                    return False
                continue
            if any(b.cfg.get(k) != new.get(k) for k in keys):
                if ((b.page_book and b.page_book.slots_used)
                        or any(p.get("_phase") in ("page_open", "page_subresource")
                               for p in b.permits.values())
                        or self.wait_q.get(name)):
                    return False
        return True

    def _retire_bucket(self, name: str):
        """桶從政策消失：轉入退役帳簿、遣散其等待者（bucket_removed）。"""
        b = self.state.pop(name)
        b.retired = True
        b.retired_at_wall = time.time()
        self.retired[(name, b.generation)] = b
        for w in list(self.wait_q.get(name, ())):
            self._remove_waiter(w, "DENIED")
            w.result = self._deny_result(
                b, "bucket_removed", None,
                max(0.0, self._now() - w.arrived))
            self.audit.emit("gate_waiter_cancelled", bucket=name,
                            seq=w.seq, reason="bucket_removed")
        self.audit.emit("gate_bucket_retired", bucket=name,
                        generation=b.generation)
        self._notify()

    def _cancel_gate_disabled_waiters(self):
        """Cancel only surviving queues after a durable disable GEP.

        自備持鎖（RLock 可重入）：transition() 的啟動／直接呼叫路徑
        可能未持鎖，_notify 需持有條件鎖（引擎 A 同根教訓）。
        """
        with self._lock:
            now = self._now()
            for w in list(self.waiter_map.values()):
                if w.state != "WAITING" or w.bucket not in self.state:
                    continue
                b = self.state[w.bucket]
                self._remove_waiter(w, "CANCELLED")
                w.result = self._deny_result(b, "gate_disabled", 0.5,
                                             max(0.0, now - w.arrived))
                self.audit.emit("gate_waiter_cancelled", bucket=w.bucket,
                                seq=w.seq, reason="gate_disabled")
            self._notify()

    def _resolve_bucket(self, name):
        """名字→桶：現行世代優先，否則該名最新退役世代（late 結案∕重放）。"""
        b = self.state.get(name)
        if b is not None:
            return b
        best = None
        for (n, gen), bb in self.retired.items():
            if n == name and (best is None or gen > best):
                best = gen
                b = bb
        return b if best is not None else None

    def _adopt_unknown_bucket(self, name):
        """§9：重放遇到政策已刪名的 EV_ACQ → 合成退役世代接帳，
        permit 不孤兒（late complete 仍可結案）。

        dynamic 桶的 IP 實例例外（12-30）：政策名冊本就不含動態 IP 名，
        重放見其 EV_ACQ 屬正常开机延续 → 採**現役**個體接帳（帳本＝該 IP
        的日額與熔斷歷史隨 IP 終身，非政策生命週期），不得誤判退役。
        """
        if not isinstance(name, str):
            return None
        base = name.rsplit("@", 1)[0] if "@" in name else name
        dyn = False
        with self._lock:
            bcfg = (self.policy.get("buckets") or {}).get(base)
            if (bcfg and bcfg.get("egresses") == EGRESS_DYNAMIC
                    and "@" in name and EGRESS_ID_RE.match(name.split("@", 1)[1])):
                dyn = True
        gen = self._gen_used.get(name, 0) + 1
        self._gen_used[name] = gen
        b = BucketState(name, bcfg or {}, generation=gen)
        b.last_refill = self._now()
        if dyn:
            b.retired = False
            self.state[name] = b
            self.audit.emit("egress_instance_born", bucket=name,
                            reason="開機重放：dynamic 桶 IP 實例延續接帳")
            return b
        b.retired = True
        b.retired_at_wall = time.time()
        self.retired[(name, gen)] = b
        return b

    def _spawn_dynamic_instance(self, inst):
        """dynamic 桶：acquire 宣告新 IP 出口 → 就地立帳（Ed 12-30 IP 輪替制）。

        呼叫端須持鎖。僅當 inst 為 `dynamic基名@合法出口id` 才成立；
        世代上限沿用 MAX_GENERATIONS_PER_NAME（帳本爆炸的最後閘）。
        回 None ＝不成立（呼叫端續走 unknown_bucket 拒絕路徑）。
        """
        base, sep, egress = inst.rpartition("@")
        if not sep or not EGRESS_ID_RE.match(egress):
            return None
        bcfg = (self.policy.get("buckets") or {}).get(base)
        if not bcfg or bcfg.get("egresses") != EGRESS_DYNAMIC:
            return None
        if self._gen_used.get(inst, 0) + 1 > MAX_GENERATIONS_PER_NAME:
            raise RpcError("DENY_POLICY", "generation_cap",
                           f"出口實例 {inst!r} 世代數達上限")
        gen = self._gen_used.get(inst, 0) + 1
        self._gen_used[inst] = gen
        b = BucketState(inst, bcfg, generation=gen)
        b.last_refill = self._now()
        self.state[inst] = b
        self.audit.emit("egress_instance_born", bucket=inst,
                        reason="dynamic 桶：新出口 IP 首次領證，獨立立帳")
        return b

    def _closed_append(self, b: BucketState, rec: dict):
        """closed 進帳（附結案時刻、上限 CLOSED_CAP，擠出同步清索引）。"""
        # R1（外部覆核 12-21）：page_capability 是 bearer 秘密，絕不入
        # closed 帳∕快照檔。closed 唯一進帳點，在此統一剝除。
        rec.pop("page_capability", None)
        rec.setdefault("closed_at", time.time())
        b.closed.appendleft(rec)
        while len(b.closed) > CLOSED_CAP:
            ev = b.closed.pop()
            if self.permit_index.get(ev["permit_id"]) == (b.name, b.generation):
                self.permit_index.pop(ev["permit_id"], None)

    def _prune_closed_and_generations(self):
        """保留政策（§9）：closed 留 24h；空退役世代（無證∕無 closed）過
        保留期即整個移除 → 其後 permit 一律 unknown_permit。"""
        now_wall = time.time()
        for b in list(self.state.values()) + list(self.retired.values()):
            while (b.closed and b.closed[-1].get("closed_at", 0)
                   < now_wall - CLOSED_RETENTION_S):
                ev = b.closed.pop()
                if self.permit_index.get(ev["permit_id"]) == (b.name, b.generation):
                    self.permit_index.pop(ev["permit_id"], None)
        for key in list(self.retired):
            b = self.retired[key]
            if (not b.permits and not b.closed
                    and b.retired_at_wall is not None
                    and now_wall - b.retired_at_wall > CLOSED_RETENTION_S):
                self.retired.pop(key)
                self.audit.emit("gate_bucket_forgotten",
                                bucket=key[0], generation=key[1])

    def _install_effective_policy(self, pol: dict):
        """GEP 重放/reload 一律完整套用記錄的 effective 政策（提案 §8：
        只比哈希不足以重建；退役世代重建＝第 5 步）。"""
        self.policy = pol
        self._build_states()

    def default_lease(self) -> float:
        return float(self.policy["lease_s"])

    def _reload_override(self):
        """讀覆寫檔→驗證→生效；檔消失/到期/非法一律 fail-closed。
        錯誤只審計（每次 mtime 變更記一筆），不影響主循環。"""
        p = self.override_path
        if not p:
            return
        try:
            m = os.stat(p).st_mtime_ns
        except OSError:
            self.budget_override = None          # 檔被移除＝收回
            self._ovr_mtime = 0
            return
        if m == self._ovr_mtime:
            return
        self._ovr_mtime = m
        try:
            with open(p, encoding="utf-8") as fh:
                raw = json.load(fh)
            err = None
        except (OSError, ValueError) as e:
            raw, err = None, f"讀檔失敗：{e}"
        if err is None:
            self.budget_override, err = budget_override_validate(
                raw, self.policy["buckets"])
        if err:
            self.budget_override = None
            self.audit.emit("budget_override_rejected", file=str(p),
                            error=err)
            return
        o = self.budget_override
        if o is None:
            return                             # 防禦：驗證回空一律視同未生效
        self.audit.emit("budget_override_loaded", bucket=o["bucket"],
                        extra_daily=o["extra_daily"], until=o["until"],
                        reason=o["reason"])

    def _effective_daily(self, b) -> "int | None":
        """當日有效日額＝反饋值＋人工放額（有效時）。放額只抬「日額」
        這一閘；rate／人類間隔／熔斷／併發一律不動。"""
        d = _eff_daily(b)
        o = self.budget_override
        if o is None:
            return d
        if time.time() >= o["until"]:
            self.budget_override = None          # 到期自清，不等檔案重讀
            return d
        if d is not None and b.base == o["bucket"]:
            return d + o["extra_daily"]
        return d

    def daily_override(self, params: dict) -> dict:
        """人工放額（Ed 鐵律 12-31）：設定／收回 <state-dir>/
        budget_override.json，驗證通過立即生效＋落盤＋審計。
        {bucket, extra_daily, until, reason} 或 {disable: true}。"""
        with self._lock:
            self.reload_if_changed()
            if not self.override_path:
                raise RpcError(
                    "DENY_POLICY", "override_no_state_dir",
                    "人工放額需 state-dir（重啟續存＋審計可追），"
                    "未設定時不啟用記憶體版")
            if params.get("disable") is True:
                try:
                    os.remove(self.override_path)
                except OSError:
                    pass
                self.budget_override = None
                self._ovr_mtime = 0
                self.audit.emit("budget_override_removed")
                return {"override": None}
            raw = {"enabled": True, "bucket": params.get("bucket"),
                   "extra_daily": params.get("extra_daily"),
                   "until": params.get("until"),
                   "reason": params.get("reason")}
            o, err = budget_override_validate(raw, self.policy["buckets"])
            if err:
                raise RpcError("DENY_POLICY", "override_invalid", err)
            tmp = self.override_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(raw, fh, ensure_ascii=False)
            os.replace(tmp, self.override_path)
            try:
                self._ovr_mtime = os.stat(
                    self.override_path).st_mtime_ns
            except OSError:
                self._ovr_mtime = 0
            self.budget_override = o
            self.audit.emit("budget_override_set", bucket=o["bucket"],
                            extra_daily=o["extra_daily"],
                            until=o["until"], reason=o["reason"])
            return {"override": o}

    def reload_if_changed(self, force_audit=False):
        self._reload_override()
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
            if (explicit_server(self.policy_path) != self._server_explicit
                    or pol["server"] != self._server_runtime):
                # 兩層都要比：①顯式 server 段被編輯＝直接重啟要求；
                # ②effective server 與啟動實際分配不同＝進程資源撐不住
                # （R1：熱啟用閘会把預設 64/128 推成 280/640，顯式段兩
                # 邊都缺席、舊檢查漏判，policy_get 報的容量變成謊言）。
                # 舊註解仍成立：只比正規化視圖會把「只改閘」誤判——所以
                # ①用顯式視圖、②用「對比實際分配」而非對比舊正規化值。
                self._mtime = m
                self.audit.emit("policy_reload_failed", code="restart_required",
                                detail="server capacity changes require restart")
                return
            if not self._page_reload_guard(pol):
                self._mtime = m
                self.audit.emit("policy_reload_failed", code="page_sessions_active",
                                detail="drain page sessions before changing page mode")
                return
            gate_cfg = pol.get("egress_gate")
            if gate_cfg is not None and isinstance(self.store, NullStore):
                # 提案 §8：啟用閘需持久層；運行中才冒出閘＝配置錯誤，整檔拒收
                self._mtime = m
                self.audit.emit("policy_reload_failed",
                                detail="啟用出口閘需 state-dir：政策未套用")
                return
            if (isinstance(self.store, StateStore)
                    and (self.gate.enabled or gate_cfg is not None)):
                # 5C staged 熱重載（提案 §8）：intent → GEP(fsync) → 可見
                # 轉換 → 清 intent。先驗上限，超限連 intent 都不寫。
                if (self.gate.enabled and gate_cfg is not None
                        and sha == self.policy_hash
                        and self.gate.policy_sha256 == canonical_sha256(pol)):
                    self._mtime = m   # 檔被重寫但內容相同：不白推進代
                    return
                try:
                    self._check_generation_caps(pol)
                    action = ("disable" if gate_cfg is None
                              else "enable" if not self.gate.enabled
                              else "reload")
                    post = None
                    if action == "enable":
                        post = float(gate_cfg["burst"])
                    elif action == "reload":
                        self.gate.refill()
                        tok = self.gate.tokens
                        post = min(float(gate_cfg["burst"]),
                                   tok if tok is not None else 0.0)
                    # GEP/intent 一律記完整 canonical 哈希（與開機矩陣同基準；
                    # self.policy_hash 維持 policy_load 8 字元＝API 契約）
                    self.store.transition(self, action,
                                          sha256=canonical_sha256(pol),
                                          effective=pol, post_tokens=post)
                except StateError as e:
                    # 模糊寫入由 transition fail-closed（journal_ok=False）；
                    self.audit.emit("policy_reload_failed", detail=str(e))
                    if e.code in ("io", "corrupt") or not self.store.journal_ok:
                        raise
                    return
                except ValueError as e:
                    self.audit.emit("policy_reload_failed", detail=str(e))
                    return
                self.policy_hash = sha
                self._mtime = m
                return
            old_pol, old_sha = self.policy, self.policy_hash
            self.policy, self.policy_hash, self._mtime = pol, sha, m
            try:
                self._build_states()
            except StateError as e:
                # 世代超限等驗證失敗：現行政策不動（提案 §9）
                self.policy, self.policy_hash = old_pol, old_sha
                self.audit.emit("policy_reload_failed", detail=str(e))
                return
            self.audit.emit("policy_reload", policy_hash=sha)

    # ---------- 週期回收 ----------
    def _reaper_loop(self):
        while not self._reaper_stop.wait(1.0):
            with self._lock:
                self._reap_all()
                self._prune_closed_and_generations()   # §9 保留政策
                self.store.compact_check(self)   # H0-02：壓實閘門（設計稿閾值）
                self._notify()                   # 租約回收＝資格變更

    def _reap_all(self):
        now = self._now()          # l0.2：租約期限與調度同基準（可注入假時鐘）
        for b in list(self.state.values()) + list(self.retired.values()):
            if b.page_book is not None:
                for page_id in b.page_book.reap():
                    self.audit.emit("page_orphan", bucket=b.name,
                                    page_id=page_id)
            expired = [pid for pid, p in b.permits.items() if p["_deadline"] <= now]
            for pid in expired:
                p = b.permits.pop(pid)
                if p.get("_phase", "per_request") == "per_request":
                    b.active -= 1
                elif b.page_book is not None:
                    b.page_book.settle(p.get("_page_id"), pid)
                b.violations += 1
                self._closed_append(b, {"permit_id": pid, "bucket": b.name,
                                        "probe": p["probe"], "reaped": True,
                                        "settled": False,
                                        "trace_id": p.get("trace_id")})
                if p["probe"]:
                    b.probe_outstanding = False
                    b.active_probe_id = None
                self.audit.emit("lease_expired", bucket=b.name, permit_id=pid,
                                trace_id=p.get("trace_id"))
                if p.get("_phase") == "page_subresource":
                    self.audit.emit("subresource_lease_expired", bucket=b.name,
                                    page_id=p.get("_page_id"), permit_id=pid)
                self.store.append(EV_LXP, b=b.name, id=pid, pr=bool(p["probe"]))

    # ---------- 核心：acquire ----------
    def acquire(self, bucket: str, op: str, timeout_s: float = 0.0,
                trace_id: str | None = None, host: str | None = None,
                page_id: str | None = None, phase: str | None = None,
                context_id: str | None = None,
                top_target_id: str | None = None,
                page_capability: str | None = None,
                egress: str | None = None) -> dict:
        if not isinstance(bucket, str):
            raise RpcError("DENY_POLICY", "bad_params", "bucket 需為字串")
        if op is not None and not isinstance(op, str):
            raise RpcError("DENY_POLICY", "bad_params", "op 需為字串或 None")
        if (isinstance(timeout_s, bool)
                or not isinstance(timeout_s, (int, float))
                or not math.isfinite(timeout_s)
                or timeout_s < 0 or timeout_s > 3600):
            raise RpcError("DENY_POLICY", "bad_params", "timeout_s 需為 0~3600 的數字")
        if trace_id is not None and not isinstance(trace_id, str):
            raise RpcError("DENY_POLICY", "bad_params", "trace_id 需為字串或 None")
        phase = phase or "per_request"
        if phase not in ("per_request", "page_open", "page_subresource",
                         "page_reload"):
            raise RpcError("DENY_POLICY", "bad_params", "invalid phase")
        if phase == "per_request" and any(x is not None for x in
                (page_id, context_id, top_target_id, page_capability)):
            raise RpcError("DENY_POLICY", "bad_params", "unexpected page fields")
        if egress is not None and not isinstance(egress, str):
            raise RpcError("DENY_POLICY", "bad_params", "egress 需為字串或 None")
        if phase != "per_request" and (not isinstance(page_id, str)
                or not isinstance(context_id, str)
                or not isinstance(top_target_id, str)
                or (phase in ("page_subresource", "page_reload")
                    and not isinstance(page_capability, str))
                or (phase == "page_open" and page_capability is not None)):
            raise RpcError("DENY_POLICY", "bad_params", "invalid page fields")
        self.reload_if_changed()
        # L0-1（12-18 外部覆核）：域名冊非空＝強制域。客戶端（唯一管道道）
        # 在本地硬閘；daemon 為防衛縱深——凡領證自報 host，host 必須在冊且
        # 映射到所請求的桶。不附 host 的 acquire 是內部 API 相容路徑（同 uid
        # 的本地進程本就能繞道直連，硬拒只誤傷排程∕測試，換不来安全）；
        # 嚴格性由客戶端∕governor 層保證（SPEC §9，單機單使用者威脅模型）。
        if isinstance(host, str):
            host = host.lower().strip() or None
        elif host is not None:
            raise RpcError("DENY_POLICY", "bad_params", "host 需為字串或 None")
        with self._lock:
            domains = dict(self.policy.get("domains") or {})
        if domains and host:
            mapped = _match_domain(domains, host)
            if mapped is None:
                raise RpcError("DENY_POLICY", "host_not_allowlisted",
                               f"{host!r} 不在域名冊，拒絕領證")
            if mapped != bucket:
                raise RpcError("DENY_POLICY", "host_bucket_mismatch",
                               f"域名冊把 {host!r} 映射到 {mapped!r}，"
                               f"與請求桶 {bucket!r} 不符")
        # ---- 出口維度 B 案：基名 × 宣告出口 → 實例鍵（REQ-egress-dimension.md）----
        # 宣告出口的桶：出口未宣告 → 落政策宣告清單首位（延續原單一個體身分），
        # 審計留痕；宣告未開放出口 → fail-closed 拒絕。未宣告的桶帶 egress → 拒
        # （歸屬擱置是 Ed 裁示，不接受運行時擅自貼標）。
        if isinstance(bucket, str):
            with self._lock:
                bcfg = (self.policy.get("buckets") or {}).get(bucket)
            if bcfg and bcfg.get("egresses"):
                egresses = bcfg["egresses"]
                if egresses == EGRESS_DYNAMIC:
                    # IP 輪替制（Ed 12-30）：出口身分＝客戶端宣告的實際 IP 指紋，
                    # 每顆 IP 獨立帳本（日額/節拍/熔斷/審計各自成立）。名稱須過
                    # 格式閘（防帳本爆炸/注入）；未宣告者落預設實例（舊帳延續）。
                    if egress is None:
                        egress = EGRESS_DYNAMIC_DEFAULT
                        self.audit.emit("egress_defaulted",
                                        bucket=f"{bucket}@{egress}",
                                        reason="dynamic 桶：客戶端未宣告出口")
                    elif not EGRESS_ID_RE.match(egress):
                        raise RpcError("DENY_POLICY", "unknown_egress",
                                       f"出口識別不合法 {egress!r}"
                                       f"（須符合 ^[A-Za-z0-9][A-Za-z0-9._-]"
                                       f"{{0,63}}$）")
                elif egress is None:
                    egress = egresses[0]
                    self.audit.emit("egress_defaulted",
                                    bucket=f"{bucket}@{egress}",
                                    reason="客戶端未宣告出口")
                elif egress not in egresses:
                    raise RpcError("DENY_POLICY", "unknown_egress",
                                   f"桶 {bucket!r} 未開放出口 {egress!r}"
                                   f"（宣告：{egresses}）")
                bucket = f"{bucket}@{egress}"
            elif egress is not None:
                raise RpcError("DENY_POLICY", "egress_not_allowed",
                               f"桶 {bucket!r} 未宣告出口維度，不得帶 egress 參數")
        now0 = self._now()
        deadline = now0 + timeout_s
        with self.cond:
            b = self.state.get(bucket)
            if b is None:
                b = self._spawn_dynamic_instance(bucket)   # dynamic 桶新 IP 就地立帳
            if b is None:
                raise RpcError("DENY_POLICY", "unknown_bucket",
                               f"未註冊的桶 {bucket!r}")
            if phase != "per_request" and b.page_book is None:
                raise RpcError("DENY_POLICY", "page_unit_not_enabled",
                               "bucket is not in page mode")
            page_key = None
            if phase != "per_request":
                try:
                    page_key = PageKey(page_id, bucket, b.generation,
                                       context_id, top_target_id)
                except ValueError as exc:
                    raise RpcError("DENY_POLICY", "bad_params",
                                   "invalid page binding") from exc
            if self._draining:
                # 優美關機進行中：不排隊、即刻拒（提案 §3 終態表）
                return self._deny_result(b, "daemon_shutdown", 0.5, 0.0)
            self._reap_all()
            self._rollover(b)
            deny = self._prechecks(b)          # 硬阻断：排隊前即時拒
            if deny:
                return self._deny(b, deny, now0)

            # ---- 統一調度路徑（l0.2）：閘僅影響全域扣帳，不是第二套等待機制
            budget_out = self._scheduler_pass(self._now())
            deny = self._prechecks(b)
            if deny:
                return self._deny(b, deny, now0)
            # The bounded pass may have left an older eligible round behind.
            # A different bucket with an empty FIFO must not bypass it.
            older_ready = (budget_out and self.gate.enabled
                           and self.waiters_total > 0
                           and self.gate.can_grant(self._now())
                           and any(self._locally_eligible(name, self._now())
                                   for name, q in self.wait_q.items() if q))
            if self.wait_q.get(bucket) or older_ready:
                reason, retry_after = "queued_ahead", 0.5
            else:
                d = self._try_issue(b, op, trace_id, phase, page_key,
                                    page_capability, host=host)
                if d.get("permit"):
                    return self._publish(d, b, op, trace_id, now0)
                reason, retry_after = d["wait"]
                if phase != "per_request" and reason not in (
                        "rate_exhausted", "no_slot", "child_wait_for_slot",
                        "global_rate_exhausted", "queued_ahead"):
                    return self._deny(b, (reason, retry_after), now0)
                if timeout_s > 0 and reason == "no_page_slot":
                    # 頁槽只由 close／租約到期釋放（pageunit 本體），本設計
                    # 的等待路徑（heartbeat/expire/notify）全為 per_request
                    # 而設——頁相排隊無人喚醒（12-29 試修回退：改讓頁相
                    # no_page_slot 秒退＋retry_after 到點可重試，由呼叫端
                    # 顯式重試，與 child_wait_for_slot 的排隊設計不同類）。
                    return self._deny(b, (reason, retry_after), now0)
                if budget_out and reason in ("rate_exhausted", "no_slot",
                                             "global_rate_exhausted"):
                    reason = "queued_ahead"    # 較老合格輪次尚在
            if timeout_s == 0:
                return self._deny(b, (reason, retry_after), now0)
            g = self.policy.get("egress_gate") or {}
            cap_total = int(g.get("max_waiters_total", 256))
            cap_bucket = int(g.get("max_waiters_per_bucket", 32))
            if self.gate.enabled and (
                    self.waiters_total >= cap_total
                    or len(self.wait_q.get(bucket, ())) >= cap_bucket):
                return self._deny(b, ("queue_full", 0.5), now0)
            if b.page_book is not None and len(self.wait_q.get(bucket, ())) >= int(
                    b.cfg["max_page_waiters"]):
                return self._deny(b, ("queue_full", 0.5), now0)
            w = self._enqueue(b, op, trace_id, deadline,
                              phase=phase, page_key=page_key,
                              page_capability=page_capability,
                              wait=(reason, retry_after))
            self._notify()
        # ---- 等待迴圈：醒來只讀終態，不二次發證 ----
        try:
            while True:
                with self.cond:
                    if w.state == "GRANTED":
                        return w.result
                    if w.state in ("TIMED_OUT", "CANCELLED", "DENIED"):
                        return w.result
                    now = self._now()
                    if now >= deadline:
                        return self._expire_waiter(w, now)
                    if self._scheduler_pass(now):
                        continue               # ready 續跑：跳過沉睡
                    if w.state != "WAITING":
                        # 本輪 pass 已讓我達終態（發證∕遣散∕到期）：
                        # pass 回值只代表「預算用盡」，不含終態資訊，
                        # 必須重讀狀態再決定沉睡，否則發證要拖到
                        # 下次喚醒才送回（孤等候者情境拖到期限）。
                        continue
                    self.cond.wait(self._next_wake(now))
        finally:
            with self.cond:
                if w.state == "WAITING":
                    self._remove_waiter(w, "CANCELLED")
                    self._notify()

    # ---------- l0.2 調度器（提案 §5/§6） ----------
    READY_TO_CONTINUE = True
    NO_READY_WORK = False

    def _notify(self):
        self.cond.notify_all()

    def _scheduler_pass(self, now):
        """有界 pass：≤64 發證∕≤512 拜訪。回 True=預算用盡須續跑。

        自備持鎖（RLock 可重入）：測試與外部排程器可直接呼叫。
        """
        with self._lock:
            return self._scheduler_pass_locked(now)

    def _scheduler_pass_locked(self, now):
        if self.waiters_total == 0:
            return self.NO_READY_WORK
        self._reap_all()
        if not self.gate.enabled:
            self._refresh_soft_reasons(now)   # 守舊：到期要用「最新」最後理由
        self._expire_due(now)
        self._deny_queued_hard_blocks(now)
        if not self.gate.enabled:
            return self._fifo_pass_disabled(now)
        self.gate.refill(now)
        grants = visits = 0
        no_grant_visits: set = set()
        while (self.gate.tokens is not None and self.gate.tokens >= 1.0
               and self.waiters_total):
            if grants == 64 or visits == 512:
                return self.READY_TO_CONTINUE
            if self.active_bucket is None:
                j = self._next_nonempty_after(no_grant_visits)
                if j is None:
                    break                      # 整環零進展：等未來事件
                self.active_bucket = j
                self.remaining_quantum = self._weight(j)
            j = self.active_bucket
            visits += 1
            q = self.wait_q.get(j)
            candidate = None
            if q:
                candidate = q[0]
                if self.state[j].page_book is not None:
                    candidate = next((w for w in q
                                      if self._locally_eligible(j, now, w)),
                                     candidate)
            if not q or not self._locally_eligible(j, now, candidate):
                self.remaining_quantum = 0     # 不合格∕空隊：丟棄餘下量子
                self._finish_visit(j)
                no_grant_visits.add(j)
                continue
            w = candidate
            if now >= w.deadline:
                self._expire_waiter(w, now)    # 期限與發證同輪：期限贏
                continue
            self._commit_grant(w, now)
            self.remaining_quantum -= 1
            grants += 1
            no_grant_visits.clear()
            if (self.remaining_quantum == 0 or not self.wait_q.get(j)
                    or not self._locally_eligible(j, now)):
                self.remaining_quantum = 0
                self._finish_visit(j)
        return self.NO_READY_WORK

    def _ring(self):
        return sorted(self.state)              # 穩定 (name) 序；世代＝第 5 步

    def _next_nonempty_after(self, exclude):
        ring = self._ring()
        if not ring:
            return None
        start = 0
        if self.cursor in ring:
            start = ring.index(self.cursor) + 1
        for k in range(len(ring)):
            name = ring[(start + k) % len(ring)]
            if self.wait_q.get(name) and name not in exclude:
                return name
        return None

    def _finish_visit(self, j):
        self.cursor = j
        self.active_bucket = None
        self.remaining_quantum = 0

    def _weight(self, name):
        b = self.state.get(name)
        return max(1, int((b.cfg if b else {}).get("gate_weight", 1)))

    def _fifo_pass_disabled(self, now):
        """停用閘（l0.1 守舊語意）：逐桶 FIFO 發證，無全局水、無 DRR。
        仍在等待者機制內——關機遣散∕喚醒∕期限終態與啟用閘同一套。"""
        grants = 0
        progressed = True
        while progressed and self.waiters_total and grants < 64:
            progressed = False
            for j in sorted(self.wait_q):
                q = self.wait_q.get(j)
                if not q:
                    continue
                # Page-mode children may pass an older rate-blocked page-open;
                # request-mode buckets retain their exact legacy FIFO.
                w = q[0]
                if self.state[j].page_book is not None:
                    w = next((candidate for candidate in q
                              if self._locally_eligible(j, now, candidate)), w)
                if now >= w.deadline:
                    self._expire_waiter(w, now)
                    progressed = True
                    continue
                if self._locally_eligible(j, now, w):
                    self._commit_grant(w, now)
                    grants += 1
                    progressed = True
                else:
                    r = self._soft_reason(j, now, w)
                    if r is not None:
                        w.last_reason, w.last_retry = r
        return self.NO_READY_WORK

    def _refresh_soft_reasons(self, now):
        """停用閘：每輪把桶的最新軟性理由蓋到該桶所有等待者。

        l0.1 是每人每 0.02s 輪詢一次拿到最新理由；統一調度後改成
        桶級一次計算∕全隊套用，語意相同（到期報最後理由）。"""
        by_bucket: dict = {}
        for w in self.waiter_map.values():
            if w.state == "WAITING":
                by_bucket.setdefault(w.bucket, []).append(w)
        for name, ws in by_bucket.items():
            for w in ws:
                r = self._soft_reason(name, now, w)
                if r is not None:
                    w.last_reason, w.last_retry = r

    def _soft_reason(self, name, now, w=None):
        """頭部等待者的最新軟性理由（硬阻断由 _deny_queued_hard_blocks 處理）。"""
        b = self.state.get(name)
        if b is None or self._prechecks(b) is not None:
            return None
        if w is None:
            q = self.wait_q.get(name)
            w = q[0] if q else None
        if w is not None and w.phase in ("page_subresource", "page_reload"):
            try:
                b.page_book.precheck_child(w.page_key, "precheck",
                                           w.page_capability,
                                           enforce_hard_cap=(w.phase != "page_reload"))
            except PageUnitError as exc:
                return exc.code, 0.05
            return None
        if b.tokens < 1.0:
            rate = float(b.cfg["rate_per_min"]) / 60.0
            ra = (1.0 - b.tokens) / rate if rate > 0 else 0.5
            return "rate_exhausted", max(0.001, ra)
        pw = self._pacing_wait(b, now)
        if pw > 0:
            return "rate_exhausted", max(0.001, pw)
        page_slots = b.page_book.slots_used if b.page_book else 0
        if b.active + page_slots >= int(b.cfg["concurrency"]):
            est = float(self.policy.get("lease_s", 3.0))
            if b.permits:
                try:
                    est = max(0.001, min(p["_deadline"] for p in b.permits.values())
                              - now)
                except KeyError:
                    pass
            return "no_slot", est
        return None

    def _locally_eligible(self, name, now, w=None):
        b = self.state.get(name)
        if b is None:
            return False
        self._rollover(b)
        if self._prechecks(b) is not None:
            return False
        if w is None:
            q = self.wait_q.get(name)
            w = q[0] if q else None
        if w is not None and w.phase in ("page_subresource", "page_reload"):
            try:
                b.page_book.precheck_child(w.page_key, "precheck",
                                           w.page_capability,
                                           enforce_hard_cap=(w.phase != "page_reload"))
                return True
            except PageUnitError:
                return False
        burst = float(b.cfg["burst"])
        rate = float(b.cfg["rate_per_min"]) / 60.0
        b.tokens = min(burst, b.tokens + max(0.0, now - b.last_refill) * rate)
        b.last_refill = now
        page_slots = b.page_book.slots_used if b.page_book else 0
        return (b.tokens >= 1.0 and (b.active + page_slots
                < int(b.cfg["concurrency"]))
                and self._pacing_wait(b, now) <= 0)

    def _enqueue(self, b, op, trace_id, deadline, wait=None,
                 phase="per_request", page_key=None, page_capability=None):
        self._seq += 1
        w = Waiter(self._seq, b.name, op, trace_id, deadline, self._now(),
                   last_reason=None if wait is None else wait[0],
                   last_retry=None if wait is None else wait[1],
                   phase=phase, page_key=page_key,
                   page_capability=page_capability)
        self.wait_q.setdefault(b.name, deque()).append(w)
        self.waiter_map[w.seq] = w
        import bisect
        bisect.insort(self.heap, (w.deadline, w.seq))
        self.waiters_total += 1
        return w

    def _remove_waiter(self, w, state):
        q = self.wait_q.get(w.bucket)
        if q and w in q:
            q.remove(w)
        self.waiter_map.pop(w.seq, None)
        self.waiters_total -= 1
        self._heap_stale += 1
        w.state = state

    def _expire_due(self, now):
        while self.heap and self.heap[0][0] <= now:
            _, seq = self.heap.pop(0)
            w = self.waiter_map.get(seq)
            if w is None:
                self._heap_stale -= 1
                continue
            if w.state == "WAITING":
                self._expire_waiter(w, now)
        if self._heap_stale > 2 * max(1, len(self.waiter_map)):
            self.heap = [(v.deadline, v.seq) for v in self.waiter_map.values()]
            import heapq as _h
            _h.heapify(self.heap)
            self._heap_stale = 0

    def _expire_waiter(self, w, now):
        b = self.state.get(w.bucket)
        self._remove_waiter(w, "TIMED_OUT")
        legacy = (not self.gate.enabled) and w.last_reason
        reason = legacy or "wait_timeout"
        retry_after = w.last_retry if legacy else 0.5
        w.result = self._deny_result(b, reason, retry_after,
                                     max(0.0, now - w.arrived))
        self.audit.emit("gate_waiter_timed_out", bucket=w.bucket,
                        seq=w.seq, reason=reason,
                        waited_s=round(max(0.0, now - w.arrived), 3))
        self._notify()
        return w.result

    def _deny_queued_hard_blocks(self, now):
        for w in list(self.waiter_map.values()):
            if w.state != "WAITING":
                continue
            b = self.state.get(w.bucket)
            if b is None:
                self._remove_waiter(w, "DENIED")
                w.result = self._deny_result(None, "bucket_removed", None,
                                             max(0.0, now - w.arrived))
                continue
            self._rollover(b)
            hard = self._prechecks(b)
            if hard is None and w.phase in ("page_subresource", "page_reload"):
                try:
                    b.page_book.precheck_child(w.page_key, "precheck",
                                               w.page_capability,
                                               enforce_hard_cap=(w.phase != "page_reload"))
                except PageUnitError as exc:
                    if exc.code != "child_wait_for_slot":
                        hard = (exc.code, 0.0)
            if hard is None and w.phase == "page_open":
                try:
                    b.page_book.precheck_open(w.page_key, "precheck")
                except PageUnitError as exc:
                    if exc.code != "no_page_slot":
                        hard = (exc.code, 0.0)
            if hard:
                self._remove_waiter(w, "DENIED")
                w.result = self._deny_result(b, hard[0], hard[1],
                                             max(0.0, now - w.arrived))

    def _commit_grant(self, w, now):
        b = self.state[w.bucket]
        self._remove_waiter(w, "GRANTED")
        try:
            if b.page_book is not None:
                decision = self._try_issue(b, w.op, w.trace_id, w.phase,
                                           w.page_key, w.page_capability)
                if "permit" not in decision:
                    raise StateError("corrupt", "page waiter lost eligibility")
                permit = decision["permit"]
            else:
                permit = self._issue(b, w.op, w.trace_id, probe=False)
        except Exception:
            # 寫帳失敗：不發布證、原封回隊，向上抛（fail-closed）
            w.state = "WAITING"
            self.wait_q.setdefault(w.bucket, deque()).appendleft(w)
            self.waiter_map[w.seq] = w
            self.waiters_total += 1
            self._notify()
            raise
        w.result = {"permit": {k: v for k, v in permit.items()
                               if not k.startswith("_")}}
        self.audit.emit("acquire_ok", bucket=b.name, op=w.op,
                        trace_id=w.trace_id,
                        permit_id=w.result["permit"]["permit_id"],
                        probe=False,
                        waited_s=round(max(0.0, now - w.arrived), 3))
        self.audit.emit("gate_granted", bucket=w.bucket, seq=w.seq,
                        epoch=self.gate.epoch,
                        post_tokens_fx=fx(self.gate.tokens or 0.0))
        self._notify()

    def _publish(self, d, b, op, trace_id, t0):
        """直接發證路徑的统一出口（不外洩 _deadline）。"""
        pub = {"permit": {k: v for k, v in d["permit"].items()
                          if not k.startswith("_")}}
        self.audit.emit("acquire_ok", bucket=b.name, op=op, trace_id=trace_id,
                        permit_id=pub["permit"]["permit_id"],
                        probe=pub["permit"]["probe"],
                        waited_s=round(max(0.0, self._now() - t0), 3))
        return pub

    def _deny_result(self, b, reason, retry_after, waited_s):
        """已有桶∕無桶的純拒答构造（副作用由呼叫端負責）。"""
        protected = bool(b.cfg["protected"]) if b is not None else False
        if b is not None:
            b.counters["denied"] += 1
        retry_after = _retry_hint(retry_after)
        self.audit.emit("acquire_deny", bucket=(b.name if b else "?"),
                        reason=reason,
                        retry_after_s=retry_after,
                        waited_s=round(waited_s, 3))
        try:
            self.store.append(EV_DEN, b=(b.name if b else "?"), r=reason,
                              **self._gate_snap())
        except StateError:
            raise
        return {"deny": {"reason": reason, "retry_after_s": retry_after,
                         "protected": protected,
                         "waited_s": round(waited_s, 3)}}

    def _next_wake(self, now):
        """只排**嚴格未來且有用**的事件；無用事件不排零延遲全域補水。"""
        cands = []
        if self.heap:
            cands.append(self.heap[0][0])      # 最早 WAITING 期限
        if self.gate.enabled:
            burst = float(self.gate.burst or 0)
            tok = self.gate.tokens
            if tok is not None and tok < burst and self.gate.rate_per_min:
                s = self.gate.seconds_to_next(now)
                if s > 0:
                    cands.append(now + s)
        for name in {w.bucket for w in self.waiter_map.values()
                     if w.state == "WAITING"}:
            b = self.state.get(name)
            if b is None:
                continue
            self._rollover(b)
            burst_b = float(b.cfg["burst"])
            rate = float(b.cfg["rate_per_min"]) / 60.0
            if b.tokens < burst_b and rate > 0:
                cands.append(now + (1.0 - b.tokens) / rate
                             if b.tokens < 1.0 else now)
            if b.active:
                cands.append(min(p["_deadline"] for p in b.permits.values()))
            if b.open_until is not None:
                cands.append(b.open_until)
            if b.next_grant_at is not None and b.next_grant_at > now:
                cands.append(b.next_grant_at)   # 人類間隔／休息到期準時回場
            _d = self._effective_daily(b)
            if _d and b.daily_used >= _d:
                cands.append(now + _seconds_to_midnight())
        future = [c for c in cands if c > now]
        if not future:
            return 0.05                          # 防護性重算（正常不可達）
        return max(0.001, min(min(future) - now, 3600.0))

    # ---------- l0.2 gate_state()（唯讀，不改餘額水位） ----------
    def gate_state(self) -> dict:
        with self._lock:
            g = self.gate
            now = self._now()
            projected = g.peek_tokens(now)
            active_visit = None
            if g.enabled and self.active_bucket is not None:
                active_visit = {"bucket": self.active_bucket,
                                "remaining_quantum": self.remaining_quantum}
            return {
                "enabled": g.enabled, "epoch": g.epoch,
                "rate_per_min": g.rate_per_min, "burst": g.burst,
                "tokens": projected, "denied": g.denied,
                "waiters_total": self.waiters_total if g.enabled else 0,
                "waiters": ({k: len(v) for k, v in self.wait_q.items()}
                            if g.enabled else {}),
                "cursor_bucket": self.cursor if g.enabled else None,
                "active_visit": active_visit,
                "journal_ok": self.store.journal_ok,
                "observed_at_wall_s": round(time.time(), 3),
            }

    def _rollover(self, b: BucketState):
        today = _today()
        if b.date != today:
            b.date = today
            b.daily_used = 0

    def _prechecks(self, b: BucketState):
        """回傳 (reason, retry_after_s) 表拒絕；None 表可繼續。"""
        now = self._now()
        if b.open_until is not None:
            if ((b.cfg["protected"] and not b.soft_open) or b.give_up):
                # fail-closed／到頂：一律無倒數，等人工 breaker_reset（H1-02）。
                # 唯一例外（Ed 12-26 兩級制）：板凳級軟熔斷即使 protected 也開放
                # 倒數＋半開探測——「見一次 403 就自我降速」不等於整天停擺。
                return ("breaker_open", -1.0)
            if now < b.open_until:
                return ("breaker_open", b.open_until - now)
            if b.probe_outstanding:
                return ("breaker_open", 0.5)   # 探測證在途，其餘一律候診
        _d = self._effective_daily(b)
        if _d and b.daily_used >= _d:
            return ("daily_budget", _seconds_to_midnight())
        return None

    def _try_issue(self, b: BucketState, op: str, trace_id,
                   phase="per_request", page_key=None,
                   page_capability=None, host=None) -> dict:
        now = self._now()
        half_open_probe = (b.open_until is not None and now >= b.open_until
                           and (not b.cfg["protected"] or b.soft_open)
                           and not b.give_up)
        reload_pending = False
        if phase == "page_reload":
            # (b) 語意（Ed 12-21）：同址重載續用同頁，hard cap 按一次文件
            # 載入重設計數。R2（外部覆核 12-21）：check／commit 拆分——
            # 先做無副作用擁有者校驗，重設與稽核延後到 child 槽∕全域閘
            # 准入之後；被拒的重載不得解鎖 cap、稽核不得說謊。
            try:
                b.page_book.check_reload(page_key, page_capability)
            except PageUnitError as exc:
                return {"wait": (exc.code, 0.0)}
            reload_pending = True
            phase = "page_subresource"
        if phase == "page_subresource":
            try:
                b.page_book.precheck_child(page_key, uuid.uuid4().hex,
                                           page_capability,
                                           enforce_hard_cap=not reload_pending)
            except PageUnitError as exc:
                if exc.code == "child_wait_for_slot":
                    return {"wait": (exc.code, 0.05)}
                if exc.code == "page_hard_cap":
                    self.audit.emit("page_hard_cap", bucket=b.name,
                                    page_id=page_key.page_id)
                return {"wait": (exc.code, 0.0)}
            # A verified child is exempt from the bucket page token only.
            # The global gate still charges every actual HTTP request.
            if self.gate.enabled and not self.gate.can_grant(now):
                return {"wait": ("global_rate_exhausted",
                                 self.gate.seconds_to_next(now))}
            if reload_pending:
                # 准入的重載：同一把 governor 鎖內恰好重設一次，成功才稽核
                b.page_book.commit_reload(page_key)
                self.audit.emit("page_document_reload", bucket=b.name,
                                page_id=page_key.page_id)
            if half_open_probe:
                b.probe_outstanding = True
                self.audit.emit("breaker_half_open", bucket=b.name)
            permit = self._issue(b, op, trace_id, probe=half_open_probe,
                                 phase=phase, page_key=page_key,
                                 page_capability=page_capability, host=host)
            if half_open_probe:
                b.active_probe_id = permit["permit_id"]
                self.store.append(EV_BRK, b=b.name, ev="halfopen",
                                  ap=permit["permit_id"])
            return {"permit": permit}
        if phase == "page_open":
            try:
                b.page_book.precheck_open(page_key, "precheck")
            except PageUnitError as exc:
                return {"wait": (exc.code, 0.05)}
        # H1-05 拒證分階段：全局令牌在桶令牌/探測名額之前（SPEC §6.7.3）。
        # 全局無水時不設探測旗、不扣桶令牌——探測名額不白耗。
        if self.gate.enabled and not self.gate.can_grant(now):
            return {"wait": ("global_rate_exhausted",
                             self.gate.seconds_to_next(now))}
        if half_open_probe:
            if phase == "page_open":
                rate = b.cfg["rate_per_min"] / 60.0
                b.tokens = min(float(b.cfg["burst"]),
                               b.tokens + max(0.0, now - b.last_refill) * rate)
                b.last_refill = now
                if b.tokens < 1.0:
                    return {"wait": ("rate_exhausted", (1.0 - b.tokens) / rate)}
                if b.active + b.page_book.slots_used >= int(b.cfg["concurrency"]):
                    return {"wait": ("no_slot", 0.05)}
                b.tokens -= 1.0
            b.probe_outstanding = True
            b.opened_at_wall = b.opened_at_wall  # 保留
            self.audit.emit("breaker_half_open", bucket=b.name)
            permit = self._issue(b, op, trace_id, probe=True, use_token=False,
                                 phase=phase, page_key=page_key, host=host)
            b.active_probe_id = permit["permit_id"]
            self.store.append(EV_BRK, b=b.name, ev="halfopen",
                              ap=permit["permit_id"])
            return {"permit": permit}
        pw = self._pacing_wait(b, now)
        if pw > 0:
            # 人類間隔（Ed 12-26「兩次之間也必須有間隔時間」）：上一頁剛翻完，
            # 現在不發證。傳輸層沿用 rate_exhausted（同類重試語意、舊客戶端
            # 零改動），「休息中」真相由 pacing_rest 稽核事件區隔。
            return {"wait": ("rate_exhausted", pw)}
        rate = b.cfg["rate_per_min"] / 60.0
        b.tokens = min(float(b.cfg["burst"]), b.tokens + (now - b.last_refill) * rate)
        b.last_refill = now
        if b.tokens < 1.0:
            return {"wait": ("rate_exhausted", (1.0 - b.tokens) / rate)}
        page_slots = b.page_book.slots_used if b.page_book else 0
        if b.active + page_slots >= int(b.cfg["concurrency"]):
            earliest = min((p["_deadline"] for p in b.permits.values()), default=now)
            return {"wait": ("no_slot", max(0.05, earliest - now))}
        b.tokens -= 1.0
        return {"permit": self._issue(b, op, trace_id, probe=False,
                                       phase=phase, page_key=page_key,
                                       host=host)}

    def _issue(self, b: BucketState, op, trace_id, probe: bool, use_token=True,
               phase="per_request", page_key=None, page_capability=None,
               host=None) -> dict:
        pid = uuid.uuid4().hex
        lease = b.lease_s(self.default_lease())
        now_wall = time.time()
        permit = {"permit_id": pid, "bucket": b.name, "op": op,
                  "trace_id": trace_id, "issued_at": round(now_wall, 3),
                  "expires_at": round(now_wall + lease, 3),
                  "lease_s": lease, "probe": probe, "host": host,
                  "_deadline": self._now() + lease,
                  "_phase": phase, "_page_id": page_key.page_id if page_key else None}
        b.permits[pid] = permit
        self.permit_index[pid] = (b.name, b.generation)   # §9 permit→世代
        if phase == "per_request":
            b.active += 1
        b.daily_used += 1
        b.counters["acquired"] += 1
        # H1-05：每張已提交證恰扣全局一次（含探測證）。同鎖窗內已先行
        # can_grant 檢查；失敗＝不變式被破壞，fail closed。
        gate_fields: dict = {}
        if self.gate.enabled:
            if not self.gate.try_debit(now=self._now()):
                raise StateError("corrupt", "全域閘扣帳不一致（不變式破坏）")
            gate_fields = {"e": self.gate.epoch, "g": fx(self.gate.tokens)}
        # H0-02：領證即落盤（tk＝當下桶水位＋換算 wall 的補充基準）
        self.store.append(EV_ACQ, b=b.name, id=pid, p=probe,
                          ph=phase, pg=page_key.page_id if page_key else None,
                          exp=permit["expires_at"],
                          tk=[round(b.tokens, 6),
                              round(time.time() - (time.monotonic()
                                                   - b.last_refill), 3)],
                          **gate_fields)
        if phase == "page_open":
            permit["page_capability"] = b.page_book.commit_open(page_key, pid)
            self.audit.emit("page_open", bucket=b.name,
                            page_id=page_key.page_id,
                            context_id=page_key.context_id,
                            top_target_id=page_key.top_target_id)
        elif phase == "page_subresource":
            b.page_book.commit_child(page_key, pid, page_capability)
        if phase in ("per_request", "page_open"):
            # 人類間隔計費（Ed 12-26）：包含探測證；子資源不計。
            self._pace_charge(b, self._now())
        return permit

    def _gate_snap(self) -> dict:
        """DEN 落盤的全域水位快照欄（與 ACQ 同式）。

        deny 同樣發生在 refill 之後——事件即「當下餘額」的定點。
        缺了它，journal 裡最後一個全局定點會停在更早的發證，
        重播＋重啟保守重定基準後餘額偏低→假拒（kit legacy 抓到）。
        """
        if self.gate.enabled and self.gate.tokens is not None:
            return {"e": self.gate.epoch, "g": fx(self.gate.tokens)}
        return {}

    def _deny(self, b: BucketState, deny, waited0) -> dict:
        reason, retry_after = deny
        b.counters["denied"] += 1
        if reason == "global_rate_exhausted" and self.gate.enabled:
            self.gate.denied += 1     # gate_state.denied：只計全局水拒證
        out = {"deny": {"reason": reason,
                        "retry_after_s": _retry_hint(retry_after),
                        "protected": bool(b.cfg["protected"]),
                        "waited_s": round(self._now() - waited0, 3)}}
        self.audit.emit("acquire_deny", bucket=b.name, reason=reason,
                        retry_after_s=out["deny"]["retry_after_s"])
        self.store.append(EV_DEN, b=b.name, **self._gate_snap())
        return out

    def page_control(self, action: str, bucket: str, page_id: str,
                     context_id: str, top_target_id: str,
                     page_capability: str) -> dict:
        if action not in ("close", "heartbeat"):
            raise RpcError("DENY_POLICY", "bad_params", "invalid page action")
        self.reload_if_changed()
        with self.cond:
            b = self.state.get(bucket)
            if b is None or b.page_book is None:
                raise RpcError("DENY_POLICY", "page_unit_not_enabled",
                               "page mode not enabled")
            try:
                key = PageKey(page_id, bucket, b.generation,
                              context_id, top_target_id)
                if action == "close":
                    page = b.page_book.pages.get(page_id)
                    if page is not None and page.key != key:
                        raise PageUnitError("page_owner_mismatch")
                    ok = b.page_book.close(page_id, page_capability)
                else:
                    b.page_book.heartbeat(key, page_capability)
                    ok = True
            except (ValueError, PageUnitError) as exc:
                raise RpcError("DENY_POLICY", "bad_page_binding",
                               str(exc)) from exc
            self.audit.emit("page_" + action, bucket=bucket, page_id=page_id,
                            ok=ok)
            self._notify()
            return {"ok": ok}

    # ---------- 核心：complete ----------
    def complete(self, permit_id: str, outcome: dict | None = None,
                 error: str | None = None, url: str | None = None,
                 location: str | None = None) -> dict:
        if not isinstance(permit_id, str):
            raise RpcError("DENY_POLICY", "bad_params", "permit_id 需為字串")
        if error is not None and not isinstance(error, str):
            raise RpcError("DENY_POLICY", "bad_params", "error 需為字串或 None")
        # 稽核欄位（Ed 12-30 准案）：非字串靜默忽略、超長截斷——歸證路徑
        # 絕不因稽核元數據噪聲失敗（http_status 驗證在前，帳務不受影響）。
        url = _audit_url(url)
        location = _audit_url(location)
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
            rec = None
            from_permits = False
            key = self.permit_index.get(permit_id)
            cands = []
            if key is not None:                       # 索引優先（§9）
                bb = self.retired.get(key)
                if bb is None and self.state.get(key[0]) is not None \
                        and self.state[key[0]].generation == key[1]:
                    bb = self.state[key[0]]
                if bb is not None:
                    cands.append(bb)
            for bb in cands + list(self.state.values()) + list(self.retired.values()):
                if permit_id in bb.permits:
                    b, from_permits = bb, True
                    break
                r = next((r for r in bb.closed if r["permit_id"] == permit_id), None)
                if r:
                    b, from_permits, rec = bb, False, r
                    break
            if b is None:
                raise RpcError("DATA_MISMATCH", "unknown_permit",
                               f"permit {permit_id!r} 不存在")
            if b.retired:
                return self._complete_retired(b, permit_id, from_permits,
                                              rec, hs, error, url, location)
            if from_permits:
                rec = b.permits.pop(permit_id)
                if rec.get("_phase", "per_request") == "per_request":
                    b.active -= 1
                elif b.page_book is not None:
                    b.page_book.settle(rec.get("_page_id"), permit_id)
                late = False
            else:
                late = True
                if rec is None:   # 防衛：查詢不變式保證非 permits 來源必有 closed
                    raise RpcError("DATA_MISMATCH", "unknown_permit",
                                   f"permit {permit_id!r} 不存在")
                if rec.get("settled"):   # 重複歸證：不再重複計入熔斷/槽位
                    self.audit.emit("complete", bucket=b.name, permit_id=permit_id,
                                    duplicate=True, url=url, location=location,
                                    url_host_mismatch=_url_host_mismatch(
                                        rec.get("host"), url) or None)
                    self.store.append(EV_CMP, b=b.name, id=permit_id, dup=1)
                    return {"ok": True, "late": True, "duplicate": True}
            rec = dict(rec, settled=True)
            probe = rec.get("probe", False)
            self._closed_append(b, rec)
            b.counters["completed"] += 1
            if probe and permit_id != b.active_probe_id:
                # 過期世代的探測結果：只留稽核，絕不动当前熔斷（H0-01）
                if error is not None:
                    b.counters["errors"] += 1
                elif hs == 429:
                    b.counters["throttle"] += 1
                elif hs == 403:
                    b.counters["forbidden"] += 1
                elif hs is not None and hs >= 500:
                    b.counters["errors"] += 1
                if hs in (403, 429):
                    # 過期探測的回包仍是線上真實 403/429：計入事件簿（REQ §3），
                    # 但熔斷照舊不动（H0-01）。
                    self._record_incident(b, hs)
                self.audit.emit("probe_stale", bucket=b.name, permit_id=permit_id,
                                http_status=hs, error=error, late=late or None)
                self.store.append(EV_CMP, b=b.name, id=permit_id, h=hs, e=error)
                return {"ok": True, "late": late, "probe_stale": True}
            if error is not None:
                b.counters["errors"] += 1
                if probe:
                    self._close_breaker(b, via="probe_error")
            elif hs == 429:
                self._record_incident(b, 429)
                self._on_throttle(b, probe)
            elif hs == 403:
                self._record_incident(b, 403)
                self._on_forbidden(b, probe)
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
                            url=url, location=location,
                            url_host_mismatch=_url_host_mismatch(
                                rec.get("host"), url) or None,
                            trace_id=rec.get("trace_id"))
            self.store.append(EV_CMP, b=b.name, id=permit_id, h=hs, e=error)
            self._notify()          # 槽位/熔斷變更：喚醒調度
            return {"ok": True, "late": late}

    def _complete_retired(self, b: BucketState, permit_id: str,
                          from_permits: bool, rec, hs, error,
                          url=None, location=None) -> dict:
        """退役世代結案（§9）：late complete 只對其世代結帳，無熔斷語意。"""
        if from_permits:
            rec = dict(b.permits.pop(permit_id), settled=True)
            if rec.get("_phase", "per_request") == "per_request":
                b.active -= 1
            elif b.page_book is not None:
                b.page_book.settle(rec.get("_page_id"), permit_id)
            late = False
        else:
            late = True
            if rec.get("settled"):
                self.audit.emit("complete", bucket=b.name, permit_id=permit_id,
                                duplicate=True, generation=b.generation,
                                url=url, location=location)
                self.store.append(EV_CMP, b=b.name, id=permit_id, dup=1)
                return {"ok": True, "late": True, "duplicate": True}
            rec = dict(rec, settled=True)
        self._closed_append(b, rec)
        b.counters["completed"] += 1
        if error is not None:
            b.counters["errors"] += 1
        elif hs == 429:
            b.counters["throttle"] += 1
        elif hs == 403:
            b.counters["forbidden"] += 1
        elif hs is not None and hs >= 500:
            b.counters["errors"] += 1
        self.audit.emit("complete", bucket=b.name, permit_id=permit_id,
                        http_status=hs, error=error, late=late or None,
                        generation=b.generation, retired=True,
                        url=url, location=location,
                        url_host_mismatch=_url_host_mismatch(
                            rec.get("host"), url) or None,
                        trace_id=rec.get("trace_id"))
        self.store.append(EV_CMP, b=b.name, id=permit_id, h=hs, e=error)
        return {"ok": True, "late": late, "retired": True}

    def _record_incident(self, b: BucketState, hs: int) -> None:
        """403/429 事件簿＋跨出口同時性偵測（REQ-egress-dimension.md §3，Ed 定稿）。

        判準：同一個桶（基名，不論是否 b591）的**不同出口**各自至少一筆
        403∕429、兩事件時間差 ≤ CROSS_EGRESS_WINDOW_S → 判「非巧合」，發一則
        `cross_egress_alert` 審計事件；同一組反覆互中在同一窗口內只發一則
        （自警報起算抑制一個窗口，不洗版）。語意：板凳是 IP 層、自動處理；
        兩條同中＝站方打行為/UA 層，板凳擋不住，必須讓人看見（投遞由
        sysops watcher 掃審計尾經 tgwrap 投 Home，屬裝置層、永不跨台）。
        """
        wall = time.time()
        b.last_incident_wall, b.last_incident_code = wall, hs
        if b.egress is None or b.retired:
            return                       # 單一個體無同儕；退役體不參與偵測
        for other in self.state.values():
            if (other.base != b.base or other.name == b.name
                    or other.retired or other.last_incident_wall is None
                    or abs(wall - other.last_incident_wall)
                    > CROSS_EGRESS_WINDOW_S):
                continue
            until = self._cross_alert_until.get(b.base)
            if until is not None and wall < until:
                return                   # 窗口內已發過：不洗版
            self._cross_alert_until[b.base] = wall + CROSS_EGRESS_WINDOW_S
            self.audit.emit("cross_egress_alert", bucket=b.base,
                            window_s=CROSS_EGRESS_WINDOW_S,
                            egress_a=other.egress,
                            status_a=other.last_incident_code,
                            ts_a=other.last_incident_wall,
                            egress_b=b.egress, status_b=hs, ts_b=wall,
                            device="wsl-ubuntu")
            return

    def _on_throttle(self, b: BucketState, probe: bool):
        now = self._now()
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

    def _on_forbidden(self, b: BucketState, probe: bool):
        """403＝被標記/擋（身分訊號，非限速訊號），獨立觀察窗熔斷（Ed 12-22 定案）。
        12-22 實證：591 被標 46×403，舊邏輯只記帳不熔斷，首次 403 後又發 50 筆。
        403 常為間發（不一定落在同一 60s 限速窗），故用 forbidden_window_s 另記帳；
        冷卻階梯與 429 共用（protected 桶照舊 fail-closed 等人工 reset）。"""
        now = self._now()
        b.counters["forbidden"] += 1
        self.store.append(EV_THR, b=b.name, mark="f")
        if probe:
            self._open_breaker(b, reason="probe_403")   # 探測即被標：回熔斷，升級冷卻
            return
        w = b.cfg["breaker"]["forbidden_window_s"]
        b.forbidden.append(now)
        while b.forbidden and b.forbidden[0] < now - w:
            b.forbidden.popleft()
        if b.open_until is None and \
                len(b.forbidden) >= int(b.cfg["breaker"]["forbidden_trip_count"]):
            soft = float(b.cfg["breaker"].get("soft_lock_s", 0.0))
            if soft > 0 and not b.soft_open and \
                    (b.soft_used_until is None or now >= b.soft_used_until):
                # 兩級制（Ed 12-26「見一次 403 就自我降速」）：24h 內首次達標
                # → 板凳級短冷卻（可倒數、到點半開探測），不進硬鎖階梯。
                self._open_soft(b)
            else:
                self._open_breaker(b, reason="forbidden_403")

    def _open_soft(self, b: BucketState):
        """板凳級熔斷（Ed 12-26 兩級制第一級）：soft_lock_s 短冷卻、不進階梯
        （level 不動），protected 桶在此級也開放倒數＋半開探測。開過之後
        SOFT_REARM_S（24h）內再被標（或探測再 403）→ 直接硬鎖階梯。"""
        br = b.cfg["breaker"]
        dur = float(br["soft_lock_s"]) * (
            1.0 + self.rng.uniform(0.0, float(br["jitter"])))
        b.open_until = self._now() + dur
        b.soft_open = True
        b.soft_used_until = self._now() + SOFT_REARM_S
        b.opened_at_wall = time.time()
        b.probe_outstanding = False
        b.active_probe_id = None
        b.next_grant_at = None
        b.throttles.clear()
        b.forbidden.clear()
        self.audit.emit("breaker_open", bucket=b.name, level=b.level,
                        cooldown_s=round(dur, 3), reason="forbidden_403_soft",
                        give_up=False, soft=True)
        self.store.append(EV_BRK, b=b.name, ev="open", lvl=b.level,
                          until_w=round(time.time() + dur, 3),
                          su_w=round(time.time() + SOFT_REARM_S, 3),
                          gu=False, soft=1)
        self._notify()

    def _open_breaker(self, b: BucketState, reason: str):
        br = b.cfg["breaker"]
        b.level += 1
        b.soft_open = False     # 硬鎖覆蓋軟鎖狀態（含 probe_403 升級路徑）
        raw = float(br["base_s"]) * (2 ** (b.level - 1))
        if raw >= float(br["max_s"]):
            b.give_up = True      # 冷卻到頂：之後停自動探測，只准人工 reset（H1-02）
        cooldown = min(raw * (1.0 + self.rng.uniform(0.0, float(br["jitter"]))),
                       float(br["max_s"]))    # jitter 後仍不得超過 max_s
        b.open_until = self._now() + cooldown
        b.opened_at_wall = time.time()
        b.probe_outstanding = False
        b.active_probe_id = None
        b.next_grant_at = None
        b.throttles.clear()
        b.forbidden.clear()
        self.audit.emit("breaker_open", bucket=b.name, level=b.level,
                        cooldown_s=round(cooldown, 3), reason=reason,
                        give_up=b.give_up)
        self.store.append(EV_BRK, b=b.name, ev="open", lvl=b.level,
                          until_w=round(time.time() + cooldown, 3),
                          gu=b.give_up, reason=reason)
        self._notify()

    def _close_breaker(self, b: BucketState, via: str):
        if b.open_until is not None:
            self.audit.emit("breaker_close", bucket=b.name, via=via, level=b.level)
        b.open_until = None
        b.level = 0
        b.soft_open = False     # 軟鎖名額（soft_used_until）不清：24h 內再犯升硬鎖
        b.probe_outstanding = False
        b.active_probe_id = None
        b.give_up = False
        b.next_grant_at = None
        b.throttles.clear()
        b.forbidden.clear()
        self.store.append(EV_BRK, b=b.name, ev="close", via=via)
        self._notify()

    # ---------- 人類節拍 pacing（Ed 12-26「兩次之間也必須有間隔時間」） ----------
    def _pacing_wait(self, b: BucketState, now: float) -> float:
        """距離下一張「文件級」證還被人類間隔壓住的秒數（0＝可發）。"""
        if float(b.cfg.get("min_gap_s", 0) or 0) <= 0 or b.next_grant_at is None:
            return 0.0
        return max(0.0, b.next_grant_at - now)

    def _pace_charge(self, b: BucketState, now: float):
        """領證後記帳：下一張證至少再等 gap＝min_gap_s＋U(0, gap_jitter_s)；
        每 rest_every_n 頁加碼 U(rest_s, rest_s＋rest_jitter_s) 的休息——
        「看幾頁把手機放下」的節奏，均值可推導＝(gap0＋gj/2)×(1＋rest均/gap均/n)。
        探測證照樣計費（探測也是對源站真打一次，回場第一頁必須接在探測的
        間隔之後）；子資源證不計費（伴隨頁面、非另一次翻頁）。"""
        gap0 = float(b.cfg.get("min_gap_s", 0) or 0)
        if gap0 <= 0:
            return
        gap = gap0 + self.rng.uniform(
            0.0, float(b.cfg.get("gap_jitter_s", 0) or 0))
        extra = 0.0
        n = int(b.cfg.get("rest_every_n", 0) or 0)
        if n >= 2 and b.daily_used % n == 0:
            extra = float(b.cfg.get("rest_s", 0) or 0) + self.rng.uniform(
                0.0, float(b.cfg.get("rest_jitter_s", 0) or 0))
        b.next_grant_at = now + gap + extra
        if extra > 0:
            self.audit.emit("pacing_rest", bucket=b.name, every_n=n,
                            rest_s=round(extra, 1), daily_used=b.daily_used)

    # ---------- 查詢與管理 ----------
    def state_snapshot(self, bucket: str | None = None) -> dict:
        self.reload_if_changed()
        with self._lock:
            self._reap_all()
            names = list(self.state) if bucket is None else None
            if bucket is not None:
                if bucket not in self.state:
                    # B 案：基名查無＝宣告出口的桶 → 回各組合檢視（逐對欄位，
                    # 無合併列——REQ 第 1 項「沒有匯總池」，報告端自行並排）。
                    pairs = {n: None for n in self.state
                             if n.startswith(bucket + "@")}
                    if not pairs:
                        raise RpcError("DENY_POLICY", "unknown_bucket",
                                       f"未註冊的桶 {bucket!r}")
                    names = sorted(pairs)
                else:
                    names = [bucket]
            now = time.monotonic()
            out = {}
            for n in names:
                b = self.state[n]
                out[n] = {
                    "egress": b.egress,
                    "base": b.base,
                    "policy": b.cfg,
                    "breaker": {"open": b.open_until is not None and now < (b.open_until or 0),
                                "level": b.level,
                                "open_until_in_s": (round(b.open_until - now, 3)
                                                    if b.open_until and b.open_until > now else None),
                                "protected": b.cfg["protected"],
                                "probe_outstanding": b.probe_outstanding,
                                "soft_open": b.soft_open,
                                "give_up": b.give_up},
                    "daily": {"used": b.daily_used,
                              "limit": self._effective_daily(b),
                              "date": b.date},
                    "concurrency": {"in_use": b.active + (
                        b.page_book.slots_used if b.page_book else 0),
                        "limit": int(b.cfg["concurrency"])},
                    "pages_open": b.page_book.slots_used if b.page_book else 0,
                    "tokens": round(b.tokens, 3),
                    "violations": b.violations,
                    "counters": dict(b.counters),
                    "outstanding": sorted(b.permits),
                }
            if bucket is None or bucket not in self.state:
                return out        # 全表∕基名多對視窗：字典（逐對、無合併列）
            return out[bucket]    # 單實例鍵：單本

    def breaker_reset(self, bucket: str, reason: str,
                      egress: str | None = None) -> dict:
        """人工復位（Ed 鐵律：必附非空 reason 留痕）。

        B 案：桶名可給基名——附 `egress` 只復位該組合；不附則復位該桶
        **所有**組合（熔斷本就不連坐，人工復位要能逐對處置，也要能一次清）。
        """
        if not isinstance(bucket, str):
            raise RpcError("DENY_POLICY", "unknown_bucket", f"未註冊的桶 {bucket!r}")
        if egress is not None and not isinstance(egress, str):
            raise RpcError("DENY_POLICY", "bad_params", "egress 需為字串或 None")
        if not isinstance(reason, str) or not reason.strip():
            raise RpcError("DENY_POLICY", "bad_params", "breaker_reset 必附非空 reason（人工核准留痕）")
        targets = ([f"{bucket}@{egress}"] if egress is not None else
                   [n for n in self.state
                    if n == bucket or n.startswith(bucket + "@")])
        if not targets or any(t not in self.state for t in targets):
            raise RpcError("DENY_POLICY", "unknown_bucket", f"未註冊的桶 {bucket!r}")
        with self._lock:
            was_all = {}
            for t in targets:
                b = self.state[t]
                was = {"level": b.level, "open_until": b.open_until is not None}
                self._close_breaker(b, via="manual_reset")
                self.audit.emit("breaker_reset", bucket=t, reason=reason, was=was)
                was_all[t] = was
            return {"ok": True, "was": was_all[targets[0]] if len(targets) == 1
                    else was_all}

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
                "api_version": INTERFACE_VERSION,
                "uptime_s": round(time.time() - self.started_at, 1),
                "buckets": sorted(self.state), "policy_hash": self.policy_hash}

    def begin_shutdown(self):
        """Stop admission and cancel waiters; the server drains before snapshot."""
        with self.cond:
            if self._draining:
                return
            self._draining = True
            # 優雅關機遣散：等待者一律 daemon_shutdown（RETRY_AFTER 0.5）
            for w in list(self.waiter_map.values()):
                waited = max(0.0, self._now() - w.arrived)
                self._remove_waiter(w, "DENIED")
                w.result = {"deny": {"reason": "daemon_shutdown",
                                     "retry_after_s": 0.5,
                                     "protected": False,
                                     "waited_s": round(waited, 3)}}
                self.audit.emit("acquire_deny", bucket=w.bucket,
                                reason="daemon_shutdown",
                                retry_after_s=0.5, waited_s=round(waited, 3))
            self.cond.notify_all()
        self._reaper_stop.set()

    def finish_shutdown(self):
        """Only call after all other in-flight handlers and writes have drained."""
        try:
            with self._lock:
                self.store.final_snapshot(self)
                self.store.close()
        except (StateError, OSError) as e:
            if isinstance(e, OSError):
                e = StateError("io", f"final snapshot failed: {e}")
            self.audit.emit("state_snapshot_failed", code=e.code,
                            detail=e.message)
            raise e
        self.audit.emit("shutdown")

    def shutdown(self):
        """Direct-call compatibility; daemon uses separate begin/finish phases."""
        self.begin_shutdown()
        self.finish_shutdown()
