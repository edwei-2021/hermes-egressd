"""偽隨機真實 socket 工作負載（提案 §11 末段最後一道）。

每個固定種子 240 個請求（100–300 內）：真實 UDS framing＋多執行緒併發，
走**正式客戶端** EgressPolicy（本地假站 127.0.0.1）＝與生產同路徑。
五面：①客戶端請求（ok/err/rate/redirect-free/未註冊主機）②資料面直連
RPC 殭屍證（殭屍領證＋重複結帳）③policy 熱重載 ④admin 面
（breaker_reset／policy_get）⑤壞框架韌性（半行斷線）。
動作序列由種子**事先產生**；失敗時 seed＋尾段軌跡進日誌（CI 持久化）。

獨立 oracle：
  C1 無幽靈 HTTP：假站命中數 == 客戶端實際完成發出的請求數
  C2 每證一次終態：重複結帳第二次必非首次成功
  C3 例外分類合法：EgressError.code ∈ 契約拒因集；RETRY_AFTER 類必帶
     retry_after_s
  C4 tokens ∈ [0, burst]、epoch 單調、收尾 waiters 清零
全部流量僅 127.0.0.1／UDS；不主張 OS 非確定執行緒時序（提案明示）。
"""
import json
import random
import socket
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import DaemonCtl, base_policy
from egressd_client import EgressClient, EgressError, EgressRetryAfter, \
    EgressAdminClient


@pytest.fixture
def ctl(tmp_path):
    ds = []

    def make(**kw):
        d = DaemonCtl(tmp_path, **kw)
        ds.append(d)
        return d
    yield make
    for d in ds:
        d.kill9()


def egress_error(r):
    """RPC 回包是否為協定錯誤框架。"""
    return isinstance(r, dict) and r.get("error") is not None

SEEDS = [0x1A05, 0xD2A7]
N_ACTIONS = 240
# SPEC §6.7.3 l0.2 拒因集（客戶端側可見者）
REASONS = {"rate_exhausted", "no_slot", "global_rate_exhausted",
           "queued_ahead", "queue_full", "wait_timeout", "gate_disabled",
           "daemon_shutdown", "server_overloaded", "breaker_open",
           "bucket_removed", "state_unavailable", "daily_budget",
           "unknown_bucket", "bucket_mismatch", "no_bucket",
           # 客戶端本地拒因（生產路徑合法代碼）
           "no_bucket_map", "conn_closed", "complete_failed",
           "too_many_redirects"}

def bucket(**over):
    b = {"rate_per_min": 600000, "burst": 1000, "concurrency": 200,
         "protected": False}
    b.update(over)
    return b


def gate(**over):
    g = {"rate_per_min": 600000, "burst": 1000,
         "max_waiters_total": 256, "max_waiters_per_bucket": 128}
    g.update(over)
    return g


def _variant(i):
    if i == 0:
        buckets = {"fixture": bucket(rate_per_min=6000.0, gate_weight=3),
                   "rb": bucket(rate_per_min=6000.0, gate_weight=1),
                   "wl": bucket(rate_per_min=120.0, burst=10, gate_weight=1)}
    else:
        buckets = {"fixture": bucket(rate_per_min=6000.0, gate_weight=1),
                   "rb": bucket(rate_per_min=600.0, gate_weight=2)}
    return base_policy(buckets=buckets, domains={"localhost": "rb"},
                       egress_gate=gate(burst=3, rate_per_min=6000.0))


class App(BaseHTTPRequestHandler):
    hits = Counter()

    def do_GET(self):
        App.hits["n"] += 1
        code = {"ok": 200, "err": 500, "rate": 429}[self.path[1:]]
        self.send_response(code)
        if code == 429:
            self.send_header("Retry-After", "1")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        self.do_GET()

    def log_message(self, *a):
        pass


