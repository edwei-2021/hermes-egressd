# H1-05 出口全局總閘＋DRR 公平仲裁 — 審核規格書 v4

狀態：**審核稿 v4，待外部複審通過後才實作**。實作未動，本檔僅為規格。
- 版本譜系：v1 純硬上限（`6343b36`）→ v2 加權輪轉（`be94c23`）→ v3 首版 DRR（`ceeb25c`）→ **v4＝依 v3 外部審查（原檔入庫：`docs/reviews/2026-12-16-h1-05-v3-external-review.md`）全盤修訂**：release blocker V3-01～08 全修；V3-09～15 契約／測試修正全收。
- 前輪審查（v2→v3）：`docs/reviews/2026-12-16-h1-05-v2-external-review.md`。

**V3 條目 → 本檔落點**：

| 條目 | 落點 | | 條目 | 落點 |
|---|---|---|---|---|
| V3-01 active visit 持久化 | §6.3 | | V3-09 分階段定 reason | §5.1 |
| V3-02 pass 有界∕停損 | §6.3 ∕ §6.5 | | V3-10 gate_state 停用態 | §5.3 |
| V3-03 全等待者 deadline 堆 | §6.1 ∕ §6.6 | | V3-11 GEP 先於桶查找 | §7 |
| V3-04 Condition 喚醒協定 | §3 ∕ §6.6 | | V3-12 撤回數值上界 | §6.4 |
| V3-05 連線層獨立限額 | §8 | | V3-13 驗證器細則 | §4 |
| V3-06 桶退役語意 | §9 | | V3-14 合規包發布方式 | §10 |
| V3-07 取消回包契約∕關機排空 | §5.1 ∕ §8.3 | | V3-15 A08∕FN-14 斷言重寫 | §14 |

## 0. 基線與定位（審核者先讀這裡）

| 項目 | 值 |
|------|----|
| Repo（public） | `https://github.com/edwei-2021/hermes-egressd` |
| 本機工作目錄 | `/home/kevin/Rebuild202612/hermes-egressd` |
| 代碼基線 | 代碼自 `be94c23` 起零變動（v3/v4 為純文件 commit）；本檔随 v4 commit |
| 介面正典 | `docs/SPEC.md` v0.3（介面版本 `l0.1`）；本規格生效後升 v0.4∕`l0.2` |
| 現行測試基準 | repo 92 案全綠（CI collected 為準）；外部合規包 12 案（本機 zip——§10 改版為 vendored＋校驗） |
| 本規格動到的檔案 | `egressd/policy.py`、`egressd/core.py`、`egressd/statestore.py`、`egressd/server.py`（新方法＋連線層限額＋關機排空）、`egressd_client.py`（`_DENY_MAP` 新增映射）、`docs/SPEC.md`、新測試 `tests/test_global_gate.py`、vendored `conformance/` |
| 合規紅線 | 測試流量只打 `127.0.0.1` fixture；零密鑰零個資入 repo；L0 不碰外部網站 |
| 誠實上限 | 本地測試**無法證明**生產流量必經 `acquire`；部署計畫須盤點必須改接 `acquire` 的 client（§13） |

## 1. 病根（同 v2∕v3）

桶間零閘門：N 桶同全速→出口總量無人管；飽和競爭無仲裁→插隊無上限、小需求者可被餓死。本規格補：**全局速率閘**＋**跨喚醒持久化的整數量子 DRR**。

## 2. 目標／非目標

**目標**
- 出口總速率上限（全桶共用令牌池），政策明確開啟、預設停用；停用態對現存測試零干擾。
- 飽和且本地合格的桶，長期發證份額收斂權重比例（§6.4 條件式措辭；本輪**不**宣稱數值上界，V3-12）。
- 崩潰重放跨政策 epoch 不誤讀歷史；**任何 externally visible 的發證∕取消，其 epoch 必先已落帳**（V3-08）。
- 調度步有界終止（鎖內零無限迴圈）；等待容量、連線層資源各自有獨立上限與確定回包。

