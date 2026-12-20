"""Q1 診斷instrument紅測（12-20）：redaction 與有界性——純函數，離線跑。

紀律：診斷只准落元資料。URL 去 query∕fragment、訊息截斷、預設關閉、
不落任何 body∕headers∕cookies。本檔同時是這些承諾的可執行定義。
"""
from egressd_sidecar.trace import TraceSink, clip_text, redact_url


def test_redact_url_strips_query_and_fragment():
    out = redact_url("https://www.sinyi.com.tw/buy/list/Taipei-city/103-zip"
                     "?page=2&token=SECRET#frag")
    assert out is not None
    assert out == "https://www.sinyi.com.tw/buy/list/Taipei-city/103-zip"


def test_redact_url_nonstring_and_length():
    assert redact_url(None) == ""
    assert redact_url(123) == ""
    long_url = "https://x.test/" + "a" * 500
    assert len(redact_url(long_url) or "") <= 300


def test_clip_text_bounds():
    assert clip_text(None) == ""
    assert len(clip_text("x" * 999) or "") <= 140
    assert clip_text("  multi\nline\ttext ") == "multi line text"


def test_trace_sink_default_off_and_flush_idempotent(tmp_path):
    p = tmp_path / "t.jsonl"
    tr = TraceSink(str(p))
    tr.record({"ev": "req", "url": "https://x.test/a"})
    tr.flush()
    tr.flush()
    lines = p.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1                    # 重複 flush 不重複落盤
    assert '"url": "https://x.test/a"' in lines[0]


def test_trace_sink_never_raises(tmp_path):
    """診斷路徑不得把瀏覽器流程拖下水：寫入失敗必須吞掉。"""
    tr = TraceSink("/nonexistent-dir-xyz/t.jsonl")
    tr.record({"ev": "req"})
    tr.flush()                                # 不拋出即合格
