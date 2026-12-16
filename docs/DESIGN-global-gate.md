# H1-05 出口全局總閘＋DRR 公平仲裁 — 審核規格書 v3

狀態：**審核稿 v3，待外部複審通過後才實作**。實作未動，本檔僅為規格。
- v1＝純硬上限設計稿（commit `6343b36`）；v2＝加權輪轉版（commit `be94c23`）；
- v3＝依外部審查（原檔已入庫：`docs/reviews/2026-12-16-h1-05-v2-external-review.md`）全盤修訂：P0 G01–G06 全修；P1 中 G07/G08/G09/G12/G13/G14/G15/G16 隨本輪；**G10 整塊移出本規格**；G11 改為政策硬性要求。

**審查條目 → 本檔落點**（供覆審者逐條對帳）：

| 條目 | 落點 | | 條目 | 落點 |
|---|---|---|---|---|
| G01 調度演算法 | §6.3 DRR | | G09 等待容量 | §8 |
| G02 新請求不得插隊 | §3② ∕ §5.1 | | G10 延遲百分位 | §2 移出 |
| G03 等待者狀態機 | §6.2 | | G11 burst∕起手值 | §4 ∕ §11 |
| G04 喚醒計時 | §3 喚醒執行緒 | | G12 桶名∕權重驗證 | §4 |
| G05 epoch 重放 | §7 | | G13 熱重載交易 | §9 |
| G06 事件名∕client | §5.2 ∕ §5.4 | | G14 回滾程序 | §12 |
| G07 全域觀測 | §5.3 `gate_state()` | | G15 進位∕優先序 | §5.1 |
| G08 斷線除名限縮 | §15.2 | | G16 測試計數∕CI | §10 ∕ §14 |

## 0. 基線與定位（審核者先讀這裡）

| 項目 | 值 |
|------|----|
| Repo（public） | `https://github.com/edwei-2021/hermes-egressd` |
| 本機工作目錄 | `/home/kevin/Rebuild202612/hermes-egressd` |
| 代碼基線 | main HEAD `be94c23`（自 v2 起代碼零變動；本檔與審查原檔為純文件 commit） |
| 介面正典 | `docs/SPEC.md` v0.3（介面版本 `l0.1`）；本規格生效後升 v0.4∕`l0.2` |
| 現行測試基準 | repo 92 案全綠；合規包 `hermes-l0-conformance` 12 案全綠（**目前不在 CI**，§10 收編） |
| 本規格動到的檔案 | `egressd/policy.py`、`egressd/core.py`、`egressd/statestore.py`、`egressd/server.py`（新方法註冊）、**`egressd_client.py`（G06：`_DENY_MAP` 映射）**、`docs/SPEC.md`、新測試 `tests/test_global_gate.py` |
| 合規紅線 | 測試流量只打 `127.0.0.1` fixture；零密鑰零個資入 repo；L0 不碰外部網站 |
| 誠實上限 | 本地測試**無法證明**生產流量必經 `acquire`；部署計畫須盤點所有必須改接 `acquire` 的 client（§13） |

## 1. 病根（同 v2）

桶間零閘門：N 桶同全速→出口總量無人管；飽和競爭無仲裁→插隊無上限、小需求者可被餓死（演算法性質）。本規格補：**全局速率閘**＋**整數量子差額輪轉（DRR）仲裁**。

## 2. 目標／非目標

**目標**
- 出口總速率上限（全桶共用令牌池），政策明確開啟、預設停用；停用態對現存測試零干擾。
- 飽和且本地合格（eligible）的桶，長期發證份額收斂到權重比例；連續在隊且合格的桶在**有限次他人發證內**必獲證（§6.4 條件式措辭）。
- 崩潰重放跨政策 epoch 不誤讀歷史（§7）；一切拒單不扣任何令牌。
- 等待容量有上限、有回包、可觀測。

