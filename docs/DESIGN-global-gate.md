# H1-05 出口全局總閘＋WRR 公平仲裁 — 審核規格書

狀態：**審核稿（v2），待 Ed 准後實作**。實作未動，本檔僅為規格。
（v1＝純硬上限設計稿；v2 依 Ed 提問補入防餓死／公平仲裁／延遲量測邊界。）

## 0. 基線與定位（審核者先讀這裡）

| 項目 | 值 |
|------|----|
| Repo（public） | `https://github.com/edwei-2021/hermes-egressd` |
| 本機工作目錄 | `/home/kevin/Rebuild202612/hermes-egressd` |
| 基線版本 | 介面正典 `docs/SPEC.md` **v0.3**；本規格書取代 v1 設計稿（v1＝commit `6343b36`） |
| 現行測試基準 | repo 內 **92 案全綠**＋倉庫外合規包 `hermes-l0-conformance` **12 案全綠**（CI 雙版本 3.11/3.13） |
| 現行政策欄位正典 | `version`／`lease_s`／`breaker{window_s,trip_count,base_s,max_s,jitter}`／`buckets{name:{rate_per_min,burst,concurrency,daily,protected,breaker…}}`／`domains`（見 `policy/buckets.example.yaml`） |
| 現行 RPC 方法正典 | 資料面 `acquire/complete/state/domains/health`；管理面 `breaker_reset/shutdown/policy_get/health`（`egressd/server.py`） |
| 本規格動到的檔案 | `egressd/policy.py`（驗證）、`egressd/core.py`（父桶＋調度器）、`egressd/statestore.py`（快照欄位）、`egressd/audit.py` 零改、新測試檔 `tests/test_global_gate.py` |
| 合規紅線 | 全部測試流量只打 `127.0.0.1` 本地 fixture；零密鑰零個資入 repo；L0 不碰任何外部網站 |

前置閱讀：`docs/SPEC.md` §2（模型）、§4（介面）、§6.6（狀態持久化）。

## 1. 病根

現行 L0 每個桶只管自己一個站：`rate_per_min`、`concurrency`、`daily` 都是**桶內**上限。桶與桶之間零閘門：
- N 個桶同時全速 → 出口總量無人管（源 IP／線路／對方共同基建照樣被合成風暴）；
- 飽和競爭下無仲裁：現在等待是各 client 每 20ms 輪詢撞牆，governor 不知道誰在排隊，插隊無上限——需求大的人拿多、需求小的人可以被餓死，這是演算法性質而非機率。

本規格補兩件事：**全局速率閘**（對外總量）＋**按權重的輪轉仲裁**（結構性防餓死）。

## 2. 目標／非目標

**目標**
- 出口總速率上限（全桶共用一個令牌池），政策明確開啟、預設停用。
- 飽和時公平由結構保證：每個有需求的桶保底一份（權重比例份額），餓死不可能。
- 崩潰重放後全域態不失憶（沿用 §6.6 機制，journal 格式零變更）。
- 停用狀態下對現存 92 案零干擾（相容錨）。

**非目標**
- 全域熔斷（大管子塞住只等，不懲罰站）。
- 位元組級／per-IP 整形。
- 對方延遲自動調速（latency-AIMD，另案；本規格只做延遲**量測**，見 §5.5）。
- 429 Retry-After 凍桶（另案）。

## 3. 架構

```
                    ┌────────────────────────────────────────────┐
 acquire(bucket…) → │ ① 預檢 breaker/daily（現行，不動）           │
                    │ ② 全局父桶（新）tokens≤burst，按時間補       │
                    │ ③ 桶令牌＋併發槽（現行，不動）               │
                    │        │通過→發證（扣全局1＋桶令牌＋佔槽）    │
                    │        └受阻且 timeout_s>0→ ④ 等待登記表     │
                    └───────────┬────────────────────────────────┘
                                │（每桶一條 FIFO 小隊，governor 端）
                    ┌───────────▼────────────────────────────────┐
                    │ ⑤ WRR 調度器（新）：服務時機到達時，          │
                    │    游標從上次服務桶起掃描，按權重份額發證      │
                    └────────────────────────────────────────────┘
 服務時機（event/timer）：全局補水跨過 1 令牌、桶槽釋放(complete)、
 租約回收(reaper)、等待者註冊瞬間、reaper 1s 兜底 tick。
```

