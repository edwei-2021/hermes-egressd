"""政策檔載入與驗證（buckets.yaml）。

驗證採「嚴格模式」：未知鍵、非法數值一律拒絕 —— 政策檔是唯一參數來源，
不接受靜默容錯（散落參數是舊系統的病根）。
"""
from __future__ import annotations

import hashlib
import re

import encodings.idna as _idna


def host_to_ascii(host: str) -> str | None:
    """主機名正規化（SPEC §5，Ed 12-21 裁定：中文域名要能入冊）。

    lower∕去尾點∕去空白，逐標籤 IDNA ToASCII 成 ACE（punycode）。回 None＝
    無法正規化（空標籤、無效∕非正典 xn-- 標籤、nameprep 拒絕的字元），
    呼叫端據此 fail-closed。**單一來源**：政策登記端與比對端共用本函數，
    演算法不可能漂移；受管瀏覽器（Chromium 上線前已轉 punycode）送來的
    ASCII 主機經本函數為恒等（僅 lower），既有冊逐字不受影響。
    """
    h = host.strip().rstrip(".").lower()
    if not h:
        return None
    out = []
    for lab in h.split("."):
        if not lab:
            return None                          # 空標籤（a..tw）
        if lab.startswith("xn--"):
            # ToASCII 不驗既有 ACE 前綴：自己 round-trip 驗證（解不出∕
            # 非正典編碼∕空 suffix 皆拒絕），擋下永不會命中的無效鍵。
            try:
                back = lab[4:].encode("ascii").decode("punycode")
                if not back or back.encode("punycode").decode("ascii") != lab[4:]:
                    return None
            except UnicodeError:
                return None
            out.append(lab)
            continue
        try:
            out.append(_idna.ToASCII(lab).decode("ascii").lower())
        except UnicodeError:
            return None
    return ".".join(out)

DEFAULT_BREAKER = {
    "window_s": 60.0,     # 觀測窗：窗內 throttle(429) 次數達 trip_count 即熔斷
    "trip_count": 2,
    "forbidden_window_s": 600.0,  # 403 獨立觀察窗（Ed 12-22 定案）：被標記是身分訊號、
    "forbidden_trip_count": 3,    # 常為間發，不與 429 共窗；窗內 3 次即斷（12-22 案例：
                                  # 46×403 只記帳不熔斷，首 403 後又發 50 筆）
    "base_s": 21600.0,    # 首次熔斷冷卻（6h，Ed 12-13 定案）
    "max_s": 172800.0,    # 冷卻指數上限（48h，到頂即「放棄」，待人工 reset）
    "jitter": 0.2,        # 冷卻加註 0~jitter 比例的隨機亂數，防同步重試風暴
    "soft_lock_s": 0.0,   # 兩級 403 冷卻（Ed 12-26 定案「見一次 403 就自我降速」）：
                          # >0 時 24h 內**第 1 次** 403 熔斷改用此短冷卻（板凳級，
                          # protected 桶在此也開放倒數＋半開探測）；窗內第 2 次
                          # 或探測再被標 → 回 base_s 硬鎖階梯、protected 照舊
                          # fail-closed 等人工。0＝停用（維持舊語意）。
}

TOP_KEYS = {"version", "lease_s", "breaker", "buckets", "domains",
            "egress_gate", "server"}
BUCKET_KEYS = {"rate_per_min", "burst", "concurrency", "daily",
               "protected", "lease_s", "breaker", "gate_weight",
               "unit", "page_hard_cap", "child_inflight_cap", "page_lease_s",
               "max_page_waiters",
               # 人類節拍 pacing（Ed 12-26「兩次之間也必須有間隔時間」）：
               "min_gap_s", "gap_jitter_s", "rest_every_n",
               "rest_s", "rest_jitter_s",
               # 出口維度 B 案（Ed 12-28，REQ-egress-dimension.md）：宣告即拆
               # {桶 × 出口} 組合；缺席＝單一個體、不標出口（擱置歸屬）。
               "egresses",
               # IP 輪替制反饋規則（Ed 12-30）：該出口個體終身被標（403）後，
               # 日額自動降回此值——加量上限不是信仰值，是被驗證不過就自動收。
               "daily_after_block"}