**非目標（明確移出）**
- 全域熔斷、位元組級／per-IP 整形（同 v2）。
- **延遲百分位聚合與 `slow_site` 告警（G10：v2 以 EWMA 冒稱百分位屬錯誤宣稱）→ 整塊移出**，另立里程碑並先完成其統計契約。
- 429 Retry-After 凍桶（另案）。

## 3. 架構

```
 acquire ─→ ① 鎖內：預檢 breaker/daily（現行，不動）
        ② 鎖內：調度器 pass —— 令牌先交給排隊中的合格輪次
           （G02：新請求只能用「現有輪次被考慮完」之後的餘量）
        ③ 鎖內：直接發證路徑 —— 僅當無任何合格輪次主張下一證、
           且本桶 FIFO 為空、且全局令牌足
        ④ 受阻且 timeout_s>0 → 等待登記（本桶 FIFO 尾；容量閘見 §8）
 調度器（DRR）：游標沿桶環走；拜訪某桶時加 quantum 一次，
   連發至差額用盡∕桶不合格∕全局無水；令牌不足時游標停在該桶（保留輪次）
 喚醒：專用調度喚醒執行緒（下）＋ complete∕租約回收∕熱重載∕關機顯式通知；
   reaper 1s tick 僅為「遺失喚醒」之恢復網，不寫進承諾延遲。
```

**調度喚醒執行緒（G04，新增一根，語意明確）**：
- 單一常駐執行緒，`threading.Event.wait(t)`；`t = 最近喚醒時刻 − now`（單調時鐘）。最近喚醒時刻＝min(全局下一次補到 1 令牌、各在隊桶本地下一次可用、隊頭等待者 deadline)。
- 醒後於鎖內跑調度 pass 並重算下次喚醒時刻；`complete`∕reaper∕reload∕shutdown 觸發 `set()` 提前喚醒。
- 承諾：令牌可用後「立即」調度（喚醒執行緒粒度）。reaper 只在 wake 時刻計算失靈時兜底，屬尾端恢復，不進承諾。

**線程紀律**：調度器、等待表、父桶全在 governor 現有鎖內；等待者線程＝既有 per-connection 執行緒（不另開）；喚醒後**不重新決策**，只取走等待紀錄中已定案的回包（§6.2）。

## 4. 政策介面（新增區塊，整段可省略＝停用）

```yaml
egress_gate:
  rate_per_min: 480           # 必填（啟用時）；與桶同單位（每分鐘）
  burst: 240                  # 必填（無預設值，G11）：生產值須由實測峰值推導
  max_waiters_total: 256      # 選填預設 256（G09）
  max_waiters_per_bucket: 32  # 選填預設 32
buckets:
  "591":                      # 桶名一律加引號（G12：裸 591 會被 YAML 解析成整數）
    rate_per_min: 60
    gate_weight: 1            # 選填；整數 1–100；預設 1；gate 停用時同樣驗證（G12）
```

驗證表（違規→啟動 **exit 2**；`gate_weight` 無論 gate 啟用與否一律驗證，防「日後開啟才炸」）：

| 鍵 | 規則 |
|----|------|
| `egress_gate` | 缺席∕`null`＝停用；非映射→拒 |
| `.rate_per_min` | 必填；數字（bool 拒）；0 < x ≤ 600000 |
| `.burst` | **必填、無預設**；數字；1 ≤ x ≤ 1000000（理由見 §11 包絡數學） |
| `.max_waiters_total`∕`.max_waiters_per_bucket` | 選填；整數 ≥1；per_bucket ≤ total |
| `buckets.*.gate_weight` | 選填；**整數** 1–100；預設 1 |
| 區塊內未知鍵 | 拒 |

**起手值（G11）**：`480/min` 標記 **experimental**，僅供實驗性開啟；正式啟用前須以實測秒級峰值與可容忍對外暴露量決定 `rate`∕`burst`。

## 5. RPC 介面定義

### 5.1 `acquire`（參數不變；語意依 §3 ①–④）

