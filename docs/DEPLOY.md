# hermes-egressd 部署 runbook（本機正式機，P5 Stage B）

狀態：**部署中**（Stage B）。本檔與 `systemd/user/hermes-egressd.service`、
`policy/buckets.yaml`、`scripts/smoke_prod_daemon.py` 同批入庫（B-5 回滾基線
tag `p5-sidecar-wiring`）。

## 0. 路徑正典

| 項目 | 路徑 | 說明 |
|---|---|---|
| 程式∕venv | `~/Rebuild202612/hermes-egressd/.venv/bin/python` | 絕對路徑進 unit（systemd PATH 不含 `~/.local/bin` 教訓） |
| 政策 | `~/Rebuild202612/hermes-egressd/policy/buckets.yaml` | 每數字附推導；變更走 PR＋reload 守衛（R1） |
| 資料面 socket | `/run/user/1000/hermes-egressd/egressd.sock` (0660) | tmpfs，重開機自然重建 |
| 管理面 socket | `/run/user/1000/hermes-egressd/egressd.sock.admin` (0600) | 僅操作者本人 |
| 治理狀態 | `~/.hermes/data/egressd/state/` | **持久碟**（預設在 tmpfs 會重開機丟狀態——12-18 修正） |
| 稽核 | `~/.hermes/logs/egressd_audit.jsonl` | JSONL，事件目錄見 SPEC §8 |

## 1. 安裝／啟用（一次性）

```bash
mkdir -p ~/.config/systemd/user ~/.hermes/data/egressd/state
chmod 700 ~/.hermes/data/egressd/state
loginctl enable-linger $USER          # 本機已 Linger=yes（12-18 實測）
cp systemd/user/hermes-egressd.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now hermes-egressd
```

驗證：`systemctl --user status hermes-egressd`（active/running）＋
`scripts/smoke_prod_daemon.py` 三條路全綠（見 §3）。

## 2. 停止紀律（SPEC §6.7.6，紅線）

* **停止只准** `systemctl --user stop hermes-egressd`——unit 的 `ExecStop` 會
  同步走管理面 `shutdown` RPC（`scripts/admin_shutdown.py`）等到行程真正退出；
  **禁止**裸 `kill`（會跳過快照∕截斷紀律）。
* 崩潰∕重啟語意：`Restart=on-failure`；退出碼 2（政策非法）∕3（狀態層）
  →留可見失敗態**不重啟**，等人修（`RestartPreventExitStatus=2 3`）。
* 任何重開機∕關機動作只由 Ed 決定（1206B 紅線）；B-4 跨重啟驗證等 Ed 指定時機。

## 3. 三條路煙測（B-3）

前提：daemon 在跑。政策需含 `smoke_loopback` 桶＋`127.0.0.1∕localhost` 域名。

```bash
cd ~/Rebuild202612/hermes-egressd
.venv/bin/python scripts/smoke_prod_daemon.py     # 全流量只打 127.0.0.1
```

| 路 | 工具 | 判定 |
|---|---|---|
| requests | `examples/requests_scrape.py` | 200∕ledger 收口，exit 0 |
| 瀏覽器 | `examples/browser_scrape.py` | fixture hits＝導航數、`ledger_open=0`、`in_use=0` |
| 看門狗 | 只讀面 `gate_state`∕`health` | 兩 RPC 皆回 dict、零申請 |

證據：各條印 JSON＋末行 `SMOKE_OK`；daemon 側留 `egressd_audit.jsonl`。

## 4. 政策變更∕重載

改 `policy/buckets.yaml` → PR（CI 綠）→ 本機 `git pull` →
`systemctl --user restart hermes-egressd`（重載走快照紀律；熱啟用閘未鋪，
見 SPEC §6.7.8 部署順序）。政策檔非法 → daemon 拒起（exit 2）＋unit 留失敗態。

## 5. 回滾（B-5）

```bash
systemctl --user disable --now hermes-egressd
rm ~/.config/systemd/user/hermes-egressd.service && systemctl --user daemon-reload
git -C ~/Rebuild202612/hermes-egressd describe --tags   # p5-sidecar-wiring
```

舊鏈未被本計畫改動（Q2 界線：接線＝基礎建設＋煙測證明），回滾＝停用單元即可，
未接線的任務照舊跑。已領未還的證由 daemon lease 到期自動保守處理（H1 語意）。

## 6. 客戶端接線（L4 起點，不在本計畫改寫範圍）

* requests 系：`examples/requests_scrape.py`（EgressClient 是唯一准用入口）
* 瀏覽器：`examples/browser_scrape.py`（ManagedBrowser＋AuthenticatedProxy）
* 未在册主機＝客戶端 `no_bucket_map` fail-closed（請求不外出）；要放行的站
  一律走政策 PR 加桶＋推導。