# 本裝置（WSL）的出口名冊（裝置屬性，非桶屬性；REQ-egress-dimension.md 第 1 項）
# `dynamic`（12-30 IP 輪替制）：出口身分＝當下實際 IP，由客戶端宣告、daemon
# 依名自動立帳（每顆 IP 獨立日額/節拍/熔斷/審計）；固定 IP 已退役，local/float
# 靜態名冊對實際網路的描述過時，僅留供未啟用 dynamic 的桶使用。
EGRESS_NAMES = ("local", "float")
EGRESS_DYNAMIC = "dynamic"
# dynamic 桶的預設實例（未宣告出口的領證落此＝b591@local 舊帳本身分延續）
EGRESS_DYNAMIC_DEFAULT = "local"
EGRESS_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# 稽核 URL/Location 記錄上限（Ed 12-30「帳本加 URL＋Location」准案）。
# 放 policy 層＝協議常量單一來源：daemon 截斷與 client 自約束吃同一個數，
# 不分岔（Ed 設計點 2「同源同顆，不分岔」）。
# 推導：正典最長合法 URL＝591 BFF 帶完整 query ≈200 字元 → 2 倍餘裕取 512。
# 目的不是容納惡意長串（那由域名冊與閘門管），是防「自發迴圈把 Location
# 越滾越長」把日誌撐爆——超過即截斷，截斷本身不掩蓋證據主體。
AUDIT_URL_CAP = 512
BREAKER_KEYS = {"window_s", "trip_count", "forbidden_window_s",
                "forbidden_trip_count", "base_s", "max_s", "jitter",
                "soft_lock_s"}
# l0.2（H1-05）：全域閘與服務面容量（正典：SPEC §6.7.2／提案 §2）
GATE_KEYS = {"rate_per_min", "burst", "max_waiters_total",
             "max_waiters_per_bucket"}
SERVER_KEYS = {"max_workers", "max_connections", "line_read_timeout_s",
               "max_request_bytes", "max_response_bytes"}
GATE_TOTAL_DEFAULT, GATE_PER_BUCKET_DEFAULT = 256, 32
SERVER_DEFAULTS = {False: {"max_workers": 64, "max_connections": 128},
                   True: {"max_workers": 280, "max_connections": 640}}
SERVER_NUMERIC = {"line_read_timeout_s": (0.1, 30.0)}
SERVER_INT = {"max_request_bytes": (1024, 1048576),
              "max_response_bytes": (4096, 8388608)}


class PolicyError(Exception):
    """政策非法（錯誤分類：DENY_POLICY / bad_policy）。"""


def _num(v, lo, hi, where, integer=False, hi_exclusive=False):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise PolicyError(f"{where}: 需為數字，得到 {v!r}")
    ok = (lo <= v < hi) if hi_exclusive else (lo <= v <= hi)
    if not ok:
        raise PolicyError(f"{where}: {v} 超出範圍 [{lo}, {hi}"
                          f"{')' if hi_exclusive else ']'}")
    if integer and v != int(v):
        raise PolicyError(f"{where}: 需為整數，得到 {v!r}")
    return float(v)


def _int_strict(v, lo, hi, where):
    """l0.2 嚴格整數：bool、float（含 64.0）、字串一律拒（提案 §2）。"""
    if isinstance(v, bool) or not isinstance(v, int):
        raise PolicyError(f"{where}: 需為嚴格整數，得到 {v!r}")
    if not (lo <= v <= hi):
        raise PolicyError(f"{where}: {v} 超出範圍 [{lo}, {hi}]")
    return v


def _validate_gate(g):
    """egress_gate：缺席或 null＝停用（回 False）；出現即全表嚴 validate。"""
    if g is None:
        return False
    if not isinstance(g, dict):
        raise PolicyError("egress_gate: 需為映射或 null")
    for k in g:
        if k not in GATE_KEYS:
            raise PolicyError(f"egress_gate: 未知鍵 {k!r}")
    for req in ("rate_per_min", "burst"):
        if req not in g:
            raise PolicyError(f"egress_gate.{req}: 必填")
    _num(g["rate_per_min"], 0.0001, 600000, "egress_gate.rate_per_min")
    _int_strict(g["burst"], 1, 1000000, "egress_gate.burst")
    tot = _int_strict(g.get("max_waiters_total", GATE_TOTAL_DEFAULT),
                      1, 488, "egress_gate.max_waiters_total")
    per = _int_strict(g.get("max_waiters_per_bucket", GATE_PER_BUCKET_DEFAULT),
                      1, tot, "egress_gate.max_waiters_per_bucket")
    del per  # 跨欄界在上頭已查；load() 負責補預設
    return True