| 情境 | 行為 |
|------|------|
| 預檢拒（breaker/daily） | 照現行立即 deny；不進全域檢核、不排隊 |
| 有合格輪次主張下一證 **或** 本桶 FIFO 非空 **或** 全局令牌不足 | 新請求（含 `timeout_s=0`）**不得插隊**：`timeout_s=0`→立即 deny；`timeout_s>0`→排隊（容量滿→立即 `queue_full` 拒） |
| 排隊中 | 依 §6.2 狀態機至多一個終態；回包由調度器在鎖內定案 |
| 熔斷 fail-closed∕到頂 | `-1` 優先於一切（現行語意不動） |
| 半開探測 | 照過全局閘（全局無水→`breaker_open` 0.5s 重診、不發證）；**探測獲準時計入全局令牌扣減** |
| 容量滿 | `reason=queue_full`、`retry_after_s=0.5`（固定保守值）、RETRY_AFTER 類 |

**reason 決定順序（G15，確定性）**：多阻因並存時取 `retry_after` 最大者；平手依固定優先序 `breaker > daily > global > queue_full > bucket_rate > no_slot`。`retry_after_s` 為**保守估計**：無條件進位到 3 位小數，非零等待必 ≥0.001（現行 `round` 可把亞毫秒歸零的缺陷，連同桶級路徑一併改 `math.ceil`）；`no_slot` 倒數為上界估計（`complete` 可使其提前解除）。

**計量**：成功發證在鎖內**恰好一次**扣減——全局 1 令牌＋桶 1 令牌＋佔 1 槽；一切 deny（含 `queue_full`、探測被擋）**不扣任何令牌**；`complete`∕租約過期∕重複完成**不退**令牌。

### 5.2 client 端（G06）
`egressd_client.py::_DENY_MAP` 新增 `global_rate_exhausted → EgressRetryAfter`、`queue_full → EgressRetryAfter`。拒單仍是成功 RPC 的 `result.deny`，**不是** JSON-RPC error。SPEC §7 同步；介面版本 `l0.1 → l0.2`（加法式：舊 client 遇新 reason 落入既有 fallback `EgressBlocked`，不炸）。

### 5.3 全域觀測新方法 `gate_state()`（G07；資料面新方法）

```jsonc
{ "enabled": true, "epoch": 3, "rate_per_min": 480, "burst": 240,
  "tokens": 239.3, "denied": 12,
  "waiters_total": 5, "waiters": {"591": 2, "sinyi": 3},
  "cursor_bucket": "591" }
```

- 現行 `state()`（桶名映射）與 `state(bucket)`（單桶）**形狀零變更**——v2 在 `state()` 塞頂層 `gate` 鍵、與桶名 `gate` 衝突的問題由本方法消除。
- gate 啟用時，單桶物件多一個 `"waiters": n` 鍵（文件化＋測試；停用時無此鍵）。
- 讀取無副作用：回包 `tokens` 為 `(stored tokens, last_refill, now)` 的純函數「讀取瞬時值」，不寫回。

### 5.4 稽核（事件名用現行正典，G06）
既有事件不動（拒單事件＝**`acquire_deny`**，v2 誤寫 `acquire_denied` 已改正）。新增：`gate_enabled(epoch, rate_per_min, burst, buckets_n)`、`gate_disabled(epoch)`、`gate_reload(epoch, change_summary)`、`gate_waiter_cancelled(reason: removed_bucket|policy_reload|shutdown)`。等待者**每個終態至多一條**稽核：GRANTED 由既有 `acquire_ok` 涵蓋、TIMED_OUT 由 `acquire_deny` 涵蓋、CANCELLED 用 `gate_waiter_cancelled`。

## 6. 調度器：DRR＋等待者狀態機（本規格核心）

### 6.1 結構（governor 鎖內）
- `waiters[bucket]`：FIFO；元素 `{seq(單調入隊序), trace_id, deadline, state, result, event}`。
- `credit[bucket]`：**整數**差額；cap＝`max(2·w_max, 100)`；該桶佇列清空時 credit 歸零。
- `cursor`：上次拜訪位置；`quantum[bucket] = gate_weight`（整數 1–100，預設 1）。