元件與線程紀律：
- 父桶、等待登記表、調度器全部在 **governor 現有互斥鎖**內操作；等待者用 `threading.Event` 在鎖外阻塞，喚醒後回鎖重驗（可偽喚醒，冪等重驗）。
- 每個 RPC 連線仍是 server 現有 per-connection 執行緒（ThreadingUnixStreamServer，合規包已驗證併發安全）。
- 不新增背景執行緒：調度由「時機」驅動，reaper（現行 1s tick）兼任遺失喚醒的兜底，調度延遲上界 = 補水時間差 ∨ 1s，取小。
- 現行 acquire 的 20ms 輪詢迴路在 `timeout_s>0` 路徑被等待登記取代（消 busy-poll）；`timeout_s=0` 照舊即問即回。

## 4. 政策介面（新增區塊，整段可省略＝停用）

```yaml
egress_gate:
  rate_per_min: 480      # 必填（啟用時）：出口總速率，與桶同單位（每分鐘）
  burst: 960             # 選填：預設 ceil(2 × rate_per_min)
buckets:
  591:
    rate_per_min: 60
    gate_weight: 60      # 選填：預設 = 本桶 rate_per_min；僅 gate 啟用時生效
```

驗證表（違規→啟動拒絕 **exit 2**，政策層既有紀律同 H1-01）：

| 鍵 | 規則 |
|----|------|
| `egress_gate` | 缺席或 `null`＝停用（零新路徑）；型別非映射→拒 |
| `egress_gate.rate_per_min` | 啟用時必填；數字（bool 拒）；0 < x ≤ 600000；小數准 |
| `egress_gate.burst` | 選填；數字；1 ≤ x ≤ 1000000；缺席＝ceil(2×rate) |
| `buckets.*.gate_weight` | 選填；數字；0 < x；無效值→拒（啟動即死，不留到執行） |
| 區塊內未知鍵 | 拒（與現行政策紀律一致） |

啟動稽核：`gate_enabled(rate_per_min, burst, buckets_n)` / `gate_disabled`。
熱重載：改 `rate_per_min`→以新速率續補（不重灌滿水，重新啟動才灌滿）；整段刪除→即時停用、在隊等待者於下次喚醒時按「閘已撤」直接走桶檢核；游標與 credit 重置。

## 5. RPC 介面定義（對呼叫端的最小變更）

### 5.1 `acquire` — 參數**不變** `(bucket, op?, timeout_s?, trace_id?)`

語意變更（回應形狀不變）：

| 情境 | 行為 |
|------|------|
| 預檢拒（breaker/daily） | 照現行，立即 deny（不進全域檢核、不排隊） |
| 全局令牌不足 | `retry_after_s = max(全局等待, 桶等待)`；reason 取**先擋住者**：全局先擋→`global_rate_exhausted`；桶先擋→照現行 `rate_exhausted`/`no_slot` |
| `timeout_s > 0` 且受阻 | 登記等待（本桶 FIFO 小隊尾），阻塞至：獲發證 / 自身逾時（回最終拒單與剩餘倒數） / 連線斷（登記清除） |
| `timeout_s = 0` 且受阻 | 立即 deny（現行語意），**不進等待表**（可觀測驗證：`waiters` 不動） |
| 熔斷 fail-closed／到頂 | `-1` 無倒數優先於一切（現行 H1-02 語意，全域等待不得蓋過它） |

熔斷半開的**探測證照過全域閘**（全局無水→`breaker_open` 0.5s 重診、不發證）：十站同時半開時，探測本身就是一道全域突波，必須過閘。

**計量點**：發證瞬間全域扣 1 令牌；`complete`／abandon／租約過期**不退**（語意＝發證量，與桶令牌不退一致）；一切 deny 不消費。

型別化錯誤正典（SPEC §7）新增一枚：`RETRY_AFTER` class，reason `global_rate_exhausted`。

### 5.2 `complete`／`breaker_reset`／`policy_get`／`domains`／`shutdown` — 零變更

### 5.3 `state()` — 新增欄位（僅 gate 啟用時出現；停用時**整段缺席**＝相容錨）

