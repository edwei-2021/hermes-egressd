# 設計稿：崩潰後治理狀態持久化（H0-02）

狀態：**已准（Ed「準囉」，A 案）＋已實作**——落地於 SPEC §6.6＋`egressd/statestore.py`，91 passed。

## 1. 因果鏈（為什麼非做不可）

1. 現在所有治理狀態（每日用量、令牌、熔斷級數、在途許可證）都在記憶體。
2. daemon 崩潰∕重開∕升級 → 狀態歸零、进程重來。
3. 歸零＝當日配額回復滿格＋熔斷消失 → 被 429 鎖過的站立刻又滿速打過去。
4. 這正是当初請求風暴的復活路徑：**治理層自己成了漏洞**。
5. 所以：治理狀態必須比进程長命。重啟後的第一個請求，看到的必須是崩潰前的世界。

## 2. 設計原則

* **決策即落盤（journal 優先）**：append-only 事件日誌是唯一真相源，記憶體只是它的快取。開檔即寫、不覆寫。
* **單寫者**：同一狀態目錄同時只准一個 daemon。第二實例啟動即拒（不是排队、不是搶鎖）。
* **fail-closed 啟動**：狀態讀不到∕讀不懂 → 拒絕開工（exit 3）。寧可全站停工等人工，不假裝「今天還沒用過」——後者比停工危險。
* **崩潰路徑不需要「修復」邏輯**：append-only＋重放，天然沒有半個狀態；唯一可能的殘缺是**最後半行**（寫到一半斷電），規則明確（見 §4）。

## 3. 機制

```
~/.hermes/state/egressd/            ← 放 Linux 原生磁碟，不放 /mnt/d（9P 的 rename/fsync 語意不可靠）
  state.lock          ← flock 單寫鎖（持有到进程退出）
  journal.jsonl       ← append-only：acquire/complete/breaker_*/reset/lease_expired
  snapshot.json       ← 壓縮快照（atomic rename 換新）
```

* **寫入**：每次狀態決策（發證∕歸證∕熔斷跳變∕租約回收）append 一行 JSON：`{seq, ts, event, bucket, ...}`。
  * 熔斷類跳變（breaker_open/half_open/close/reset）：`flush + os.fsync`——這是保命事件，遲 1ms 無所謂。
  * acquire∕complete 高頻行：緩衝 append（OS page cache 寫入，程序死不會丟；**主機∕WSL 整機死**可能丟緩衝視窗內的最後幾十行）。
* **啟動**：`flock 拿鎖 → 讀 snapshot → 重放 snapshot 之後的 journal → 開工`，寫 `state_replay` 稽核（還原了多少 daily∕熔斷）。
* **壓縮（可推導的門檻）**：journal 超過 **50,000 行或 15 分鐘**即觸發 snapshot＋截斷。依據：重放預算 ≤1 秒（5 萬行 JSONL 解析在本機 ≈0.5s）；15 分鐘上限保證「最壞重放時間」與流量無關。
* **正常退出**：寫 `shutdown` 事件＋最終 snapshot（下次啟動零重放）。

## 4. 完整性規則（可判定的，不含糊）

* snapshot 寫法：`snapshot.json.new` 全寫＋fsync → `rename` 原子換名。任何時刻至少有一份完整 snapshot。
* journal 重放：只有**最後一行**允許不完整（JSON 解析失敗→丟棄该行並寫 `journal_tail_dropped` 稽核）；中途任何一行壞 → 整份視為損壞 → **exit 3**（fail-closed）。
* schema 欄位 `state_version`：不相容 → exit 3，等人工遷移（人工清狀態＝明示承認「今日歸零」，寫 `state_reset_manual` 稽核）。

## 5. 取捨（要 Ed 拍板的一點）

| 方案 | kill -9 後 daily 誤差 | 代價 |
|---|---|---|
| A（本稿）：高頻行緩衝、熔斷行 fsync | ≤ 緩衝視窗內最後幾十筆（不會歸零） | 零延遲 |
| B（極嚴）：每行 fsync | 0 | 每次領證多一次磁碟同步（高頻桶可測得延遲） |

我推 A：出口閘門的威脅模型是「daemon 死掉重來就重新-full-speed」，A 已消滅這個威脅；整機死＋緩衝丟＋恰好超額的複合機率，用 A 的誤差（幾十筆）仍遠小於一次風暴。若 Ed 要 B，改一行 flag。

## 6. 介面∕稽核增量

* CLI：`--state-dir PATH`（預設 `<socket>.state.d`）。缺目錄→自動建。
* 新稽核事件：`state_replay`(lines, snapshot_ts) · `state_snapshot_written`(journal_truncated) · `state_corrupt`(reason) · `second_instance_refused` · `journal_tail_dropped` · `state_reset_manual`。
* exit code 新增：**3＝狀態損壞∕鎖被佔**（不同於 2＝政策非法）。

## 7. 出口測試（P2 閘門的一部分，實作時同 commit）

1. 領一批證 → `kill -9` → 重啟同 state-dir：daily 用量、熔斷級數、未過期 permit 仍在（`state` 可見）。
2. 對同一 state-dir 起第二個 daemon → exit 3，第一實例不受影響。
3. 手工把 journal 中間一行改壞 → 重啟 exit 3（fail-closed）。
4. 只有尾行壞 → 丟尾行、正常開工＋稽核。
5. 正常 shutdown → 重啟零重放、daily 連續。
6. 壓縮觸發後重啟 → snapshot＋短 journal 重放結果與不壓縮一致。