### 6.2 等待者狀態機（G03；每等待者恰一個終態）

```
WAITING ──(鎖內選中)──→ GRANTED ：鎖內固定序列＝
    │                   ① now >= deadline？是→改走 TIMED_OUT（逾時優先於發證）
    │                   ② 重驗政策合格（reload 可能已撤桶∕撤閘）
    │                   ③ 扣全局+桶令牌、佔槽、建證、落盤（EV_ACQ 帶 §7 欄）
    │                   ④ result 寫入等待紀錄、state=GRANTED
    │                   ⑤ set(event)
    │                   喚醒執行緒「不重新決策」，原樣回傳紀錄中的 result
    │                   ⇒ 一次請求＝一個回包＝一筆帳
    ├─(鎖內 deadline 到、未被選中)→ TIMED_OUT ：回最終拒單（reason 依 §5.1 優先序）
    ├─(§9 熱重載撤閘∕撤桶)──────→ CANCELLED ：reason=policy_reload|bucket_removed
    └─(daemon 優雅關機)─────────→ CANCELLED ：reason=shutdown（先喚醒全部等待者再退出）
```

轉換只能自 `WAITING` 出發、鎖內完成；重複 set∕重複喚醒冪等；已 GRANTED 後斷線者，該證照帳照租約到期自然回收（本輪**不**做投递原子協議，誠實列 §15）。

### 6.3 DRR 調度步（G01；偽代碼）

```
def schedule_pass():                     # 冪等；喚醒執行緒∕通知∕新請求三路共用
  while gate.tokens >= 1:
    j = next_nonempty_ring(cursor)       # 環上找下一條非空佇列
    if j is None: break
    if not eligible(j):                  # 預檢∕桶令牌∕槽不合格：跳過並前移游標，
      cursor = j; continue               #   不在不合格桶累積無限差額
    credit[j] = min(credit[j] + quantum[j], cap)   # 每「拜訪」恰好加一次 quantum
    while gate.tokens >= 1 and credit[j] >= 1 and waiters[j] and eligible(j):
      w = pop_oldest(waiters[j])         # 桶內 FIFO；執行 §6.2 ①–⑤
      credit[j] -= 1; cursor = j
    if not waiters[j]: credit[j] = 0     # 空佇列不留差額
    # 全局令牌不足而停在 j：游標不動，下次補水續發（DRR deferral，非飢餓）
```

- 新請求（含 `timeout_s=0`）一律在 §3② pass 之後才可能被直接發證；本桶有等待者即不得越過（同桶 FIFO）。
- 冗餘通知只觸發 pass，**不產生 credit**（credit 只在拜訪時加）——回調數量不改變發證序列（A01 驗證點）。

### 6.4 公平性保證（條件式措辭，取代 v2 不實定理）

**條件式保證**：桶集合有限、全局補率 >0、調度器持續運作、某桶**連續有排隊需求且本地合格**、其等待者未逾時——則正整數權重保證它在**有限次他人發證內**獲證；飽和合格桶集合的長期發證份額收斂 `w_j / Σ w_active`。
**邊界（誠實）**：本地 rate∕熔斷∕daily∕槽滿∕逾時∕調度器停止都會使「牆鐘存活」前提失效；有限 `timeout_s` 可能在排到之前就逾時——**v2「starvation impossible」措辭作廢**。
**發證數上界**：單輪環中每桶至多被拜訪一次、每次至多發 `quantum`＋既存差額（cap 內）次證，故連續在隊合格桶的最長等待 ≤ `Σ_active quantum + cap` 次發證；時間上界＝該值 ÷ 全局補率。此證明**以 A01 確定性軌跡驗證後才算成立**（pending model validation）。

## 7. 狀態層與政策 epoch（G05；journal「事件 schema 變更」明說）

