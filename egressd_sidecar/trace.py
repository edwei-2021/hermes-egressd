"""Q1 有界診斷 trace（instrumentation only；專家覆核 2026-12-20 可選擴充 #2）。

設定環境變數 EGRESSD_CDP_TRACE=<jsonl 路徑> 時，受管瀏覽器把 CDP **Network
域**事件的元資料落盤，用於分辨「渲染 0 卡」的成因（政策擋掉必要請求 vs
站側不餵資料 vs 端點失蹤）。

分層定案（Ed 12-20）：本 L0 trace 只記本層（准入∕出口）的 Network 事實。
本 trace 不訂閱或保存 Runtime∕Log；若有上層可選事件透傳，L0 只作通用
記憶體傳遞，上層個案在自己的 instance 解讀∕持久化。

本 trace 不存 response body、headers、cookies、憑證；這是本層稽核的
欄位規則，並非上層受限證據保存的全域禁令。URL 一律去 query∕fragment；
訊息欄位截斷。純 stdlib，可離線單元測。
"""
from __future__ import annotations

import json
import re
import time

_QUERY_RE = re.compile(r"[?#].*$")
_MSG_MAX = 140


def redact_url(url) -> str:
    """去 query∕fragment，截斷 300。非字串→空串（診斷永不拋）。"""
    if not isinstance(url, str):
        return ""
    return _QUERY_RE.sub("", url)[:300]


def clip_text(text) -> str:
    """log∕exception 文字：壓空白、截斷 140。非字串→空串。
    注意：不做 query 剝除——這是訊息文字，'?' 是內容不是分隔符。"""
    if not isinstance(text, str):
        return ""
    return " ".join(text.split())[:_MSG_MAX]


class TraceSink:
    """事件緩衝＋append-only JSONL。flush() 幂等。"""

    def __init__(self, path: str, flush_every: int = 50):
        self.path = path
        self.flush_every = flush_every
        self._buf: list[dict] = []

    def record(self, ev: dict) -> None:
        ev.setdefault("ts", round(time.time(), 3))
        self._buf.append(ev)
        if len(self._buf) >= self.flush_every:
            self.flush()

    def flush(self) -> None:
        if not self._buf:
            return
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                for e in self._buf:
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
        except OSError:
            pass                        # 診斷不得拖垮受管流程
        finally:
            self._buf.clear()           # 失敗也丟棄：緩衝不得無界成長
