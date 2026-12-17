#!/usr/bin/env python3
"""admin 面優雅關機 helper（SPEC §6.7.6 部署停止紀律，12-17 外部審查修正）。

systemd 的 ExecStop 用：同步呼叫管理面 ``shutdown`` RPC，並等到 daemon 行程
真正退出後才回報成功——避免 systemd 以裸 SIGTERM 停止而跳過快照∕日誌截斷。
本腳本一律**本機** UDS 連線，不碰任何外部網路。

退出碼：0＝daemon 已優雅退出｜1＝RPC 失敗或逾時未退出（交給 systemd 走後續
signal 保底；狀態層有 journal 重放保護，見 §6.6）。
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
import time

# systemd ExecStop 以絕對路徑啟動本腳本：sys.path[0] 會是 scripts/，
# 需把 repo 根目錄補進來才找得到 egressd_client。
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from egressd_client import EgressAdminClient, EgressPolicy


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--admin-socket", required=True)
    ap.add_argument("--timeout", type=float, default=8.0,
                    help="等 RPC 回覆＋行程退出的總上限秒數（>排空 2 秒）")
    args = ap.parse_args(argv)

    deadline = time.monotonic() + args.timeout
    try:
        client = EgressAdminClient(args.admin_socket,
                                   timeout=max(0.5, args.timeout - 2.0))
        client.shutdown()   # 錯誤回包時 EgressAdminClient 自行拋 EgressPolicy
    except (OSError, socket.timeout, EgressPolicy, ValueError) as exc:
        print(f"admin shutdown RPC 失敗：{exc}", file=sys.stderr)
        return 1

    # 等行程真正消失：以 admin socket 連不上為準（daemon 收會關閉 UDS）。
    while time.monotonic() < deadline:
        try:
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.settimeout(0.5)
            probe.connect(args.admin_socket)
            probe.close()
        except OSError:
            print("daemon 已優雅退出。")
            return 0
        time.sleep(0.2)
    print("shutdown RPC 已送但 daemon 未於逾時前退出。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