- **政策 epoch**：每次 enable∕disable∕reload 遞增；入稽核、快照與 journal。
- **journal 新事件型別 `GEP`**（gate epoch transition）：`{epoch, action: enable|disable|reload, rate_per_min, burst, policy_hash}`。
- **EV_ACQ 新增選填欄 `gw`**：發證瞬間全局後扣水 `{tokens, refill_ref_w, epoch}`（gate 啟用時必寫）。
- **重放規則**：從快照（含 `gate{tokens, last_refill_w, epoch}`）依序重播——遇 `GEP` 切換 epoch；遇帶 `gw` 的 EV_ACQ **直接採納紀錄水位**（歷史絕不按今日速率推算），再由最後 epoch 補水至今；遇不帶 `gw` 的舊 EV_ACQ 不動全局。**缺帳∕亂序∕epoch 斷裂→fail closed（exit 3）**，與 H0-02 紀律同。
- JSONL 信封不變，但**事件 schema 有新增**（GEP、gw）——v2「journal 格式零變更」宣稱作廢，在此明說。
- 回滾相容：優雅關機＝最終快照＋截日誌（既有 H0-02 行為），回滾程序依 §12；舊 daemon 讀新快照＝未知鍵忽略（`version` 維持 1）。以 A06 實測為準。
- 時鐘跳變∕長眠誤差維持 SPEC §12「誠實未測」同口徑。

## 8. 等待容量與超載（G09）

- 上限＝§4 `max_waiters_total/per_bucket`；**登記前先閘**（admission control 在分配長住執行緒之前）。
- 滿→立即 `queue_full` 拒單（0.5s 保守倒數，client 映射 RETRY_AFTER）；不排隊、不佔執行緒。
- 常駐執行緒上界可推導＝併發連線數（listen backlog 128 之外由核心擋在 TCP 層）；每等待紀錄記憶體 <1KB 級。
- 優雅關機：先喚醒全部等待者（CANCELLED=shutdown）再退出；測試斷言關機後計數歸零、無殭屍執行緒。

## 9. 熱重載單鎖交易（G13）

偵測到 gate 相關變更時，於鎖內一次完成：
1. 以**舊**速率補水至轉換時刻；
2. `tokens = min(tokens, 新 burst)`（縮 burst 不餵免費水）；
3. 套用新政策——`_build_states` **補刪除**已移除桶（現行只增不刪的缺陷一併修）；
4. 撤閘∕撤桶∕超新上限的等待者依 §6.2 CANCELLED 收尾（回包確定）；
5. 游標∕credit 全重置；epoch+1 寫 `GEP` 落盤；
6. 喚醒受影響等待者。
步驟中途異常→整體回滾至轉換前狀態並稽核 `gate_reload_failed`（崩潰路徑也要收尾）。disable→re-enable＝新 epoch、新水位（灌滿新 burst）。`breaker_reset` 不動全局。

## 10. 回歸錨與 CI（G16）

- 合併門檻：repo 全綠＋**報 CI 實際 collected 數**（場景數 ≠ collected 數，v2 的「92＋26=118」是場景計數，改正）。
- 外部合規包收編進 CI：job 以 **commit hash 釘死** `hermes-l0-conformance`，跑 12 案、印出釘選 hash 與種子。
- 假隨機測試固定兩顆種子、**失敗時印種子**；CI∕nightly 另跑一組小規模擴充種子；任何失敗種子存為回歸 fixture。
- 停用路徑零成本錨：政策無 gate → 全量現行測試零更動全綠。

## 11. 令牌桶包絡（G11；文件必載數學）

滿水起步的令牌桶在長度 T 的視窗內至多發 `B + r·T` 證。例：`rate=480/min, burst=240` 的首分鐘上限＝720。本規格**不宣稱**「每分鐘 480 硬上限」；平均補率與滾動上限分開敘述；生產值待秒級實測核定（§4 experimental 標記）。

## 12. 回滾程序（G14；取代 v2 不實宣稱）

