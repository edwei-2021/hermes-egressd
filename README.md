# hermes-egressd — L0 出口速率治理層

全域對外請求的「發證機關」：決定**准不准發、等多久、這個站要不要鎖起來**。
控制面與流量面分離——daemon 經手決策，**不碰任何 HTTP 位元組**；
真實請求由 `egressd_client.EgressClient`（上層唯一准用入口）執行。

* 完整規格（介面逐參數定義、熔斷狀態機、錯誤正典、測試覆蓋矩陣）：**[docs/SPEC.md](docs/SPEC.md)**
* 政策檔樣板：`policy/buckets.example.yaml`（速度參數唯一來源）
* 部署單元：`systemd/egressd.service`

## 快速開始

```bash
python3 -m venv .venv
.venv/bin/pip install pyyaml requests pytest

# 1) 起 daemon（用測試政策）
cp policy/buckets.example.yaml policy/buckets.yaml
.venv/bin/python -m egressd --socket /tmp/egressd.sock --policy policy/buckets.yaml
#    非法政策檔會直接 exit 2，並把原因印在 stderr

# 2) 上層這樣用（任何腳本抓外面一律走這裡）
.venv/bin/python - <<'PY'
from egressd_client import EgressClient, EgressError
c = EgressClient("/tmp/egressd.sock", default_trace_id="demo")
try:
    r = c.get("http://127.0.0.1:8080/ok", op="hello")
    print(r.status_code, r.json())
except EgressError as e:
    print("被 L0 擋下：", e.class_, e.code, e.retry_after_s)
PY

# 3) 跑全套測試（62 案；全程只打 127.0.0.1 本地假站，不碰外部網站）
.venv/bin/python -m pytest tests -q
```

## 目錄

```
egressd/            daemon（policy/core/audit/server/__main__）
egressd_client.py   被認可客戶端（上層唯一准用抓取入口）
tests/              62 案：協定、速率、熔斷、政策熱重載、客戶端、稽核覆蓋
policy/             buckets.example.yaml（政策唯一來源）
docs/SPEC.md        L0 介面正典 ★審查從這裡讀
systemd/            egressd.service
scripts/            run_dev.sh
```

## 紅線

* 上層嚴禁繞過 `EgressClient` 直接抓站、嚴禁自帶 sleep／retry 常數（參數只在政策檔）。
* 測試嚴禁打外部真實網站；嚴禁 TLS 攔截。
* repo 嚴禁密鑰／個資；政策檔引用 token 只用環境變數名稱。
* `breaker_reset` 是人工權限操作（必附 reason 留痕），自動化任務一準禁呼叫。