def _validate_server(s, gate_enabled, gate_total):
    if s is not None and not isinstance(s, dict):
        raise PolicyError("server: 需為映射")
    s = s or {}
    for k in s:
        if k not in SERVER_KEYS:
            raise PolicyError(f"server: 未知鍵 {k!r}")
    dflt = SERVER_DEFAULTS[gate_enabled]
    w = _int_strict(s.get("max_workers", dflt["max_workers"]),
                    24, 512, "server.max_workers")   # 提案 §2：24..512
    if gate_enabled and w < gate_total + 24:
        raise PolicyError(
            f"server.max_workers: 全域閘啟用時需 ≥ max_waiters_total+24"
            f"（{gate_total}+24），得到 {w}")
    c = _int_strict(s.get("max_connections", dflt["max_connections"]),
                    2, 8192, "server.max_connections")   # §2：..8192
    if c < w + 1:
        raise PolicyError(
            f"server.max_connections({c}) 需 ≥ max_workers+1（{w + 1}）")
    for k, (lo, hi) in SERVER_NUMERIC.items():
        if k in s:
            _num(s[k], lo, hi, f"server.{k}")
    for k, (lo, hi) in SERVER_INT.items():
        if k in s:
            _int_strict(s[k], lo, hi, f"server.{k}")   # §2：嚴格 int
    return w, c


def _validate_breaker(d, where):
    if not isinstance(d, dict):
        raise PolicyError(f"{where}: 需為映射")
    for k, v in d.items():
        if k not in BREAKER_KEYS:
            raise PolicyError(f"{where}: 未知鍵 {k!r}")
    if "window_s" in d: _num(d["window_s"], 0.1, 86400, f"{where}.window_s")
    if "trip_count" in d: _num(d["trip_count"], 1, 10000, f"{where}.trip_count", integer=True)
    if "forbidden_window_s" in d:
        _num(d["forbidden_window_s"], 0.1, 86400, f"{where}.forbidden_window_s")
    if "forbidden_trip_count" in d:
        _num(d["forbidden_trip_count"], 1, 10000, f"{where}.forbidden_trip_count", integer=True)
    if "base_s" in d: _num(d["base_s"], 0.05, 7 * 86400, f"{where}.base_s")
    if "max_s" in d: _num(d["max_s"], 0.05, 30 * 86400, f"{where}.max_s")
    if "jitter" in d: _num(d["jitter"], 0.0, 1.0, f"{where}.jitter", hi_exclusive=True)
    if "soft_lock_s" in d:
        _num(d["soft_lock_s"], 0.0, 86400, f"{where}.soft_lock_s")