def gen_actions(seed):
    """事先產生動作序列：可重放，失敗軌跡有意義。"""
    rng = random.Random(seed)
    acts = []
    for _ in range(N_ACTIONS):
        k = rng.random()
        if k < 0.62:
            acts.append({"a": "req",
                         "u": rng.choice([
                             "http://127.0.0.1:{P}/ok",
                             "http://127.0.0.1:{P}/ok",
                             "http://127.0.0.1:{P}/err",
                             "http://127.0.0.1:{P}/rate",
                             "http://localhost:{P}/ok",
                             "http://127.0.0.9:{P}/ok"]),   # 未註冊→零 HTTP
                         "m": rng.choice(["GET", "GET", "POST"]),
                         "t": rng.choice([0, 0, 1.5, 3.0])})
        elif k < 0.72:
            acts.append({"a": "zomb"})
        elif k < 0.79:
            acts.append({"a": "zracq"})
        elif k < 0.88:
            acts.append({"a": "rw", "v": rng.randrange(2)})
        elif k < 0.95:
            acts.append({"a": "adm",
                         "op": rng.choice(["breaker_reset", "policy_get"])})
        else:
            acts.append({"a": "badframe"})
    return acts


class Bank:
    def __init__(self):
        self.lock = threading.Lock()
        self.zombies = []           # 直連殭屍證（尚未結帳）
        self.codes = Counter()      # 例外拒因統計
        self.http_ok = 0            # 客戶端完成往返的請求數
        self.sent = 0               # 發出的 req 動作數
        self.errors = []
        # T1（12-17 覆核）：宣稱覆蓋要實績計數，不靠「動作了生成就算」
        self.settled_pairs = 0      # 實際完成的首結成功＋重複拒的配對數
        self.epoch_track = []       # 每次改檔後同序列化下讀到的 epoch


def run_action(ctl, pc, ac, bank, act, port):
    a = act["a"]
    try:
        if a == "req":
            url = act["u"].format(P=port)
            with bank.lock:
                bank.sent += 1
            try:
                pc.request(act["m"], url, timeout_s=act["t"], timeout=10.0)
                with bank.lock:
                    bank.http_ok += 1
            except EgressError as exc:
                with bank.lock:
                    bank.codes[exc.code] += 1
                if isinstance(exc, EgressRetryAfter) and exc.retry_after_s is None:
                    bank.errors.append(f"C3 RETRY_AFTER 缺 retry_after_s：{exc.code}")
                if exc.code not in REASONS:
                    bank.errors.append(f"C3 未知拒因 {exc.code!r}")
        elif a == "zomb":
            with bank.lock:
                pid = bank.zombies.pop() if bank.zombies else None
            if pid is None:
                return
            oc = {"http_status": 200}
            r1 = ctl.rpc("complete", {"permit_id": pid, "outcome": oc,
                                      "error": None})
            r2 = ctl.rpc("complete", {"permit_id": pid, "outcome": oc,
                                      "error": None})
            first_ok = not egress_error(r1)
            dup = (egress_error(r2)
                   or not r2.get("result", {}).get("success", True)
                   or r2.get("result", {}).get("duplicate"))
            if first_ok and dup:
                with bank.lock:
                    bank.settled_pairs += 1
            else:
                bank.errors.append(f"C2 重複結帳 r1={r1} r2={r2}")
        elif a == "zracq":
            r = ctl.rpc("acquire", {"bucket": "fixture", "op": "zombie",
                                    "timeout_s": 0})
            if not egress_error(r) and "permit" in r.get("result", {}):
                with bank.lock:
                    bank.zombies.append(r["result"]["permit"]["permit_id"])
        elif a == "rw":
            # T1：改檔與 epoch 讀取同序列化（同一把鎖內），追蹤逐次 epoch
            with bank.lock:
                ctl.rewrite_policy(_variant(act["v"]))
                ctl.result("state", {"bucket": "fixture"})   # 觸發熱重載
                try:
                    bank.epoch_track.append(pc.gate_state()["epoch"])
                except Exception:               # 重載瞬間讀取容錯
                    pass
        elif a == "adm":
            if act["op"] == "breaker_reset":
                ac.breaker_reset("fixture", reason="randomized")
            else:
                ac.policy_get()
        elif a == "badframe":
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(10)
            s.connect(pc.socket_path)
            s.sendall(b'{"id": 1, "method": "gate_sta')   # 半行後斷線
            s.close()
    except Exception as exc:                        # noqa: BLE001 — 記帳彙整
        bank.errors.append(f"動作 {act} 例外：{exc!r}")