**非目標（移出）**：全域熔斷；位元組級∕per-IP 整形；延遲百分位∕`slow_site`（v3 已移出）；429 凍桶；GRANTED 後斷線投遞原子協議。

## 3. 架構

```
 acquire ─→ ① 鎖內：預檢 breaker/daily（現行，不動）
        ② 鎖內：schedule pass（§6.3）——令牌先交給排隊中的合格輪次
        ③ 鎖內：直接發證 —— 僅當 pass 結束後：無合格輪次主張下一證、
           本桶 FIFO 空、全局令牌足（否则 §5.1 分階段定 reason）
        ④ 受阻且 timeout_s>0 → 等待登記（本桶 FIFO 尾；容量閘 §8.1）
 調度器：active_visit 跨喚醒持久化（V3-01）；每 pass 有界（V3-02）
 喚醒：**threading.Condition（綁 governor 鎖）**＋調度執行緒（V3-04）：
   loop: with lock: schedule_pass(); next_wake = earliest_event_time();
         cond.wait_until(next_wake)
   生產者（complete∕reaper∕reload∕shutdown∕新等待者登記）在**同一把鎖內**
   cond.notify_all()——wait 原子釋放鎖，無 clear/set 視窗可丟通知。
   reaper 1s tick 僅為兜底恢復，不寫進任何承諾。
```

- **喚醒延遲改列可測量目標**（不吹噓「立即」）：測試環境 FakeClock 驗證理論零延遲；真時鐘下「令牌可用→發證」排程延遲目標 **≤50 ms（p99）**，A04∕R04 量測；超出即_bug_。
- earliest_event_time＝min(全局下一次補到 1 令牌、各在隊桶本地下一次可用、**全部等待者中最小 deadline**（V3-03）、槽釋放∕租約到期)。
- **線程紀律**：調度器、等待表、父桶、deadline 堆全在 governor 鎖內；等待者線程＝既有 per-connection 執行緒；喚醒後不重新決策，只取走紀錄中已定案回包。

## 4. 政策介面

```yaml
egress_gate:
  rate_per_min: 480           # 必填（啟用時）
  burst: 240                  # 必填（無預設）
  max_waiters_total: 256      # 選填預設 256（只約束 WAITING 紀錄，§8.1）
  max_waiters_per_bucket: 32  # 選填預設 32
server:                       # 連線層獨立限額（V3-05；與 gate 啟用與否無關）
  max_workers: 64             # 選填預設 64：handler 執行緒並發上限
  line_read_timeout_s: 5      # 選填預設 5：首行讀取逾時
  max_request_bytes: 65536    # 選填預設：單行請求上限
buckets:
  "591":                      # 桶名必須是字串（驗證器強制）
    rate_per_min: 60
    gate_weight: 1            # 選填；int 1–100；預設 1；gate 停用也驗證
```

驗證細則（違規→**exit 2**）（V3-13）：

| 鍵 | 規則 |
|----|------|
| `egress_gate` | 缺席∕`null`＝停用；非映射→拒 |
| `.rate_per_min`∕`.burst` | 必填；`int∕float` 但 **bool 一律拒**；`math.isfinite`；0 < rate ≤ 600000；1 ≤ burst ≤ 1000000 |
| `.max_waiters_*` | **嚴格 int**（拒 bool、拒 float——含 `256.0`）；1 ≤ x ≤ 100000；per_bucket ≤ total |
| `buckets.*.gate_weight` | **嚴格 int**（拒 `1.0`∕bool）；1–100；預設 1；gate 停用也驗證 |
| 桶名∕domains 鍵 | **僅接受 str**——未加引號的裸 `591`（YAML 整數鍵）→ exit 2（G12 由文件勸導升級為驗證器強制） |
| `server.*` | 數值規則同上（int；bool 拒）；`max_workers` 1–512 |
| 區塊內未知鍵 | 拒 |

