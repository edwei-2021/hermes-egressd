"""l0.2 有界服務層：雙 socket 共用一支 selector、連線層免緒准入、有界工作緒池。

提案 §7（正典）重點全數落地：
- 連線本身不佔工作緒：selector 執行緒只做非阻塞 accept／read／parse／
  write／deadline／close；池滿不排队 → server_overloaded（RETRY_AFTER 0.5）。
- 連線數上限 max_connections 跨兩個 socket 全域計數；超線先尽力回
  server_overloaded 一行再關連線（送不出去就當傳輸失敗）。
- 首行前有 frame deadline（line_read_timeout_s）、位元組上限
  （max_request_bytes）；每連線同瞬間至多一個 in-flight RPC，回應完整
  寫出前暫停讀取 → 管线自然序列化。
- 回應寫入走非阻塞＋5 秒寫入期限；超過 max_response_bytes 先改發精簡
  DENY_POLICY response_too_large，再關連線。acceptor 永不 sendall 阻塞。
- 工作緒池劃分（提案 §2）：acquire ≥ max_waiters_total+8、complete 8、
  其他 8，跨兩個 socket 全域適用（由 policy.server.max_workers 推）。
- 優雅關機：shutdown RPC 回應寫完才收聽；in-flight 排空逾時 → 出口碼 4。
- 日誌寫入失敗（StateError）於決策路徑：尽力回 state_unavailable 一行，
  進程 exit 3（fail-closed，提案 §3）。
"""
from __future__ import annotations

import json
import os
import selectors
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .core import RpcError
from .statestore import StateError
from . import __version__

DATA_METHODS = {"acquire", "complete", "state", "domains", "health",
                "gate_state", "page_close", "page_heartbeat"}
ADMIN_METHODS = {"breaker_reset", "shutdown", "policy_get", "health",
                 "daily_override"}
KNOWN_METHODS = DATA_METHODS | ADMIN_METHODS
_WRITE_DEADLINE_S = 5.0


def _err_line(rid, cls, code, msg, retry_after_s=None):
    e = {"class": cls, "code": code, "message": msg}
    if retry_after_s is not None:
        e["retry_after_s"] = retry_after_s
    return (json.dumps({"id": rid, "result": None, "error": e},
                       ensure_ascii=False) + "\n").encode()


def _reject_json_constant(value):
    raise ValueError(f"non-JSON numeric constant: {value}")


def _ok_line(rid, result):
    return (json.dumps({"id": rid, "result": result}, ensure_ascii=False)
            + "\n").encode()


class _Conn:
    """一條client連線的連線層狀態機（只由 selector 執行緒改寫）。"""
    __slots__ = ("sock", "addr", "face", "buf", "frame_deadline", "out",
                 "out_deadline", "inflight", "close_after", "done")

    def __init__(self, sock, addr, face):
        self.sock = sock
        self.addr = addr
        self.face = face              # frozenset：該連線可用方法
        self.buf = b""
        self.frame_deadline = None    # 由 server 用 monotonic 設定
        self.out = b""
        self.out_deadline = None
        self.inflight = False         # 已派工、回應尚未寫完
        self.close_after = False      # 協定錯誤：回應寫完即關
        self.done = False