@pytest.mark.parametrize("seed", SEEDS)
def test_socket_randomized(ctl, seed):
    d = ctl(policy=_variant(0))
    App.hits = Counter()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), App)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        acts = gen_actions(seed)
        bank = Bank()
        pc = EgressClient(d.sock)
        ac = EgressAdminClient(d.admin_sock)
        # T1（12-17 覆核指定的另一解法）：隨機動作前先注入一組確定性
        # 首結＋重複結帳配對——宣稱覆蓋不再依賴排程運氣（CI 實測
        # seed 0xD2A7 的隨機 zomb/zracq 交錯可為零配對）
        pid0 = d.rpc("acquire", {"bucket": "fixture", "op": "zombie",
                                 "timeout_s": 0})
        assert "permit" in pid0.get("result", {}), pid0
        oc0 = {"http_status": 200}
        r1 = d.rpc("complete", {"permit_id": pid0["result"]["permit"]["permit_id"],
                                "outcome": oc0, "error": None})
        r2 = d.rpc("complete", {"permit_id": pid0["result"]["permit"]["permit_id"],
                                "outcome": oc0, "error": None})
        assert not egress_error(r1), r1
        assert (egress_error(r2)
                or not r2.get("result", {}).get("success", True)
                or r2.get("result", {}).get("duplicate")), r2
        bank.settled_pairs += 1
        eps = [pc.gate_state()["epoch"]]
        ts = [threading.Thread(
            target=lambda c: [run_action(d, pc, ac, bank, act, port)
                              for act in c],
            args=(acts[i::6],), daemon=True) for i in range(6)]
        t0 = time.time()
        for t in ts:
            t.start()
        for t in ts:
            t.join(90)
        assert all(not t.is_alive() for t in ts), "有執行緒卡住（socket 無回應？）"
        assert time.time() - t0 < 180
        eps.append(pc.gate_state()["epoch"])

        # C1 無幽靈 HTTP：命中數 == 客戶端完成往返數（成功者必曾持證發出；
        #    deny／未註冊主機零 HTTP；本機零重定向＝每請求至多一次命中）
        assert App.hits["n"] == bank.http_ok, \
            f"C1 命中 {App.hits['n']} != 往返 {bank.http_ok}"

        # C2 收尾：殘留殭屍證全部結清（首結必 ok）
        with bank.lock:
            left = list(bank.zombies)
        for pid in left:
            r = d.rpc("complete", {"permit_id": pid,
                                   "outcome": {"http_status": 200},
                                   "error": None})
            assert not egress_error(r), r

        # C4：tokens 界＋epoch 單調＋收尾等待者清零（最長預算 3s 已過）
        g = pc.gate_state()
        assert -1e-9 <= g["tokens"] <= g["burst"] + 1e-9, g
        assert eps[-1] >= eps[0], eps
        # T1（12-17 覆核）：逐次改檔在同一序列化下追蹤 epoch，
        # 每次讀取都不得低於前值（不是只比首尾兩點）
        assert len(bank.epoch_track) >= 1
        assert all(b >= a for a, b in zip(bank.epoch_track,
                                          bank.epoch_track[1:])), \
            f"epoch 倒退：{bank.epoch_track}"
        assert g["waiters_total"] == 0, g

        if bank.errors:
            tail = json.dumps(acts[-25:], ensure_ascii=False)
            pytest.fail(f"seed={seed:#x} 違反：\n"
                        + "\n".join(bank.errors[:10])
                        + f"\n動作尾段：{tail}")

        assert bank.sent == sum(1 for a in acts if a["a"] == "req")
        assert bank.http_ok > 0 and sum(bank.codes.values()) > 0   # 兩態都踩到
        assert bank.codes.get("no_bucket_map", 0) > 0             # 未註冊主機面
        zomb_done = sum(1 for a in acts if a["a"] == "zomb")
        assert zomb_done > 0
        # T1（12-17 覆核）：C2 的重複結帳覆蓋要有「實際成功配對」實績，
        # 生成 zomb 動作本身不構成證據
        assert bank.settled_pairs > 0, \
            f"seed={seed:#x} 無一組成功的首結＋重複結帳配對"
    finally:
        # T1（12-17 覆核）：本地 HTTP fixture 雙關——先停接受新連線，
        # 再關 listening socket（只 shutdown 會留 socket 佔用）
        srv.shutdown()
        srv.server_close()