**起手值**：`480/min` 標 **experimental**；正式值待秒級實測（包絡數學 §11）。

## 5. RPC 介面定義

### 5.1 `acquire`：分階段定 reason（V3-09，取代「取最大」——熔斷拒單 `retry_after_s=null` 使取最大值無定義）

單一 reason 由**階段表**決定，第一个命中即回（不做跨階段延遲比較）：

| 階段 | 條件 | reason | retry_after_s | 類 |
|---|---|---|---|---|
| 1 熔斷 | fail-closed∕到頂 | `breaker_open` | `-1`；開啟中 `null` | BLOCKED∕-1 |
| 1 預算 | daily 到頂 | `daily_budget` | 至隔夜估計 | BLOCKED |
| 2 佇列容量 | 需排隊但 per_bucket∕total 已滿 | `queue_full` | 0.5（固定） | RETRY_AFTER |
| 2 被搶序 | `timeout_s=0` 且合格輪次主張下一證（**即使全局仍有水**） | **`queued_ahead`（新）** | 0.5（保守） | RETRY_AFTER |
| 3 全局無水 | 無排隊輪次、令牌 <1 | `global_rate_exhausted` | 進位估計至補滿 1 令牌 | RETRY_AFTER |
| 3 桶級 | 桶令牌∕槽不足 | `rate_exhausted`∕`no_slot` | 現行算法＋進位 | RETRY_AFTER |

- `retry_after_s` 一律無條件進位到 3 位小數，非零必 ≥0.001（`round` 歸零缺陷連同桶級一併改 `math.ceil`；G15 保留）。
- 探測過全局閘：獲準時扣全局 1；無水時 `breaker_open` 0.5s 重診、不發證。
- 計量守恆（同 v3）：成功發證鎖內恰好一次扣減（全局 1＋桶 1＋槽 1）；一切 deny 不扣；complete∕租約∕重複完成不退。

### 5.2 取消（CANCELLED）回包契約（V3-07：每種原因都有上線格式）

| 原因 | `result.deny.reason` | retry_after_s | 類 | client 映射 |
|---|---|---|---|---|
| 熱重載撤閘 | `gate_disabled` | 0.5 | RETRY_AFTER | `EgressRetryAfter` |
| 熱重載撤桶 | `bucket_removed` | `null` | BLOCKED（重連後該桶本就不存在） | `EgressBlocked` |
| 優雅關機 | `daemon_shutdown` | 0.5 | RETRY_AFTER（對重啟後 daemon 重試是安全的） | `EgressRetryAfter` |

`_DENY_MAP` 新增：`global_rate_exhausted`∕`queued_ahead`∕`queue_full`∕`gate_disabled`∕`daemon_shutdown` → `EgressRetryAfter`；`bucket_removed` → `EgressBlocked`。舊 client 未列.reason 落既有 fallback `EgressBlocked`（加法式相容；介面版本 `l0.1→l0.2`）。取消回包由調度器∕關機程式在鎖內寫入等待紀錄後 `notify`， handler 原樣送出——**一次請求＝恰一個上線終態**（R07 可測）。

### 5.3 `gate_state()`（G07＋V3-10 補齊停用態）

啟用態（同 v3）：`{enabled:true, epoch, rate_per_min, burst, tokens, denied, waiters_total, waiters{}, cursor_bucket, active_visit, journal_ok:true}`（新增 `active_visit` 與 `journal_ok`）。

停用／從未啟用：
```jsonc
{ "enabled": false, "epoch": 0,          // epoch=最後落帳 epoch；從未啟用=0，單調不回退
  "rate_per_min": null, "burst": null, "tokens": null,
  "denied": <累計，跨停用保留>, "waiters_total": 0, "waiters": {},
  "cursor_bucket": null, "active_visit": null, "journal_ok": true }
```
- re-enable：cursor∕active_visit∕deficit 重置；epoch 續增。
- 觀測純度：**凍結時鐘（FakeClock）∕回包附 `now_w` 時間戳**驗證「讀取不寫回水位」；真時鐘下兩次讀取 tokens 可因時間前進而不同，不以此判錯（V3-10）。
- 兩形 `state()` 零變更；單桶物件 gate 啟用時多 `waiters` 鍵。