class Daemon:
    """egressd 服務面（l0.2）。serve() 常駐於主執行緒，回傳程序出口碼。"""

    def __init__(self, governor, data_path, admin_path, *,
                 mode_data=0o660, mode_admin=0o600, backlog=None,
                 drain_s=2.0):
        self.g = governor
        cfg = governor.policy.get("server") or {}
        self.max_conn = int(cfg.get("max_connections", 128))
        if backlog is None:
            # 不拿 socket.SOMAXCONN 常數封頂：該常數是編譯期標頭值，WSL 上
            # 只有 128（實測），會把 640 連線的 listen 隊列壓回 128 → 突發
            # idle 連線 connect 得到 EAGAIN（kit G07 抓到）。listen() 的真實
            # 上限由核心依 net.core.somaxconn 自行夾取，直接給 max_conn。
            backlog = self.max_conn
        self.max_req = int(cfg.get("max_request_bytes", 65536))
        self.max_resp = int(cfg.get("max_response_bytes", 1048576))
        self.line_to = float(cfg.get("line_read_timeout_s", 5.0))
        self.drain_s = float(drain_s)
        total = int(cfg.get("max_workers", 64))
        # 池劃分（提案 §2）：complete 8＋其他 8，其餘給 acquire
        n_cmp, n_oth = 8, 8
        n_acq = max(8, total - n_cmp - n_oth)
        gate = governor.policy.get("egress_gate")
        if gate and n_acq < int(gate["max_waiters_total"]) + 8:
            raise ValueError("max_workers 不足以容納全域等待者（提案 §2）")
        self._pools = {
            "acq": ThreadPoolExecutor(max_workers=n_acq,
                                      thread_name_prefix="eg-acq"),
            "cmp": ThreadPoolExecutor(max_workers=n_cmp,
                                      thread_name_prefix="eg-cmp"),
            "oth": ThreadPoolExecutor(max_workers=n_oth,
                                      thread_name_prefix="eg-oth"),
        }
        self._sems = {"acq": threading.BoundedSemaphore(n_acq),
                      "cmp": threading.BoundedSemaphore(n_cmp),
                      "oth": threading.BoundedSemaphore(n_oth)}
        self._listeners = {}          # sock -> face（frozenset）
        for p, face, mode in ((data_path, DATA_METHODS, mode_data),
                              (admin_path, ADMIN_METHODS, mode_admin)):
            try:
                os.unlink(p)          # 清除殘 SOCKET（上一代崩潰殘留）
            except OSError:
                pass
            ls = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            ls.bind(p)
            os.chmod(p, mode)
            ls.listen(backlog)
            ls.setblocking(False)
            self._listeners[ls] = face
        self._sel = selectors.DefaultSelector()
        for ls in self._listeners:
            self._sel.register(ls, selectors.EVENT_READ, data=None)
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self._sel.register(self._wake_r, selectors.EVENT_READ,
                           data="__wake__")
        self._lock = threading.Lock()  # 守 conn.out／n_inflight
        self._conns = {}               # fd -> _Conn
        self._n_inflight = 0
        self._stop_listening = False
        self._shutdown_requested = False
        self._shutdown_begun = False
        self._shutdown_finished = False
        self._shutdown_conn = None
        self._shutdown_rid = None
        self._drain_deadline = None
        self.exit_code = 0

    # ---------- 對 pool 執行緒的唯一介面 ----------
    def _respond(self, conn, line: bytes, counts=False):
        """把回應位元組交給 selector（自我喚醒管道）。
        counts=True：這一行清掉一個已派工的 in-flight（pool 任務）。"""
        with self._lock:
            conn.out += line
            if counts:
                self._n_inflight -= 1
        try:
            os.write(self._wake_w, b"\x01")
        except OSError:
            pass

    def _pool_of(self, method):
        if method == "acquire":
            return "acq"
        if method == "complete":
            return "cmp"
        return "oth"

    # ---------- 派工 ----------
    def _dispatch(self, conn, line: bytes):
        # 逐幀重計行時限（提案 §2:55「resets for each subsequent frame」）：
        # 派工即代表該幀已完整送達，長管線串行處裡不得被「首行逾時」誤殺。
        conn.frame_deadline = time.monotonic() + self.line_to
        rid = None
        try:
            obj = json.loads(line, parse_constant=_reject_json_constant)
            if not isinstance(obj, dict) or \
                    not isinstance(obj.get("method"), str):
                raise ValueError("非請求物件")
            rid = obj.get("id")
            method = obj["method"]
            params = obj.get("params")
            if not isinstance(params, dict):
                params = {}
        except Exception:
            conn.buf = b""
            conn.inflight = True
            self._respond(conn, _err_line(None, "DENY_POLICY", "bad_json",
                                          "非單行 JSON 請求"))
            conn.close_after = True
            return
        if method not in conn.face:
            conn.inflight = True
            if method in KNOWN_METHODS:
                self._respond(conn, _err_line(
                    rid, "DENY_POLICY", "method_not_allowed",
                    f"方法 {method} 不允許於此 socket"))
            else:
                self._respond(conn, _err_line(
                    rid, "DENY_POLICY", "unknown_method",
                    f"無此方法 {method!r}"))
            return
        pool = self._pool_of(method)
        if not self._sems[pool].acquire(blocking=False):
            # 池滿不排队：連線層直接拒，等價對手的 429（提案 §3/§7）
            conn.inflight = True
            self._respond(conn, _err_line(
                rid, "RETRY_AFTER", "server_overloaded",
                "工作緒池已滿", 0.5))
            return
        conn.inflight = True
        with self._lock:
            self._n_inflight += 1
        self._pools[pool].submit(self._task, conn, rid, method, params)

    def _task(self, conn, rid, method, params):
        sem = self._sems[self._pool_of(method)]
        try:
            try:
                if method == "shutdown":
                    with self._lock:
                        if self._shutdown_requested:
                            duplicate = True
                        else:
                            duplicate = False
                            self._shutdown_requested = True
                            self._shutdown_conn = conn
                            self._shutdown_rid = rid
                    if duplicate:
                        self._respond(conn, _err_line(
                            rid, "RETRY_AFTER", "daemon_shutdown",
                            "shutdown already in progress", 0.5), counts=True)
                        return
                    try:
                        os.write(self._wake_w, b"\x01")
                    except OSError:
                        pass
                    self.g.begin_shutdown()
                    self._shutdown_begun = True
                    # The selector owns the drain, snapshot, and final reply.
                    # Keep this request counted until that reply is queued.
                    return
                result = self._call(method, params)
                line = _ok_line(rid, result)
            except RpcError as e:
                line = _err_line(rid, e.cls, e.code, e.message,
                                 getattr(e, "retry_after_s", None))
            except StateError as e:
                # 帳簿决策失敗：尽力送一行，進程即刻 exit 3（fail-closed）
                try:
                    conn.sock.sendall(_err_line(rid, "BLOCKED",
                                                "state_unavailable",
                                                f"狀態層失敗：{e.message}"))
                except OSError:
                    pass
                os._exit(3)
            except Exception as e:              # 抵箍 → 協定層錯誤，不假成功
                if method == "shutdown" and self._shutdown_requested:
                    self.g.audit.emit("state_snapshot_failed", code="io",
                                      detail=f"shutdown setup failed: {e}")
                    os._exit(3)
                line = _err_line(rid, "BLOCKED", "internal",
                                 f"{type(e).__name__}: {e}")
            if len(line) > self.max_resp:
                # 精簡錯誤可送就換精簡，否則關連線（提案 §2）
                compact = _err_line(rid, "DENY_POLICY", "response_too_large",
                                    "回應超過上限")
                line = compact if len(compact) <= self.max_resp else b""
            self._respond(conn, line, counts=True)
        except Exception:
            # _respond 之前任何意外：歸還額度，避免計數洩漏
            self._respond(conn, _err_line(rid, "BLOCKED", "internal",
                                          "服務內部錯誤"), counts=True)
        finally:
            sem.release()

    def _call(self, method, params):
        g = self.g
        if method == "acquire":
            return g.acquire(params.get("bucket"), params.get("op"),
                             params.get("timeout",
                                        params.get("timeout_s", 0)),
                             params.get("trace_id"), params.get("host"),
                             params.get("page_id"), params.get("phase"),
                             params.get("context_id"), params.get("top_target_id"),
                             params.get("page_capability"),
                             params.get("egress"))
        if method in ("page_close", "page_heartbeat"):
            return g.page_control("close" if method == "page_close" else "heartbeat",
                                  params.get("bucket"), params.get("page_id"),
                                  params.get("context_id"),
                                  params.get("top_target_id"),
                                  params.get("page_capability"))
        if method == "complete":
            return g.complete(params.get("permit_id"), params.get("outcome"),
                              params.get("error"),
                              url=params.get("url"),
                              location=params.get("location"))
        if method == "breaker_reset":
            return g.breaker_reset(params.get("bucket"),
                                   params.get("reason"),
                                   params.get("egress"))
        if method == "state":
            return g.state_snapshot(params.get("bucket"))
        if method == "gate_state":
            return g.gate_state()
        if method == "domains":
            return g.domains_map()
        if method == "policy_get":
            return g.policy_get()
        if method == "daily_override":
            return g.daily_override(params)
        if method == "health":
            return g.health()
        if method == "shutdown":
            g.shutdown()
            self._shutdown_requested = True
            return {"ok": True, "version": __version__}
        raise RpcError("DENY_POLICY", "unknown_method",
                       f"無此方法 {method!r}")

    # ---------- selector 主迴圈 ----------
    def _close(self, conn):
        conn.done = True
        self._conns.pop(conn.sock.fileno(), None)
        try:
            self._sel.unregister(conn.sock)
        except Exception:
            pass
        try:
            conn.sock.close()
        except OSError:
            pass

    def _register(self, ls, face):
        # Drain a burst of pending connects rather than accepting only one
        # per selector iteration. Bound each batch to preserve event fairness.
        for _ in range(min(128, self.max_conn)):
            try:
                csock, addr = ls.accept()
            except (BlockingIOError, PermissionError, OSError):
                return
            fd = csock.fileno()
            if fd is None or len(self._conns) >= self.max_conn:
                try:
                    csock.settimeout(0.2)
                    csock.sendall(_err_line(None, "RETRY_AFTER",
                                            "server_overloaded",
                                            "連線數已達上限", 0.5))
                except OSError:
                    pass
                try:
                    csock.close()
                except OSError:
                    pass
                self.g.audit.emit("conn_overflow", max=self.max_conn)
                continue
            csock.setblocking(False)
            conn = _Conn(csock, addr, face)
            conn.frame_deadline = time.monotonic() + self.line_to
            self._conns[fd] = conn
            self._sel.register(csock, selectors.EVENT_READ, data=conn)

    def _start_shutdown_drain(self, now):
        self._stop_listening = True
        self._drain_deadline = now + self.drain_s
        for ls in self._listeners:
            try:
                self._sel.unregister(ls)
            except (KeyError, ValueError):
                pass
            ls.close()

    def _other_work_drained(self):
        control = self._shutdown_conn
        with self._lock:
            if self._n_inflight != 1:
                return False
            return all(c is control or (not c.inflight and not c.out)
                       for c in self._conns.values())

    def serve(self):
        sel = self._sel
        try:
            while True:
                now = time.monotonic()
                if self._shutdown_requested and not self._stop_listening:
                    self._start_shutdown_drain(now)
                if (self._shutdown_finished and self._stop_listening
                        and not self._conns and self._n_inflight == 0):
                    return self.exit_code
                if self._drain_deadline is not None and \
                        now > self._drain_deadline:
                    self.exit_code = 4
                    return self.exit_code
                if (self._stop_listening and self._shutdown_begun
                        and not self._shutdown_finished
                        and self._other_work_drained()):
                    try:
                        self.g.finish_shutdown()
                    except (StateError, OSError):
                        self.exit_code = 3
                        return self.exit_code
                    self._shutdown_finished = True
                    control = self._shutdown_conn
                    if control is not None:
                        control.close_after = True
                        self._respond(control, _ok_line(
                            self._shutdown_rid,
                            {"ok": True, "version": __version__}), counts=True)
                if self._stop_listening and not self._conns and \
                        self._n_inflight == 0:
                    return self.exit_code
                for ls, face in list(self._listeners.items()):
                    if not self._stop_listening:
                        self._register(ls, face)
                # 連線層期限掃描
                for conn in list(self._conns.values()):
                    if conn.done:
                        continue
                    if self._stop_listening and not conn.inflight \
                            and not conn.out:
                        self._close(conn)   # 排空開始：閒置連線直接收掉
                        continue
                    if conn.out and conn.out_deadline is not None and \
                            now > conn.out_deadline:
                        self._close(conn)     # 寫入逾時：斷線
                        continue
                    if not conn.inflight and not conn.out and \
                            now > conn.frame_deadline:
                        conn.inflight = True
                        self._respond(conn, _err_line(
                            None, "DENY_POLICY", "bad_request",
                            "首行逾時或請求不完整"))
                        conn.close_after = True
                timeout = 0.05
                events = sel.select(timeout)
                for key, ev in events:
                    if key.data == "__wake__":
                        try:
                            os.read(self._wake_r, 4096)
                        except OSError:
                            pass
                        continue
                    if key.data is None:
                        continue        # 監聽 socket：accept 於迴圈頭已處理
                    conn = key.data
                    if conn.done:
                        continue
                    if ev & selectors.EVENT_WRITE:
                        self._pump_write(conn)
                    elif ev & selectors.EVENT_READ:
                        self._pump_read(conn)
                # 狀態同步：回應佇列非空的連線改掛 WRITE；
                # R2（提案 §7）：每連線至多一枚在途 RPC——in-flight 期間
                # 暫停讀取（unregister），避免「讀取持續累積＋後續幀
                # 誤判」與空轉；回應寫完 inflight 轉假後自然回掛 READ。
                for conn in list(self._conns.values()):
                    if conn.done:
                        continue
                    with self._lock:
                        has_out = bool(conn.out)
                    want = (selectors.EVENT_WRITE if has_out
                            else (0 if conn.inflight
                                  else selectors.EVENT_READ))
                    try:
                        cur = self._sel.get_key(conn.sock)
                    except KeyError:
                        cur = None   # 已被 unregister（R2 暫停讀取）
                    if cur is None:
                        if want:
                            try:
                                self._sel.register(conn.sock, want,
                                                   data=conn)
                            except Exception:
                                pass
                    elif cur.events != want:
                        if want:
                            self._sel.modify(conn.sock, want, data=conn)
                        else:
                            self._sel.unregister(conn.sock)
        finally:
            if self.exit_code == 0:
                self.exit_code = 0
            for p in list(self._listeners):
                try:
                    self._sel.unregister(p)
                except Exception:
                    pass
                p.close()
            for conn in list(self._conns.values()):
                self._close(conn)
            for p in self._pools.values():
                p.shutdown(wait=False, cancel_futures=True)
            try:
                sel.close()
                os.close(self._wake_r)
                os.close(self._wake_w)
            except OSError:
                pass

    def _pump_read(self, conn):
        try:
            chunk = conn.sock.recv(65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            self._close(conn)
            return
        if not chunk:
            self._close(conn)
            return
        conn.buf += chunk
        conn.frame_deadline = time.monotonic() + self.line_to
        nl = conn.buf.find(b"\n")
        if nl >= 0:
            # R2（提案 §7）：max_request_bytes 管「單一幀（含換行）」，
            # 不是緩衝區多幀總和——舊寫法把管線堆疊的合法小幀誤當
            # 一個超大幀，回 bad_request 斷線（契約錯誤）。
            if nl + 1 > self.max_req:
                conn.inflight = True
                self._respond(conn, _err_line(None, "DENY_POLICY",
                                              "bad_request",
                                              "請求超過位元組上限"))
                conn.close_after = True
                return
            if not conn.inflight:
                line, _, conn.buf = conn.buf.partition(b"\n")
                self._dispatch(conn, line)
        elif len(conn.buf) > self.max_req:
            # 尚無換行且已超過單幀上限：首幀永遠裝不下 → 協定錯誤斷線
            conn.inflight = True
            self._respond(conn, _err_line(None, "DENY_POLICY",
                                          "bad_request",
                                          "請求超過位元組上限"))
            conn.close_after = True
            return
        if len(conn.buf) > self.max_req + 65536:
            # 有界尾緩衝（不變式⑤）：對端在響應未回前狂堆小幀＝濫用，
            # 上限＝單幀上限＋一個 recv 塊；超出即協定錯誤收線。
            conn.inflight = True
            self._respond(conn, _err_line(None, "DENY_POLICY",
                                          "bad_request",
                                          "連線緩衝超過上限"))
            conn.close_after = True
            return

    def _pump_write(self, conn):
        with self._lock:
            data = conn.out
        if not data:
            return
        if conn.out_deadline is None:
            conn.out_deadline = time.monotonic() + _WRITE_DEADLINE_S
        try:
            n = conn.sock.send(data)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            self._close(conn)
            return
        with self._lock:
            conn.out = conn.out[n:]
            rest = bool(conn.out)
        if not rest:
            conn.out_deadline = None
            if conn.close_after:
                self._close(conn)
            else:
                conn.inflight = False
                conn.frame_deadline = time.monotonic() + self.line_to
                if b"\n" in conn.buf:
                    line, _, conn.buf = conn.buf.partition(b"\n")
                    self._dispatch(conn, line)  # 管線：接續派工下一幀
