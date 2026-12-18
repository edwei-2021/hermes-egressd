#!/usr/bin/env python3
"""requests 系抓取的正典接法（L4 起點）——領證→發送→歸證，全链經 egressd。

紀律（SPEC §9／§7，違者視同繞過治理）：
1. 唯一准用入口是 `EgressClient`；未經領證不發 HTTP（未在册主機直接
   `no_bucket_map` 例外，請求物理上不會外出）。
2. 重定向由客戶端逐跳掌控：每一跳重新定桶∕領證才准發出（§6.7.8）。
3. `EgressAcquireUncertain`＝結果未確定：**絕不自動重試 acquire**（可能已扣
   額度），要重試必須在應用層顯式為之並文件化。
4. 例外四類對照（SPEC §7）：RETRY_AFTER→依 retry_after_s 退避；BLOCKED→擱置
   該站∕該桶；DENY_POLICY→程式錯，修呼叫端；DATA_MISMATCH→查歸證邏輯。
5. 測試∕煙測只打 127.0.0.1（合規紅線）；本腳本不給 --url 時自起本地假站。

用法：
    python examples/requests_scrape.py [--url URL] [--sock PATH] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from egressd_client import (EgressAcquireUncertain, EgressBlocked, EgressClient,
                            EgressPolicy, EgressRetryAfter)

DEFAULT_SOCK = os.environ.get(
    "EGRESSD_SOCK", "/run/user/1000/hermes-egressd/egressd.sock")


class _Fixture(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = b'{"fixture": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # 啞言
        pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=None, help="目標 URL（煙測請用 127.0.0.1）")
    ap.add_argument("--sock", default=DEFAULT_SOCK)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    fixture = None
    url = a.url
    if url is None:                     # 預設自起本地假站（零外連）
        fixture = ThreadingHTTPServer(("127.0.0.1", 0), _Fixture)
        threading.Thread(target=fixture.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{fixture.server_address[1]}/demo"

    client = EgressClient(a.sock, default_trace_id="requests-scrape-example")
    t0 = time.perf_counter()
    try:
        resp = client.get(url)          # 領證∕歸證∕逐跳重定向全在內部完成
        out = {"path": "requests", "status": resp.status_code,
               "bytes": len(resp.content), "ms": round((time.perf_counter() - t0) * 1000, 1)}
        print(json.dumps(out, ensure_ascii=False) if a.json else out)
        return 0
    except EgressRetryAfter as e:       # 額度∕佇列類：依指示退避，非錯
        print(f"RETRY_AFTER {e.code} retry_after={e.retry_after_s}s", file=sys.stderr)
        return 20
    except EgressBlocked as e:          # 熔斷∕日額：本次任務擱置該站
        print(f"BLOCKED {e.code}：擱置該站，勿重試", file=sys.stderr)
        return 21
    except EgressAcquireUncertain as e: # 未確定：不自動重試，上報
        print(f"UNCERTAIN（不重試）：{e}", file=sys.stderr)
        return 22
    except EgressPolicy as e:           # DENY_POLICY：是程式錯
        print(f"POLICY-BUG {e.code}: {e}", file=sys.stderr)
        return 23
    finally:
        client.close()
        if fixture:
            fixture.shutdown()
            fixture.server_close()


if __name__ == "__main__":
    sys.exit(main())