### 5.4 稽核
同 v3（`acquire_deny` 正典；`gate_enabled/disabled/reload`、`gate_waiter_cancelled`）＋新增：`gate_restored(epoch)`（開機自持久 epoch 恢復，**非**新過渡）、`gate_journal_failed(stage)`（fail-closed 進程）、`gate_bucket_retired(bucket)`。等待者每終態至多一條稽核不變。

## 6. 調度器

### 6.1 結構（governor 鎖內）
- `waiters[bucket]`：FIFO（同桶先到先發）。
- `deadline_heap`：**全部**等待者的最小堆 `(deadline, seq)`＋`id→waiter` 映射（V3-03）。
- `deficit[bucket]`：整數；cap＝`max(2·w_max,100)`。
- `cursor`：上一**完成**拜訪之桶；**`active_visit`：進行中拜訪（桶＋剩餘差額）——獨立於 cursor 持久保存（V3-01）**。
- `quantum[bucket] = gate_weight`。

### 6.2 等待者狀態機（同 v3，加註）
WAITING→GRANTED／TIMED_OUT／CANCELLED；轉換只能自 WAITING、鎖內完成；重複喚醒冪等。**新增**：TIMED_OUT 可由 ①deadline 堆過期（含非隊頭）或 ②handler 自身 `cond.wait(剩餘 deadline)` 醒後**於鎖內重驗狀態**觸發——兩路徑共用同一個鎖內轉換函數，誰先到誰轉換，第二次到時狀態已非 WAITING 即回已定案結果（無雙回包）。

### 6.3 schedule pass（V3-01∕02 重寫；每 pass 有界）

```
def schedule_pass(now):                       # 冪等；所有觸發路徑共用
  refill_gate_and_buckets(now)
  expire_due_waiters(now)                     # 走 deadline_heap，含非隊頭（V3-03）
  inspected_no_grant = 0
  while gate.tokens >= 1 and any_waiters() and inspected_no_grant < n_nonempty():
    if active_visit is None:
      j = next_nonempty_after(cursor)         # 跳過 retired
      active_visit = j
      deficit[j] = min(deficit[j] + quantum[j], cap)   # 每拜訪恰好一次量子
    j = active_visit
    if not waiters[j]:
      deficit[j] = 0; finish_visit(j); inspected_no_grant += 1; continue
    if not eligible(j):                       # 本地不合格（桶令牌/槽/熔斷/daily）
      finish_visit(j)                         # 差額保留、受 cap；游標前移（裁定：
      inspected_no_grant += 1; continue       #   保留有界餘額，下輪續用）
    head = waiters[j][0]
    if now >= head.deadline:
      expire_waiter(head); continue           # 逾時優先於發證；不計拜訪
    if deficit[j] < 1:
      finish_visit(j); inspected_no_grant += 1; continue
    commit_one_grant(head)                    # §6.2 ①–⑤ 原子序列（含落帳）
    deficit[j] -= 1; inspected_no_grant = 0
    if deficit[j] < 1 or not waiters[j] or not eligible(j):
      finish_visit(j)                         # 完成拜訪：cursor=j, active_visit=None
    # else: 全局令牌 <1 → active_visit 保留（V3-01：下次喚醒續拜訪同桶，
    #       不再補量子）
# pass 結束必終止：每迭代或發證（tokens 減 1）或 finish_visit；
# inspected_no_grant 上限 = 非空桶數（V3-02）。
```

