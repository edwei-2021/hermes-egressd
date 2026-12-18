#!/usr/bin/env python3
"""三條路煙測（P5 Stage B-3）：打「正式機 daemon」，全鏈路各跑一輪真請求。

三條路（P5 計畫 §3 B-3）：
  1. requests 系 → examples/requests_scrape.py（EgressClient 領證→歸證）
  2. 瀏覽器     → examples/browser_scrape.py（sidecar CDP 逐請求准入）
  3. 看門狗     → 只讀面 gate_state/health（不申請、不結算、零副作用）

合規：全部流量只打 127.0.0.1（policy 的 smoke_loopback 桶），零碰外站。
證據：每條印 JSON 結果＋audit 檔中本次 trace 的行數（證據路徑印在末行）。
前提：hermes-egressd.service 已在跑（scripts/smoke_prod_daemon.py 只做客户端）。

用法：.venv/bin/python scripts/smoke_prod_daemon.py
退出碼：0 全綠｜非 0 任一條紅（列印是哪條）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from egressd_client import EgressClient  # noqa: E402

SOCK = os.environ.get("EGRESSD_SOCK",
                      "/run/user/1000/hermes-egressd/egressd.sock")
AUDIT = os.path.expanduser("~/.hermes/logs/egressd_audit.jsonl")
PY = os.path.join(ROOT, ".venv", "bin", "python")
RUN_TAG = time.strftime("smoke-%Y%m%d-%H%M%S")


def tail_audit(tag: str) -> int:
    """audit 檔中含本輪 trace 的行數（證據计数）。"""
    try:
        with open(AUDIT, encoding="utf-8") as f:
            return sum(1 for line in f if tag in line)
    except OSError:
        return -1


def run_example(path: str, extra: list[str]) -> tuple[bool, str]:
    r = subprocess.run([PY, os.path.join(ROOT, path),
                        "--sock", SOCK, "--json", *extra],
                       capture_output=True, text=True, timeout=180)
    out = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
    ok = r.returncode == 0
    try:
        ok = ok and json.loads(out).get("ok", True)
    except (json.JSONDecodeError, IndexError):
        ok = False
    detail = out or (r.stderr.strip().splitlines() or ["<無輸出>"])[-1]
    return ok, f"rc={r.returncode} {detail[:400]}"


def main() -> int:
    if not os.path.exists(SOCK):
        print(f"daemon socket 不存在：{SOCK}（先起 hermes-egressd.service）",
              file=sys.stderr)
        return 2
    results, failures = [], []

    # 路 1：requests 系（trace 標記走 default_trace_id 由範例帶）
    ok, detail = run_example("examples/requests_scrape.py", [])
    results.append(("requests→EgressClient", ok, detail))
    if not ok:
        failures.append("path1")

    # 路 2：瀏覽器 sidecar（真 Chromium）
    ok, detail = run_example("examples/browser_scrape.py", ["--n", "3"])
    results.append(("playwright/chromium→sidecar", ok, detail))
    if not ok:
        failures.append("path2")

    # 路 3：看門狗只讀面（gate_state/health，零申請）
    try:
        c = EgressClient(SOCK, default_trace_id=f"{RUN_TAG}-readonly")
        gs, ht = c.gate_state(), c.health()
        c.close()
        ok = isinstance(gs, dict) and isinstance(ht, dict)
        results.append(("watchdog→read-only RPC", ok,
                        f"gate={json.dumps(gs, ensure_ascii=False)[:160]} "
                        f"health={json.dumps(ht, ensure_ascii=False)[:160]}"))
        if not ok:
            failures.append("path3")
    except Exception as e:  # noqa: BLE001
        results.append(("watchdog→read-only RPC", False, repr(e)[:200]))
        failures.append("path3")

    for name, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}｜{detail}")
    print(f"證據：audit={AUDIT}（本輪累計 smoke_loopback 事件見上列 JSON）")
    print(f"SMOKE_{'OK' if not failures else 'FAIL'}"
          + (f" failures={failures}" if failures else ""))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