1. `shutdown`（管理面優雅關機→最終快照＋截日誌）；
2. 政策檔**整段移除** `egress_gate` 與所有 `gate_weight`——舊 `policy.py` 嚴格模式連 `egress_gate: null` 都拒（`policy.py:57-59` 實查），v2「設 null 即回滾」對舊程式碼不成立，此處改正；
3. 啟動釘選的舊版 daemon：讀快照（忽略 `gate` 未知鍵）、日誌已截空。
若無法優雅關機（journal 帶 GEP/gw）：**不得直接 revert**——先以新版壓實至快照再走上述流程；A06 實測通過前，回滾宣稱標 **pending**。

## 13. 部署盤點（review 誠實條款）
本地測試不能證明生產必經閘。上線前產出「必須改接 `acquire` 的 client 清單」入部署檔，逐項打勾；未接線者視同未受管。

## 14. 測試規格（場景制；collected 數報 CI）

### 14.1 介面（政策∕契約∕client）
| # | 內容 | 斷言 |
|---|------|------|
| IF-01 | `egress_gate: null`∕缺席 | exit 0、`gate_disabled` 稽核、`gate_state().enabled=false`、桶物件無 `waiters` 鍵 |
| IF-02 | 缺 `rate_per_min`∕缺 `burst` | 各 exit 2（burst 無預設） |
| IF-03 | `rate_per_min ∈ {0,-1,"x",true,600001}` | 各 exit 2 |
| IF-04 | `burst ∈ {0,-3,"b",1e9}` | 各 exit 2 |
| IF-05 | `gate_weight ∈ {0,101,1.5,"w",true}`；gate 停用時同測 | 各 exit 2（停用也驗證） |
| IF-06 | 未知鍵∕`per_bucket > total` | exit 2 |
| IF-07 | 桶名 `"591"`（YAML 引號） | RPC `acquire("591")` 可領證（G12） |
| IF-08 | 飽和閘經**真 client＋真 UDS** | 拋 `EgressRetryAfter(code="global_rate_exhausted", retry_after_s>0)`；稽核**恰一條** `acquire_deny`；deny 不打 HTTP fixture（G06） |
| IF-09 | `gate_state()` 三態（enable/disable/reload） | §5.3 形狀逐鍵；與兩形 `state` 並存零衝突；讀取前後水位不因讀而變 |
| IF-10 | `retry_after_s` | 高流速亞毫秒情境進位後 ≥0.001；reason 依 §5.1 優先序確定性 |

### 14.2 功能（含審查指定 A 系列）
| # | 內容 | 斷言 |
|---|------|------|
| FN-01 | 相容錨：政策無 gate | 現行全量零更動全綠 |
| **A01** 權重軌跡 | FakeClock；A:B＝3:1 飽和合格；每步 1 全局令牌；**變異冗餘回調數** | 長期計數收斂 3:1；回調數不改變發證序列；等權→文件化初始游標後嚴格 a,b,c（G01） |
| **A02** 不得插隊 | A、B 排隊、閘空；持續注入 `timeout_s=0` 新到 A | 舊 B 輪次在**有界**次數全局發證內獲證；新 A 不得越過舊 A 等待者（G02） |
| **A03** 原子競態 | 同一虛擬時刻並發：發證∕deadline∕CANCEL∕reload；強制重複喚醒 | 每等待者恰一終態、至多一證一扣帳、無佇列洩漏；`now>=deadline` 優先於發證（G03） |
| **A04** 計時邊界 | t=0 抽乾、t=0.5 補水、等待者 deadline t=0.8、reaper tick t=1 | t≤0.8 獲證（喚醒執行緒承諾）；若降格只用 tick，測試與文件須同步改列 `time_to_credit+1s` 界（G04） |
| **A05** epoch 重放 | `120→60`、`on→off→on`、burst 縮水、舊無閘 journal，各自 SIGKILL 於壓實前 | 重啟後首決策＝不中斷基準線同有效時刻結果（G05） |
| **A06** 回滾實測 | 依 §12 流程＋釘選 pre-feature daemon | 舊 daemon 啟動成功、桶計數語意不變；非優雅情境標 pending 不得宣稱（G14） |
| **A07** client∕稽核 | 飽和閘真 UDS 真 client（端到端收編 IF-08） | 同 IF-08 |
| **A08** 容量上限 | 灌滿 per-bucket∕total；混逾時∕斷線；再放行他人 | `queue_full` 確定回包；執行緒∕計數不超上限、終歸零；關機喚醒全部（G09） |
| **A09** 包絡與守恆 | 種子偽隨機跨桶到件；獨立參考令牌∕差額模型＋槽∕daily | 每證同滿父∕子包絡；探測計入全局閘；deny 零扣減；重放後守恆不變 |
| **A10** 觀測一致性 | enable/disable/reload 下查兩形 state∕health∕gate_state | 形狀精確、同讀瞬水位∕waiters 自洽 |
| FN-11 | 熱重載單鎖（§9 步 1–6） | 縮 burst 不免費水；撤桶者收 `bucket_removed`；epoch+1 落盤；游標重置；中途異常整體回滾 |
| FN-12 | 壓實等價 | gate 欄∕gw 重放逐欄位等價 |
| FN-13 | 半開探測 | 全局無水時探測不放；有水時探測**扣全局 1** |
| FN-14 | 等待風暴 | 100 waiter（各自 timeout）＋飽和閘：**非零發證進度＋實測份額**，禁止「全數逾時仍綠」（G16） |
| FN-15 | 滑動視窗 | 總量上限以**滑動視窗∕參考模型**驗證，非單點 60 分鐘斷言（G16） |