- 新請求（含 `timeout_s=0`）在 pass 之後才可直接被證；有合格輪次主張下一證→`queued_ahead`（§5.1）。
- 冗餘通知只觸發 pass，不產生 deficit；`finish_visit`＝`cursor=j; active_visit=None`。
- **中途不合格裁定（本規格明示）**：拜訪中變不合格→結束拜訪、**保留有界差額**、游標前移；下次再獲拜訪時**不補**量子（用餘額）。暫態公平性由 R01 變體量測並接受。

### 6.4 公平性（V3-12：撤回數值上界）
僅宣稱**條件式收斂**：桶有限、全局補率>0、調度器持續運作、桶連續有排隊需求且本地合格、未逾時→長期發證份額收斂 `w_j/Σw_active`；有限次他人發證內必獲證（**常數不宣稱**——需正式狀態模型＋R01 級軌跡驗證後才重新列數值界）。所有邊界條件（本地 rate∕熔斷∕daily∕槽∕逾時∕調度停止）同 v3 誠實條款。

### 6.5 pass 資源界（V3-02）
每迭代三選一：發證（全局令牌 -1）、結束一次拜訪、過期一個等待者——皆嚴格遞減量，pass 必終止；**鎖內無等待、無回呼**。測試 R02：兩桶本地全滿＋全局有水→並發 `health`∕`complete` 必在有界時間回傳，調度執行緒不空轉。

### 6.6 喚醒∕計時協定（V3-03∕04）
- 調度執行緒：`with cond:` `loop { pass(); arm = earliest_event_time(); cond.wait_until(arm) }`。生產者一律**持鎖** `cond.notify_all()`；`wait_until` 原子釋放∕重取鎖——無 clear/set 競態窗口。
- handler（等待者本體）：同一 Condition 上 `wait(剩餘 deadline)`；醒後鎖內重驗狀態（§6.2）。
- deadline 堆保證非隊頭等待者（W2 在 W1 後、deadline 較短）按**自身** deadline 準時 TIMED_OUT，並**自 FIFO 原位移除**∕計數∕恰一 signal（R03）。
- 開機∕reload∕桶增刪後一律重算 `arm`；優雅關機：停接受→取消全部等待者（§5.2 回包）→排空（§8.3）→`cond` 喚醒調度緒令其退出→join。

## 7. 狀態層與政策 epoch（V3-08∕11 重寫）

- 事件同 v3：`GEP{epoch, action, rate_per_min, burst, policy_hash}`、EV_ACQ 選填 `gw{tokens, refill_ref_w, epoch}`。
- **重放順序修正（V3-11）**：`_apply_event` 開頭**先判 `t==GEP` 再碰 `ev["b"]`**（現行 `statestore.py:275-281` 第一步取 `ev["b"]`，GEP 無此欄會炸——實查已證）。
- **開機 epoch 語意（V3-11）**：快照/journal 帶已啟用 epoch→載入之，發 `gate_restored(epoch)` 稽核，**不**發新 GEP；載入完成後比對當前政策檔 hash 與最後 GEP 的 `policy_hash`：**不一致→以政策檔為準**，在接受流量前走 §9 staged reload（新 GEP 落帳）；一致→直接服務。
- `gw` 精度：序列化 `%.6f`；重放容差＝水位誤差 ≤1e-6 令牌；補水一律以紀錄 `refill_ref_w`∕epoch 速率推算，**絕不用當下速率算歷史**。
- 缺帳∕亂序∕epoch 斷裂∕hash 對不上→**fail closed（exit 3）**。
- **reload 落帳順序（V3-08）**：見 §9——GEP **先** fsync 落帳，才准新 epoch 下任何 externally visible 動作；落帳∕模糊→fail closed，不宣稱記憶體回滾救回日誌。
- JSONL 信封不變、事件 schema 新增（GEP、gw）如實記載。回滾相容同 v3（優雅關機＝快照＋截日誌）。

## 8. 容量：三層各自有界（V3-05∕07）

### 8.1 等待紀錄層（WAITING）
`max_waiters_total/per_bucket` **只約束 WAITING 紀錄**；滿→`queue_full`（0.5）確定回包，不排隊不佔資源。此層不約束執行緒數（v3 宣稱作廢）。

