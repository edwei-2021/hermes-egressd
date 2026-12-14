"""egressd 啟動入口。

用法：
    python -m egressd --socket /run/user/1000/egressd.sock \
                      --policy policy/buckets.yaml \
                      [--audit ~/.hermes/logs/egressd_audit.jsonl] \
                      [--lease-s 120] [--seed 0] [--version]

啟動即驗證政策檔：非法政策 → 退出碼 2（拒絕帶著壞設定開工）。
"""
from __future__ import annotations

import argparse
import os
import sys

from . import __version__


def main(argv=None):
    ap = argparse.ArgumentParser(prog="egressd")
    ap.add_argument("--socket", help="UDS 路徑（資料面 0660）")
    ap.add_argument("--admin-socket", default=None,
                    help="管理面 UDS（0600，預設 <socket>.admin）")
    ap.add_argument("--policy", help="政策檔 YAML")
    ap.add_argument("--audit", default=None, help="稽核 JSONL 路徑（預設 <socket>.audit.jsonl）")
    ap.add_argument("--lease-s", type=float, default=None, help="全域覆寫許可證租約秒數")
    ap.add_argument("--seed", type=int, default=None, help="jitter 隨機種子（可重現測試）")
    ap.add_argument("--version", action="store_true")
    a = ap.parse_args(argv)
    if a.version:
        print(__version__)
        return 0
    if not a.socket or not a.policy:
        ap.error("--socket 與 --policy 為必要參數")
    from .audit import AuditLog
    from .policy import PolicyError
    from .core import Governor
    from .server import EgressdServer, DATA_METHODS, ADMIN_METHODS
    try:
        audit = AuditLog(a.audit or (a.socket + ".audit.jsonl"))
        gov = Governor(a.policy, audit, seed=a.seed, lease_override=a.lease_s)
    except PolicyError as e:
        print(f"政策非法，拒絕啟動: {e}", file=sys.stderr)
        return 2
    admin_path = a.admin_socket or (a.socket + ".admin")
    srv = EgressdServer(a.socket, gov, methods=DATA_METHODS, mode=0o660)
    adm = EgressdServer(admin_path, gov, methods=ADMIN_METHODS, mode=0o600)
    import threading
    threading.Thread(target=adm.serve_forever, daemon=True).start()
    print(f"egressd {__version__} listening on {a.socket} "
          f"(admin {admin_path})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for p in (a.socket, admin_path):
            try:
                os.unlink(p)
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
