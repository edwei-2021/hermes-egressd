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
    ap.add_argument("--state-dir", default=None,
                    help="治理狀態目錄（H0-02；預設 <socket>.state.d，"
                         "傳空字串＝停用持久化）")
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
    from .server import Daemon
    from .statestore import StateStore, StateError
    audit = None
    try:
        audit = AuditLog(a.audit or (a.socket + ".audit.jsonl"))
    except OSError as e:
        print(f"稽核檔開不起來，拒絕啟動: {e}", file=sys.stderr)
        return 2
    store = None
    state_dir = a.state_dir if a.state_dir is not None else (a.socket + ".state.d")
    if state_dir:
        try:
            # 單寫鎖先於載入：第二個 daemon 立刻被擋（design §3）
            store = StateStore(state_dir, audit)
        except StateError as e:
            audit.emit("second_instance_refused" if e.code == "locked"
                       else "state_corrupt", code=e.code, detail=e.message)
            print(f"狀態層拒絕啟動（{e.code}），fail-closed: {e.message}",
                  file=sys.stderr)
            return 3
        except OSError as e:
            print(f"狀態層 I/O 失敗，fail-closed: {e}", file=sys.stderr)
            return 3
    try:
        gov = Governor(a.policy, audit, seed=a.seed, lease_override=a.lease_s,
                       store=store,
                       override_path=(
                           os.path.join(state_dir, "budget_override.json")
                           if state_dir else None))
    except PolicyError as e:
        print(f"政策非法，拒絕啟動: {e}", file=sys.stderr)
        return 2
    except StateError as e:
        if e.code == "misconfig":   # 啟用閘∕空 state-dir＝設定誤用（SPEC §4.9）
            print(f"設定誤用，拒絕啟動: {e.message}", file=sys.stderr)
            return 2
        audit.emit("state_corrupt", code=e.code, detail=e.message)
        print(f"狀態層拒絕啟動（{e.code}），fail-closed: {e.message}",
              file=sys.stderr)
        return 3
    except OSError as e:
        print(f"啟動時狀態 I/O 失敗，fail-closed: {e}", file=sys.stderr)
        return 3
    admin_path = a.admin_socket or (a.socket + ".admin")
    try:
        daemon = Daemon(gov, a.socket, admin_path)
    except ValueError as e:      # 池容量不足以容納等待者＝設定誤用
        print(f"設定誤用，拒絕啟動: {e}", file=sys.stderr)
        return 2
    print(f"egressd {__version__} listening on {a.socket} "
          f"(admin {admin_path})", flush=True)
    code = 0
    try:
        code = daemon.serve()    # 優雅關機：排空 0／排空逾時 4
    except KeyboardInterrupt:
        code = 4  # interrupted without a completed final snapshot
    finally:
        for p in (a.socket, admin_path):
            try:
                os.unlink(p)
            except OSError:
                pass
        if code != 4:
            audit.close()
    if code == 4:
        # ThreadPoolExecutor's interpreter exit hook waits for blocked workers.
        # The bounded failed-drain path must terminate with a nonzero status.
        os._exit(4)
    return code


if __name__ == "__main__":
    sys.exit(main())