### 8.2 連線層（server，V3-05）
- `server.max_workers`：以計數 semaphore 包住 handler 執行緒生命週期；**到頂時**：接受連線→寫一行 JSON-RPC error `server_overloaded`→關閉連線（與 `result.deny(queue_full)` 是兩條路：後者需已解析的 acquire 請求）。
- `line_read_timeout_s`：首行（含 `\n`）讀取逾時→回 `bad_request` 行並關閉；`max_request_bytes`：超標同樣處理（防餵長行占線程）。
- **移除** v3「backlog 128 由核心擋在 TCP 層／SYN 重傳」類比——AF_UNIX 無 SYN 隊（實查：`ThreadingUnixStreamServer` 於 dispatch 前即建執行緒）；`request_queue_size=128` 保留為 accept 佇列緩衝、不再充當資源界宣稱。
- 測試 R05：300 條 idle∕半行連線＋waiter 上限 256→執行緒∕fd 有界、快速拒絕∕文件化背壓、**既有證的 `complete` 仍進得去**（complete 走 worker 限额內保留槽：`max_workers` 中恆預留 ≥8 給非 acquire 方法——參數寫死入文件）。

### 8.3 優雅關機排空（V3-07）
1. 停止 accept∕標記拒新請求（立即回 `daemon_shutdown`）；
2. 鎖內取消全部等待者（各自 §5.2 回包入紀錄）；
3. **有界排空 ≤2s**：讓 handler 把已定案回包寫出（daemon_threads 改為在 shutdown 路徑上 join with timeout）；
4. 最終快照＋截日誌；5. 正常 `exit 0`。**0.15s `os._exit` 路徑僅保留為「排空逾時」的最後手段**，逾時即可能出現傳輸層斷線——文件明說：client 對 `acquire` 見傳輸錯誤視同未發單、可安全重試（無殭屍扣帳：未落帳的發證不存在）。

## 9. 桶退役與熱重載（V3-06∕08）

### 9.1 桶退役（取代 v3「立即刪除」）
政策移除桶→桶進入 **retired** 狀態：
- 新 `acquire`→拒（現行 unknown bucket 語意：`DENY_POLICY/unknown_bucket`）；等待者全部 CANCELLED（`bucket_removed`，§5.2）。
- **在途證∕closed 帳簿保留**至全部 outstanding 證結清（complete∕租約到期）且 journal 已壓實通過該水位——`complete()`（`core.py:283-341` 於 `gov.state` 搜尋permit）對 retired 桶**照樣一次結清**（R06）。
- retired 桶於 `state()`∕快照帶 `"retired": true`；結清＋壓實後自快照∕`state()` 消失（永久識別號不回收重用：retired 名單留在快照防同名殭屍桶攔到舊證）。
- 開機重放遇 retired 桶事件→照常建帳（歷史完整性）。

### 9.2 staged reload（V3-08：先落帳、後可見）
1. 鎖外：載入∕驗證新政策、**建構 staging 轉換**（新桶表、退役清單、受影響等待者清單）——此階段零副作用，失敗即原樣退出（舊狀態完整）。
2. 鎖內：以舊速率補水；`tokens=min(tokens, 新burst)`；**先** `GEP(epoch+1).append(fsync)` 落帳（熔斷級 fsync：進 `FSYNC_KINDS`）。
3. **落帳成功後**才執行可见轉換：套新政策、桶退役（§9.1）、取消受影響等待者（回包入紀錄）、游標∕active_visit∕deficit 重置、`notify_all`。
4. 步 2 寫帳失敗∕結果模糊（partial write 可能：`statestore.append` 無交易原語，實查）→**fail closed**：不進入步 3、停止一切新發證（`gate_journal_failed`，reason `-1`）、daemon 以 exit 3 退出，等人工∕監理重啟；開機依 §7 hash 比對收斂。**不宣稱記憶體回滾能修復日誌。**
5. disable→re-enable＝新 epoch∕新水位；`breaker_reset` 不動全局。