```jsonc
"gate": { "enabled": true, "rate_per_min": 480, "burst": 960,
          "tokens": 479.3, "denied": 12, "waiters": 5, "cursor_bucket": "591" },
// 每桶新增："waiters": 2
```

`health()` 同形（精簡：enabled/tokens/waiters）。

### 5.4 稽核事件新增（既有 `egressd/audit.py` 機制不動）

| 事件 | 欄位 | 觸發 |
|------|------|------|
| `gate_enabled` | rate_per_min, burst, buckets_n | 啟動/熱重載偵測到 gate |
| `gate_disabled` | — | 啟動停用/熱重載撤除 |
| `acquire_denied`（既有） | reason 新增取值 `global_rate_exhausted` | 全域拒單複用既有事件 |

等待者逾時**不另設事件**（逾時即一張最終拒單，`acquire_denied` 已涵蓋）。

### 5.5 延遲量測（只量不調速）

`complete` 的 outcome 已可帶 `latency_ms`（現行只入稽核）。本輪加：每桶聚合 EWMA `latency_p50/p95`（指數加權、桶級、入 state），並新增稽核事件 `slow_site`（p95 連續 3 個觀察窗 > `slow_p95_ms`，選填政策鍵、預設關閉）。**僅觀測與告警，永不影響發證速率。**

## 6. 調度器：等待登記＋WRR（本規格核心）

### 6.1 資料結構（全在 governor 鎖內）

- `waiters[bucket]`：FIFO 佇列，元素 `{waiter_id, trace_id, deadline, event}`。
- `credit[bucket]`：浮點積累，cap = `2 × gate.burst`（防長期在隊浮點膨脹；活躍行為下無可觀察差異）。
- `cursor`：上次發證的桶序號（環掃描起點）。

### 6.2 調度步（偽代碼）

```
on_service_opportunity():        # 時機見 §3；冪等，可被任意時機多餘觸發
  round += 1                     # 單調輪序號，防重入雙計
  while gate.tokens >= 1:
    advanced = false
    for 桶 j 依游標環序（cursor+1 起一圈）:
      每個在隊桶: credit[j] = min(credit[j] + w_j, cap)   # 每輪只加一次
      if waiters[j] 非空 and j 合格 and credit[j] >= 1:
        pop waiters[j] 最老 → 發證（扣全局/桶令牌、佔槽）
        credit[j] -= 1; cursor = j; advanced = true
    if not advanced: break
```

`合格` = 通過預檢＋桶令牌≥1＋有併發槽（不合格者**保留在隊**，跳過但不影響游標語意）。
「每輪加權」的輪＝一次 `on_service_opportunity` 的外圈掃描；冪等設計保證多餘觸發不雙計。
`w_j = buckets[j].gate_weight ?? buckets[j].rate_per_min`。
等待者阻塞：`event.wait(剩餘 timeout)`；觸發者喚醒＝只 `set()` 該等待者；偽喚醒回鎖重驗。

### 6.3 公平性定理（審核者請驗證明）

前提：桶數有限、`gate.rate > 0`、等待者 timeout 有限。
命題一（防餓死）：桶 j 在隊期間，每個調度輪所有在隊桶 credit 各加各自權重；j 的 credit 每輪净增 `w_j`，而單輪總發證 ≤ `Σ_active w`，故 j 自入隊至獲證所經發證數 ≤ ⌈(cap 起點 0)＋所需積分⌉ = O(Σ_active w / w_j)，時間上界 = 該值 ÷ 全局速率。∎
命題二（份額）：長期飽和下，桶 j 吞吐 → `gate.rate × w_j / Σ_active w`（idle 桶份額自動讓出）。∎
特例：全桶等權＝嚴格 round-robin（Ed 提案原式），此時發證順序 a,b,c,… 確定性可斷言（FN-05）。

### 6.4 暫態語意（不持久化的部分）

等待者與游標/credit 是**會話態**：崩潰→全部蒸發、client 重連重排（與租約模型一致）；重啟游標=0，公平性從新會話起算。持久化的只有父桶水位（§7）。

## 7. 狀態層整合（journal 零變更）