def validate(policy: dict) -> dict:
    """回傳驗證過的政策；任何違規丢 PolicyError（啟動與重載共用）。"""
    if not isinstance(policy, dict):
        raise PolicyError("政策根節點需為映射")
    for k in policy:
        if k not in TOP_KEYS:
            raise PolicyError(f"頂層未知鍵 {k!r}（准許：{sorted(TOP_KEYS)}）")
    v = policy.get("version", 1)
    if v != 1:
        raise PolicyError(f"version 只支援 1，得到 {v!r}")
    if "lease_s" in policy:
        _num(policy["lease_s"], 0.5, 86400, "lease_s")
    if "breaker" in policy:
        _validate_breaker(policy["breaker"], "breaker")

    buckets = policy.get("buckets")
    if not isinstance(buckets, dict) or not buckets:
        raise PolicyError("buckets 需為非空映射")
    for name, b in buckets.items():
        where = f"buckets.{name}"
        if not isinstance(name, str):
            raise PolicyError(f"{where}: 桶名需為字串（YAML 裸數字鍵非法），"
                              f"得到 {type(name).__name__}")
        if "@" in name:
            raise PolicyError(f"{where}: 桶名不得含 '@'（實例鍵分隔符 "
                              f"bucket@egress 為系統保留）")
        if not isinstance(b, dict):
            raise PolicyError(f"{where}: 需為映射")
        # 出口宣告（B 案）：清單、非空、不重複、名冊內（local/float）；
        # 或 `dynamic` 字串＝IP 輪替制（12-30），出口身分由客戶端按實際 IP 宣告。
        if "egresses" in b:
            eg = b["egresses"]
            if eg == EGRESS_DYNAMIC:
                pass
            elif not isinstance(eg, list) or not eg:
                raise PolicyError(f"{where}.egresses: 需為非空清單或 'dynamic'")
            else:
                if len(set(eg)) != len(eg):
                    raise PolicyError(f"{where}.egresses: 不得重複")
                for e in eg:
                    if e not in EGRESS_NAMES:
                        raise PolicyError(f"{where}.egresses: 未知出口 {e!r}"
                                          f"（准許：{list(EGRESS_NAMES)}∕'dynamic'）")
        for k in b:
            if k not in BUCKET_KEYS:
                raise PolicyError(f"{where}: 未知鍵 {k!r}")
        _num(b.get("rate_per_min", -1), 0.0001, 1e6, f"{where}.rate_per_min")
        if "burst" in b: _num(b["burst"], 1, 100000, f"{where}.burst", integer=True)
        if "concurrency" in b: _num(b["concurrency"], 1, 100000, f"{where}.concurrency", integer=True)
        if "gate_weight" in b:
            _int_strict(b["gate_weight"], 1, 100, f"{where}.gate_weight")
        if "daily_after_block" in b:
            _num(b["daily_after_block"], 1, 100000000,
                 f"{where}.daily_after_block", integer=True)
            if "daily" in b and b["daily_after_block"] > b["daily"]:
                raise PolicyError(f"{where}.daily_after_block 不得 > daily"
                                  f"（被標後只能收不能放）")
        if b.get("unit", "request") not in ("request", "page"):
            raise PolicyError(f"{where}.unit: request or page required")
        if b.get("unit") == "page":
            for key, lo, hi in (("page_hard_cap", 1, 100000),
                                ("child_inflight_cap", 1, 1024),
                                ("max_page_waiters", 1, 256)):
                if key not in b:
                    raise PolicyError(f"{where}.{key}: required in page mode")
                _int_strict(b[key], lo, hi, f"{where}.{key}")
            if "page_lease_s" not in b:
                raise PolicyError(f"{where}.page_lease_s: required in page mode")
            _num(b["page_lease_s"], 5, 86400, f"{where}.page_lease_s")
        elif any(k in b for k in ("page_hard_cap", "child_inflight_cap",
                                   "max_page_waiters", "page_lease_s")):
            raise PolicyError(f"{where}: page limits require unit: page")
        if b.get("daily") is not None:      # 省略或 null＝不限（SPEC §5）
            _num(b["daily"], 1, 1e10, f"{where}.daily", integer=True)
        if "protected" in b and not isinstance(b["protected"], bool):
            raise PolicyError(f"{where}.protected: 需為布林")
        if "lease_s" in b: _num(b["lease_s"], 0.5, 86400, f"{where}.lease_s")
        # ---- 人類節拍 pacing（Ed 12-26）----
        if "min_gap_s" in b:
            _num(b["min_gap_s"], 0.0, 3600, f"{where}.min_gap_s")
        if "gap_jitter_s" in b:
            _num(b["gap_jitter_s"], 0.0, 3600, f"{where}.gap_jitter_s")
        if "rest_s" in b:
            _num(b["rest_s"], 0.0, 3600, f"{where}.rest_s")
        if "rest_jitter_s" in b:
            _num(b["rest_jitter_s"], 0.0, 3600, f"{where}.rest_jitter_s")
        if "rest_every_n" in b:
            n = _num(b["rest_every_n"], 0, 100000, f"{where}.rest_every_n",
                     integer=True)
            if n == 1:
                raise PolicyError(
                    f"{where}.rest_every_n: 1＝每頁都休息，等同癱瘓，拒絕")
        if (float(b.get("rest_s", 0) or 0) > 0
                or float(b.get("rest_jitter_s", 0) or 0) > 0) \
                and int(b.get("rest_every_n", 0) or 0) < 2:
            raise PolicyError(
                f"{where}: 設了 rest_s/rest_jitter_s 就必須給 rest_every_n≥2"
                "（否則休息永不觸發＝靜默無效設定，嚴格模式拒絕）")
        if "breaker" in b: _validate_breaker(b["breaker"], f"{where}.breaker")
        # 生效值（全域＋桶級覆寫後）的熔斷形状也要合法（H1-01）
        eff = dict(DEFAULT_BREAKER)
        eff.update(policy.get("breaker") or {})
        eff.update(b.get("breaker") or {})
        if float(eff["base_s"]) > float(eff["max_s"]):
            raise PolicyError(f"{where}: breaker base_s({eff['base_s']}) "
                              f"> max_s({eff['max_s']})")
        if float(eff["soft_lock_s"]) > 0 \
                and float(eff["soft_lock_s"]) >= float(eff["base_s"]):
            raise PolicyError(
                f"{where}: breaker soft_lock_s({eff['soft_lock_s']}) 需 < "
                f"base_s({eff['base_s']})——板凳必須比硬鎖短，兩級制才有意義")

    domains = policy.get("domains", {})
    if not isinstance(domains, dict):
        raise PolicyError("domains 需為映射")
    norm: dict = {}
    for pattern, bkt in domains.items():
        if not isinstance(pattern, str):
            raise PolicyError(f"domains: 域名鍵需為字串，得到 {pattern!r}")
        if bkt not in buckets:
            raise PolicyError(f"domains.{pattern}: 指向未宣告的桶 {bkt!r}")
        # 入冊正規化（Ed 12-21 裁定：中文域名要能入冊）：鍵一律以
        # host_to_ascii 正規化成 ACE 後入冊；正規化後碰撞＝PolicyError
        # （同域雙形登記是靜默遮蔽的來源，fail-closed）。
        wildcard = pattern.startswith("*.")
        ascii_key = host_to_ascii(pattern[2:] if wildcard else pattern)
        if ascii_key is None:
            raise PolicyError(f"domains: 域名鍵無法正規化為 ACE：{pattern!r}")
        key = f"*.{ascii_key}" if wildcard else ascii_key
        if key in norm:
            raise PolicyError(f"domains.{pattern}: 正規化後與既有登記重複"
                              f"（{key!r}）")
        norm[key] = bkt
    policy["domains"] = norm
    # l0.2：全域閘＋服務面容量（啟用與否都要驗 server 表）
    gate_enabled = _validate_gate(policy.get("egress_gate"))
    gate_total = (policy["egress_gate"].get("max_waiters_total",
                                            GATE_TOTAL_DEFAULT)
                  if gate_enabled else 0)
    _validate_server(policy.get("server"), gate_enabled, gate_total)
    return policy