## 10. 回歸錨與 CI（V3-14 重寫）

- **合規包發布方式**：`hermes-l0-conformance` 由本機 zip 改為 **vendored 進本 repo `conformance/`**（連同 `MANIFEST-sha256.txt` 逐檔校驗；CI 先驗 sha256 再跑 12 案）——取得路徑可重現，不再以未發布 zip 作 CI 硬依賴。
- 前輪 H1 測試包（14 案）標記 **partial acceptance kit**：保留續跑，但**不得宣稱**覆蓋 v3 全量（其未觸及 `gate_state`∕`queue_full`∕取消∕連線層限額）；本檔 IF∕A∕R 系列補足後才可宣稱完整 v3 收編。
- 合併門檻：repo collected 全綠（報 CI 實數）＋conformance 12＋H1 partial kit 續綠；固定兩顆種子、失敗印種子、失敗種子存回歸 fixture；跑序＝repo→L0 基線→H1，Linux/WSL2、CI 雙 Python 版本。

## 11. 令牌桶包絡（同 v3）
長度 T 視窗至多 `B + r·T` 證（例 480∕240 首分鐘上限 720）；不宣稱每分鐘硬上限；生產值待秒級實測。

## 12. 回滾程序（同 v3，加註 GEP fsync）
優雅關機→政策整段移除 `egress_gate`/`gate_weight`/`server` 新增鍵→起釘選舊版（忽略快照未知鍵）；無法優雅關機（journal 帶 GEP/gw）→先新版壓實再走流程；A06 實測前標 pending。新增：`server.*` 鍵同屬回滾時須移除的項（舊版嚴格模式照拒）。

## 13. 部署盤點（同 v3）

## 14. 測試規格

### 14.1 介面 IF-01～10（同 v3；IF-05 加測 `gate_weight: 1.0`→exit 2；IF-07 加測**未加引號** `591:` 鍵→exit 2；新增）
| # | 內容 | 斷言 |
|---|------|------|
| IF-11 | 停用∕從未啟用 `gate_state()` | §5.3 停用 JSON 逐鍵（epoch/tokens=null/denied 保留規則） |
| IF-12 | 取消三原因上線格式（§5.2） | 逐原因解析真 RPC 回包＋client 類別∕retry_after_s；恰一終態 |
| IF-13 | `server_overloaded`∕首行逾時∕超長行 | 確定回包∕斷線行為依 §8.2；既有證 complete 不受影響 |

### 14.2 功能 A∕FN 系列
同 v3 之 A01–A10∕FN-01–15，**修正**：
- A04：斷言改「令牌可用→發證排程延遲 ≤50ms p99（真鐘）＋FakeClock 零延遲」；降格只用 tick 時文件∕測試同步改列 `time_to_credit+1s`。
- **A08 重寫（V3-15）**：灌滿 per-bucket∕total→`queue_full`；清理路徑斷言＝**deadline 過期∕優雅關機喚醒全部**（不再宣稱斷線即時除名）；計數終歸零。
- **FN-14 重寫（V3-15）**：全部桶全程本地合格（預檢全開、無熔斷）、每桶排隊 ≥100、跨 ≥3 個量子輪次→**實測份額與權重比對（容差 ±5%）**，非零發證數不算過。
- FN-11 改照 §9.2 staged 順序＋§9.1 退役語意。