- 全域令牌**不寫專屬事件**：每個發證事件 `EV_ACQ` 即一次全域扣減；重放逐事件按 wall 時間差補令牌 → **journal 格式零變更**。
- 快照新增 `gate: {tokens, last_refill_w}`（停用＝整段缺席）；舊版 daemon 讀到帶 gate 欄的快照→未知鍵忽略（回滾可讀）。
- `NullStore`（未開持久化）同語意：純記憶體。
- 時鐘跳變誤差照舊在 SPEC §12 誠實未測清單，同口徑。

## 8. 邊界條款

1. 政策未寫 `egress_gate` → 新代碼路徑全短路；現存 92 案零更動全綠＋合規包 12 案零更動全綠（雙相容錨）。
2. 全域閘永不觸發熔斷、永不寫熔斷事件、永不 `give_up`。
3. 全域等待的 `retry_after_s` 必為可算正值（無 `-1` 路徑）；熔斷 `-1` 優先。
4. 停用時 `state/health` 不出現 gate 欄（觀測面零 diff）。
5. 壓實前後 gate tokens 逐欄位等價（FN-12）。
6. kill -9 重放後全域 denial 續效（FN-11）。
7. `breaker_reset` 不動全域 tokens 與游標。
8. 全域桶無租約概念（令牌非證照），`lease_s` 與其無關；等待者無租約（斷線即除名）。
9. 等待者逾時／斷線除名不卡游標、不影響他人 credit。
10. 同桶等待者之間 FIFO（先到先服務）；桶之間 WRR。
11. 熱重載全域任何變更不追討已發證照（不溯既往）。
12. 全部測試只打 127.0.0.1 fixture（合規紅線）。

## 9. 測試規格（每案＝可獨立覆核的斷言；預計新增 26 案 → 基準 92→118）

### 9.1 介面測試（政策驗證＋RPC 契約）

| # | 前置 | 步驟 | 斷言 |
|---|------|------|------|
| IF-01 | `egress_gate: null` | 啟動 | exit 0；稽核 `gate_disabled`；state 無 gate 欄 |
| IF-02 | gate 存在但缺 `rate_per_min` | 啟動 | exit 2，stderr 指明鍵名 |
| IF-03 | `rate_per_min ∈ {0, -1, "x", true}` | 啟動 ×4 | 各 exit 2 |
| IF-04 | `burst ∈ {0, -3, 1e9}`／`rate=600001` | 啟動 ×4 | 各 exit 2 |
| IF-05 | gate 區塊未知鍵 `foo` | 啟動 | exit 2 |
| IF-06 | 某桶 `gate_weight: 0`／`"w"` | 啟動 ×2 | 各 exit 2 |
| IF-07 | 飽和 gate | `acquire(timeout_s=0)` | `deny.reason=="global_rate_exhausted"`、`retry_after_s>0`；class 屬 `RETRY_AFTER` |
| IF-08 | gate 啟用 | `state()`/`health()` | gate 欄全存在且型別正確（含 `cursor_bucket`） |
| IF-09 | 飽和 gate | `acquire(timeout_s=0)` ×3 | `state.gate.waiters==0`（即問即回不排隊） |
| IF-10 | 本規格合併後 | 跑外部合規包 12 案 | 零更動全綠（acquire 契約未破壞的旁證） |

### 9.2 功能測試（模型行為）