執行紀律：一案一 commit 一跑全量；IF→A→FN 逐案 red-green（先把修復退回、證明測試會紅，再修復）。

## 15. 已知未解／誠實清單（併入 SPEC §12）
1. GRANTED 後斷線：證照租約期內仍計帳，無投递原子協議（本輪非目標）。
2. 斷線即時除名：v2「reaper 除名」宣稱**作廢**——現行同步 dispatch 無法於阻塞中偵測斷線；除名僅於 deadline 或優雅關機發生（G08 採「限縮承諾」方案；server→governor 顯式 cancel token 列後續輪）。
3. 時鐘跳變∕長眠、壓實中途崩潰窗：維持 SPEC「誠實未測」清單。
4. 生產 client 收編率：以 §13 清單為準。

## 16. 審查者請逐條覆核
1. §6.3 DRR 偽代碼：游標保留∕跳過∕cap∕空佇列歸零規則下，A01 的 3:1 是否收斂？等權是否嚴格 RR？
2. §6.2 狀態機①–⑤鎖內序列：有無雙回包∕雙扣帳∕殭屍佇列路徑？`now>=deadline` 優先序是否無縫？
3. §3②∕§6.3 與 `timeout_s=0` 的互動：新請求是否殘留任何插隊窗口？
4. §7 重放：GEP＋gw 是否足以跨 epoch 重建？「採納紀錄水位」與末 epoch 補水的交界有無雙計∕漏計？
5. 喚醒執行緒：reload∕桶增刪下 wake 時刻計算正確性；reaper 兜底是否確不進承諾。
6. §9 reload 單鎖：步 1–6 中途異常的收尾是否完整（崩潰路徑也要收尾）？
7. §12 回滾：優雅關機前置如實；A06 未跑前標 pending 是否足夠？
8. §14 每案斷言可否獨立覆核（有無「大概會好」型斷言）？

## 17. 拍板記錄
- Q1 起手值：**暫緩**；experimental 標記、生產值待秒級實測（review 建議，Ed 同意方向）。
- Q2 權重：**預設 1（＝Ed 純 RR 原案）**；要差異才手動設 1–100 整數（review 建議，Ed 同意方向）。
- Q3 等待登記取代 20ms 輪詢：**准**，以 G01–G04∕G08∕G09 的原子交接∕計時∕容量定義為前提；首輪若縮水只做全局閘，**不得宣稱** FIFO∕加權∕防餓死（首輪即全套上，此條為防縮水條款）。