def canonical_sha256(policy: dict) -> str:
    """正規化 effective 政策的完整 64 字 SHA-256（GEP/epoch 正典，提案 §8）。

    排序鍵＋固定數字表示（整數化：所有數字以 1e-9 定點整數表示，規避
    float repr 漂移）。與 load() 回傳的 8 字原始檔前綴雜湊是兩碼事。
    """
    import json

    def norm(x):
        if isinstance(x, bool):
            return x
        if isinstance(x, int):
            return x * 10 ** 9
        if isinstance(x, float):
            return round(x * 10 ** 9)
        if isinstance(x, dict):
            return {str(k): norm(v) for k, v in sorted(x.items())}
        if isinstance(x, (list, tuple)):
            return [norm(v) for v in x]
        return x
    blob = json.dumps(norm(policy), sort_keys=True,
                      separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def load(path: str) -> tuple[dict, str]:
    """讀檔＋驗證，回傳 (policy, sha256 前 8 字)。"""
    import yaml
    with open(path, "rb") as f:
        raw = f.read()
    policy = yaml.safe_load(raw.decode("utf-8"))
    policy = validate(policy)
    policy.setdefault("lease_s", 120.0)
    g = dict(DEFAULT_BREAKER)
    g.update(policy.get("breaker", {}))
    policy["breaker"] = g
    for b in policy["buckets"].values():
        b.setdefault("burst", 1)
        b.setdefault("concurrency", 1)
        b.setdefault("protected", False)
        b.setdefault("unit", "request")
        b.setdefault("gate_weight", 1)
        b["rate_per_min"] = float(b["rate_per_min"])
        bb = dict(g)
        bb.update(b.get("breaker", {}))
        b["breaker"] = bb
    # l0.2 正規化：egress_gate／server 補齊預設值（effective 視圖）
    gate = policy.get("egress_gate")
    if gate is not None:
        gate.setdefault("max_waiters_total", GATE_TOTAL_DEFAULT)
        gate.setdefault("max_waiters_per_bucket", GATE_PER_BUCKET_DEFAULT)
        gate["rate_per_min"] = float(gate["rate_per_min"])
    policy["egress_gate"] = gate
    srv: dict = dict(SERVER_DEFAULTS[gate is not None])
    srv.update(policy.get("server") or {})
    srv.setdefault("line_read_timeout_s", 5.0)
    srv.setdefault("max_request_bytes", 65536)
    srv.setdefault("max_response_bytes", 1048576)
    policy["server"] = srv
    sha = hashlib.sha256(raw).hexdigest()[:8]
    return policy, sha


def explicit_server(path: str):
    """使用者在政策檔**顯式寫入**的 server 段（沒寫＝None）。

    server 預設容量依 egress_gate 開关联動推導（SERVER_DEFAULTS）；
    正規化視圖互比會把「只改閘」的热重载误判成容量变更（假 restart_required）。
    """
    import yaml
    try:
        with open(path, "rb") as f:
            raw = yaml.safe_load(f.read().decode("utf-8")) or {}
    except Exception:
        return None
    return raw.get("server")