| # | 前置 | 步驟 | 斷言 |
|---|------|------|------|
| FN-01 相容錨 | 政策無 gate | 全量 92 案 | 零更動全綠 |
| FN-02 總量上限 | 3 桶各 rate_per_min 6000／gate 120，FakeClock | 各桶狂發 60 分鐘 | 總發證 ≤ 120＋burst（1 分鐘視窗） |
| FN-03 burst | gate rate 120／burst 5 | 同刻連發 6 | 前 5 過，第 6 拒 `global_rate_exhausted` 倒數>0 |
| FN-04 max 倒數 | 全局剩 0.5s 補滿、桶 rate 要等 3s | `acquire(timeout_s=0)` | `retry_after_s==3.0`（取大） |
| FN-05 RR 順序 | 3 桶等權全排隊 | 觀察連續 6 次發證 | 順序確定 a,b,c,a,b,c |
| FN-06 跳過 | 僅 a、c 排隊 | 連續 4 次發證 | 無 b；順序 a,c,a,c |
| FN-07 權重份額 | 兩桶 w=3:1 飽和 | FakeClock 1 小時 | 發證比 3:1 ±10% |
| FN-08 餓死上界 | 5 桶等權飽和 | 滑動視窗掃描連續發證 | 任意連續 10 證（2N）覆蓋全 5 桶 |
| FN-09 逾時除名 | gate 無水 | `acquire(timeout_s=0.3)` 而後他人連續領 | 逾時者獲最終拒單；游標不停留；後者正常 |
| FN-10 探測過閘 | 熔斷半開＋全局無水 | 等待探測時機 | 探測**不**發證（回 `breaker_open` 0.5s）；有水後才放 |
| FN-11 崩潰重放 | gate 啟用真 daemon | 全速發證→SIGKILL→重啟 | 新請求立即被全域擋（tokens 重放續效） |
| FN-12 壓實等價 | gate 啟用 | 發證→compact→載入 | gate.tokens/last_refill_w 逐欄位等價 |
| FN-13 熱重載 | gate 啟用 | 改 rate→重載；再刪整段→重載 | 以新速率續補不灌滿；撤除後即時停用、state 欄消失 |
| FN-14 等待風暴 | gate 60/min、100 併發 waiter（各自 timeout 10~30s） | 全速衝 | 100/100 在各自 timeout 內獲回包（證或拒單），零喚醒遺失、零掛死 |
| FN-15 斷線除名 | 排隊中 client kill | reaper tick 後 | waiters 計數回落、調度續跑不卡 |
| FN-16 延遲量測 | outcome 帶 latency_ms | 連續回報 p95 超標 | state 出現 `latency_p50/p95`；`slow_site` 稽核出現；**發證速率不受影響**（量測不調速的證明） |

### 9.3 回歸錨（合併門檻）

repo 92＋26 全綠；合規包 12 零更動全綠；CI 3.11/3.13 雙綠；`git status` 乾淨。
執行紀律：IF 群→FN 群逐案 red-green，一案一 commit 一跑全量。

## 10. 回滾與部署

- 政策回滾：`egress_gate: null` → 語意即刻回到 v0.3（等待者自然退場）。
- 程式回滾：`git revert`（舊版忽略快照 gate 欄，讀得懂）。
- 部署起手值建議：`rate_per_min: 480`——現況三大站日請求 ≈10k 筆（591 5350＋toestore 2720＋sinyi 1800）≈ 平均 7/min；480/min ≈ 日常均值的七十倍天花板，日常碰不到、足以壓住 cron 同秒齊發。

## 11. 審核者重點檢查清單（請逐條打勾或開單）

1. §6.2 調度步冪等性：多餘觸發會否雙計 credit／雙發證？輪序號防重入是否充分？
2. 喚醒紀律：有無 lost-wakeup 路徑（登記與調度步之間的窗口）；偽喚醒是否冪等。
3. FN-05 確定性：等權時浮點 credit 有無破壞嚴格 RR 順序的路徑。
4. 熔斷交錯：半開探測過閘（FN-10）與 H0-01 過期探測隔離是否互不干擾。
5. 重放推導：`EV_ACQ` 逐事件補令牌與即時補水算法在同誤差模型下是否一致（重放前後同值）。
6. 熱重載競態：重載進行中恰有調度步／等待者喚醒，游標與 waiters 的一致性。
7. 逾時除名與發證競態：deadline 到同時被選中——勝者是誰、有無雙回包。
8. 停用路徑是否真正零代價（每請求新增分支 ≤1 次布爾判斷）。
9. §6.3 定理證明是否成立；上界常數是否正確。
10. 舊 daemon 讀新快照（回滾情境）是否如實忽略 gate 欄。
11. busy-poll 換軌（等待登記）對既有 `test_wait_*` 系列的語意影響是否為零。

## 12. 待拍板

- Q1 起手 `rate_per_min: 480` 准否（§10 推導）。
- Q2 權重預設＝各桶 `rate_per_min`、可覆寫 `gate_weight`——准否。
- Q3 等待登記取代 20ms 輪詢（消 busy-poll）連同桶內等待一起換軌——准否（若否：本規格只做全局層排隊、桶內照舊輪詢，公平定理僅全域層成立）。