### 14.3 本輪指定紅綠測試 R01–R09（先在 v3 偽代碼上跑紅，再於 v4 修正後轉綠）
| # | 設定 | 必過斷言（v3 偽代碼必須紅） |
|---|------|------|
| R01 | 兩桶恒合格、權重 3:1、全局 burst=1、每次喚醒補 1 水；**變異冗餘通知** | 前 8 張調度發證＝6A:2B；等權交替；burst∈{1,2,8} 重跑同收斂（游標版給 4:4→紅） |
| R02 | 全局 1 水、兩非空桶全本地不合格；並發 `health`∕`complete` | pass 有界終止、health 回傳、調度緒不空轉（v3 `continue` 死圈→紅） |
| R03 | 同桶 W1 deadline 10s、W2 0.1s、1s 前無水 | W2 於自身 deadline 附近 TIMED_OUT∕W1 留隊∕FIFO∕計數正確（v3 只看隊頭→紅） |
| R04 | 在「算喚醒時刻→進入等待」視窗內注入通知 | 無丟失；等待者按時獲證；關機 join 調度緒（v3 Event clear/set 窗口→紅） |
| R05 | 300 條 idle∕半行連線、waiter 上限 256 | 獨立的 worker 限額守住；complete 仍通行；既有證不受影響（v3 無此機制→紅） |
| R06 | A 發證→reload 撤 A→complete 舊證；再測 SIGKILL∕租約到期 | 舊證被認得且恰一次結清；新 acquire 拒；重放帳簿完整至退役（v3 即刪→紅） |
| R07 | 灌滿等待後分別觸發撤閘∕撤桶∕關機 | 逐原因 parse 真回包（IF-12）；恰一終態∕至多一條取消稽核；最大等待數＋慢 client 下關機排空 |
| R08 | GEP append 前∕中∕後注錯＋SIGKILL | 無「 externally visible 發證使用 journal 中不存在的 epoch」；模糊→fail closed 拒開機 |
| R09 | 全局有水但合格輪次主張下一證；他桶 `timeout_s=0` 新到 | 回 `queued_ahead`（非 `global_rate_exhausted`）＋0.5；排隊輪次獲證 |

執行紀律：一案一 commit 一跑全量；逐案 red-green（先退回修復證明紅）；種子固定、失敗印種子。

## 15. 誠實清單（併入 SPEC §12）
1. GRANTED 後斷線：租約制計帳，無投遞原子協議（非目標）。
2. 斷線即時除名作廢（除名僅於 deadline∕關機；cancel token 後續輪）。
3. 時鐘跳變∕長眠、壓實中途崩潰窗：維持未測清單；`GEP` fsync＝kill -9 級，**斷電級另列 fsync 政策決定**（V3-08 尾註採納：power-loss durability 需單獨拍板）。
4. 生產 client 收編率：以 §13 清單為準。
5. 暫態公平（不合格桶差額保留策略的短期份額擾動）：R01 變體量測，不預宣稱。

## 16. 審查者請逐條覆核
1. §6.3：active_visit 跨喚醒規則下，R01 之 6:2 是否必現？中途不合格「保留有界差額＋下輪不補量子」的裁定有無新反例？
2. §6.5 有界性論證（發證∕finish_visit∕expire 三 strictly-decreasing 量）是否成立？
3. §6.6 Condition 協定：`wait_until`∕`notify_all` 持鎖紀律下還有無丟失通知路徑？
4. §5.1 階段表：`queued_ahead`∕`queue_full` 邊界與 retry 語意有無歧義？
5. §9.1 退役：SIGKILL∕壓實∕retired 名單三者交界有無殭屍桶∕帳簿洩漏路徑？
6. §9.2 staged reload：GEP fsync 前後崩潰的每種組合，開機收斂（§7 hash 比對）是否唯一確定？
7. §8.3 排空 2s 與「傳輸錯誤＝可安全重試」的論證是否如實？
8. §14 R01–R09 可否獨立覆核（先紅後綠的對照基準是否明確）？

## 17. 拍板記錄
- Q1 起手值暫緩（experimental）；Q2 權重預設 1、1–100 整數；Q3 換軌准、首輪不得縮水宣稱——皆同 v3。
- **新增（V3-08 尾）**：斷電級 fsync 政策＝另案拍板，本規格僅承諾 kill -9 級。
- **新增（V3-14）**：合規包改 vendored＋sha256；partial kit 不得冒充全量。
