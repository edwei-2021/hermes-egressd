"""政策檔載入與驗證（buckets.yaml）。

驗證採「嚴格模式」：未知鍵、非法數值一律拒絕 —— 政策檔是唯一參數來源，
不接受靜默容錯（散落參數是舊系統的病根）。
"""
from __future__ import annotations

import hashlib

DEFAULT_BREAKER = {
    "window_s": 60.0,     # 觀測窗：窗內 throttle(429) 次數達 trip_count 即熔斷
    "trip_count": 2,
    "base_s": 21600.0,    # 首次熔斷冷卻（6h，Ed 12-13 定案）
    "max_s": 172800.0,    # 冷卻指數上限（48h，到頂即「放棄」，待人工 reset）
    "jitter": 0.2,        # 冷卻加註 0~jitter 比例的隨機亂數，防同步重試風暴
}

TOP_KEYS = {"version", "lease_s", "breaker", "buckets", "domains"}
BUCKET_KEYS = {"rate_per_min", "burst", "concurrency", "daily",
               "protected", "lease_s", "breaker"}
BREAKER_KEYS = {"window_s", "trip_count", "base_s", "max_s", "jitter"}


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


def _validate_breaker(d, where):
    if not isinstance(d, dict):
        raise PolicyError(f"{where}: 需為映射")
    for k, v in d.items():
        if k not in BREAKER_KEYS:
            raise PolicyError(f"{where}: 未知鍵 {k!r}")
    if "window_s" in d: _num(d["window_s"], 0.1, 86400, f"{where}.window_s")
    if "trip_count" in d: _num(d["trip_count"], 1, 10000, f"{where}.trip_count", integer=True)
    if "base_s" in d: _num(d["base_s"], 0.05, 7 * 86400, f"{where}.base_s")
    if "max_s" in d: _num(d["max_s"], 0.05, 30 * 86400, f"{where}.max_s")
    if "jitter" in d: _num(d["jitter"], 0.0, 1.0, f"{where}.jitter", hi_exclusive=True)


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
        if not isinstance(b, dict):
            raise PolicyError(f"{where}: 需為映射")
        for k in b:
            if k not in BUCKET_KEYS:
                raise PolicyError(f"{where}: 未知鍵 {k!r}")
        _num(b.get("rate_per_min", -1), 0.0001, 1e6, f"{where}.rate_per_min")
        if "burst" in b: _num(b["burst"], 1, 100000, f"{where}.burst", integer=True)
        if "concurrency" in b: _num(b["concurrency"], 1, 100000, f"{where}.concurrency", integer=True)
        if b.get("daily") is not None:      # 省略或 null＝不限（SPEC §5）
            _num(b["daily"], 1, 1e10, f"{where}.daily", integer=True)
        if "protected" in b and not isinstance(b["protected"], bool):
            raise PolicyError(f"{where}.protected: 需為布林")
        if "lease_s" in b: _num(b["lease_s"], 0.5, 86400, f"{where}.lease_s")
        if "breaker" in b: _validate_breaker(b["breaker"], f"{where}.breaker")
        # 生效值（全域＋桶級覆寫後）的熔斷形状也要合法（H1-01）
        eff = dict(DEFAULT_BREAKER)
        eff.update(policy.get("breaker") or {})
        eff.update(b.get("breaker") or {})
        if float(eff["base_s"]) > float(eff["max_s"]):
            raise PolicyError(f"{where}: breaker base_s({eff['base_s']}) "
                              f"> max_s({eff['max_s']})")

    domains = policy.get("domains", {})
    if not isinstance(domains, dict):
        raise PolicyError("domains 需為映射")
    for pattern, bkt in domains.items():
        if bkt not in buckets:
            raise PolicyError(f"domains.{pattern}: 指向未宣告的桶 {bkt!r}")
    return policy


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
        b["rate_per_min"] = float(b["rate_per_min"])
        bb = dict(g)
        bb.update(b.get("breaker", {}))
        b["breaker"] = bb
    sha = hashlib.sha256(raw).hexdigest()[:8]
    return policy, sha
