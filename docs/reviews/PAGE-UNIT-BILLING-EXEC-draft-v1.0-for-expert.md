# 頁次計價執行草案 v1.0（送外部專家審議；未動工）

- 依據規格：`SPEC-REQ-pageunit-20261220.md` v1.0（Ed 已准駁 O1–O4，凍結）
- 代碼基底：hermes-egressd main `04ffbb0b7df8f1d0642691f04b4e66b7750e16d4`（以下行號皆指此 SHA）；hermes-realestate-core main `5e4e297f7d81fae7bb47ec097cd4035c4285c366`
- 取代本目錄 `PLAN-pageunit-v0.1-review.md`（v0.1 為目錄級摘要，本檔為可實施∕可攻擊的設計）
- 日期：2026-12-20｜起草：H｜審後逐條准駁，准後才開工

## 0. 給專家的閱讀指南
本檔要審的是**執行設計**（改哪些檔、介面契約怎麼動、狀態機完不完整、數字怎麼推、測試怎麼證），不是規格本身。規格紅線視已定案：只控我方節奏、對站方帳目誠實（真 request 全入 daily cap）、熔斷∕租約∕域名冊∕稽核全保留。文中每個函數∕行號都可在基底 SHA 覆核。§10 是我方自認最脆弱、最需要你戳的五個點。

## 1. 因果鏈（為什麼非改不可）
現有計價單位＝「一個 permit＝一個 request」。但瀏覽器一趟渲染的流量形態是 1 個主文件＋N 個站內子資源（實測：信義單頁真請求 ≈150 筆、事件 357 筆，其中 116 筆被自家 `rate_exhausted` 掐死且不重試）。單位錯配的後果鏈：桶速率以 request 計 → 單頁吃掉整桶分鐘配額 → 後續頁面 `rate_exhausted` → 掃描不完整→ 資料缺口 → 只能重掃 → 對站方產生**重複**流量（與節流初衷相反）。把准入單位改成「頁次」後：速率控的是「每分鐘開幾頁」＝我方真正可控、對站方語意誠實的節奏單位；子資源不再逐筆搶令牌，但**每筆仍入 daily 硬頂帳**——站方看到的每日真請求數一點不少。

## 2. 設計總覽（兩帳同源）
```
CDP Fetch.requestPaused (cdp.py)
  └─ 分類 phase ∈ {page_open, page_subresource, per_request}
  └─ page_id（sidecar 計算的不透明字串，daemon 不解構）
       │
  BrowserGate.on_paused → PairingLedger.acquire(key, ..., page_id, phase)
       │ RPC acquire(bucket, op, timeout_s, trace_id, host, page_id, phase)   ← 新參數，缺席＝現行逐筆行為
       ▼
 daemon Governor.acquire
   ├─ page_open        ：吃 1 枚 rate 令牌＋佔 1 併發槽＋daily+1＋開頁（R5 計數器歸零）
   ├─ page_subresource：不吃令牌、不佔併發槽、daily+1、頁計數+1（超 R5 上限→拒發＋ANOMALY）
   └─ per_request      ：第三方／HTTP 直連＝現行語義逐字不变
```
- **准入帳**＝桶的令牌∕併發消耗（頁次制）；**硬頂帳**＝`daily_used`（真 request 制，`core.py:970` 發證即 +1，不動）。兩帳由同一條發證路徑產生，不另立第二套計數器（R4∕Ed「同源參數綁定」標準）。
- daemon 對 `page_id` 是**不透明鍵**：只拿它做「同頁計數∕結算」，不解析 URL（分層：站點語意留在 sidecar）。

## 3. 定義
- **頁次（page unit）**：規格 §3 定義照錄——同一瀏覽器 target 在主文件 URL 未變期間我方送出的全部請求＝1 頁次；主文件 URL 改變（含站內跳頁∕分頁）＝新頁次；同頁重新整理∕后退重新載入＝新頁次（O4）。
- **`page_id`**（sidecar 生成）：`sha256(f"{context_id}|{top_target_id}|{首次主文件請求的 fetch requestId}")[:32]`。重新整理∕后退∕跳頁必然產生新的主文件 fetch requestId ⇒ 新 `page_id`，O4 由構造自然成立，不需額外偵測。
- **phase**：
  - `page_open`＝受保護目標站的 top-level 主文件請求；
  - `page_subresource`＝同站、屬某已開頁次的其他請求（站內子資源∕同站 iframe∕主文件 redirect 中間跳之後的落點）；
  - `per_request`＝其餘一切（站外第三方子資源【O3】∕HTTP 直連∕未掛 `unit: page` 的桶）→ 現行逐筆路徑逐字不变。

## 4. 介面契約（RPC 增量，向後相容）
`acquire` params 新增兩個**可選**欄位：
| 欄位 | 型別∕約束 | 語義 |
|---|---|---|
| `page_id` | str ≤64 或 None | 頁次鍵（不透明）；phase≠per_request 時必填 |
| `phase` | `"page_open"∣"page_subresource"∣"per_request"`，預設 `per_request` | 計價相位 |
規則（daemon 端硬驗證，仿 `core.py:465-475` 現行 bad_params 風格）：
- 欄位缺席或 `per_request` ⇒ 走今日路徑，零行為變更（舊客戶端∕HTTP 直連不受影響）。
- `phase≠per_request` 但桶未宣告 `unit: page` ⇒ `DENY_POLICY/page_unit_not_enabled`（防客戶端∕政策漂移錯配，比靜默降級誠實）。
- `page_subresource` 但 `page_id` 從未見過 `page_open`（daemon 重啟∕崩潰後孤兒）⇒ **不拒**：就地開隱式頁（計數從 1 起），記 `AUDIT page_orphan`（R3「崩潰結算從寬、帳不撒謊」）。

## 5. 逐檔改動清單
### L0 daemon（hermes-egressd）
| 檔∕錨點 | 改動 |
|---|---|
| `egressd/core.py` `BucketState.__init__`（:58-87） | 新增 `unit`（"request"∕"page"，讀 cfg）、`page_hard_cap`、`pages: dict[page_id, PageEntry(req_count, last_seen)]` |
| `egressd/core.py` `acquire`（:461） | 簽名增 `page_id=None, phase=None`；驗證規則 §4；`phase=="page_open"`→現行 `_try_issue` 全路径（令牌∕槽∕daily）＋建頁；`"page_subresource"`→跳過令牌∕槽、保留熔斷∕daily∕host 檢查、頁計數超限走 §7 R5；每日檢查 `_prechecks`（:925）語義不变（O2） |
| `egressd/core.py` `_try_issue`（~:970） | 發證 `daily_used += 1` 不動；頁次模式發證回傳附 `page_id` |
| `egressd/core.py` `_reap_all`（:441）∕租約逾期 | **軟租約分相**：主文件 permit 逾期＝現行 violations+1∕ANOMALY 照舊；子資源 permit 逾期＝釋放＋`AUDIT subresource_lease_expired`、**violations 不變**（推導見 §7-d） |
| `egressd/core.py` `state()`（:1212） | snapshot 增 `pages_open`、`unit`（觀察∕G2′ 核帳用） |
| `egressd/server.py` :275-279 | dispatch 顯式加傳 `params.get("page_id"), params.get("phase")`（此處遺漏＝靜默降級，測試 T12 反捕） |
| `egressd/core.py` `_load`∕政策驗證 | 桶 cfg 白名單加 `unit`∕`page_hard_cap`；`unit: page` 需附 `page_hard_cap`（缺＝載入拒絕），沿用 `_check_generation_caps`（:220）紀律 |
### L0 sidecar（受管瀏覽器鏈）
| 檔∕錨點 | 改動 |
|---|---|
| `egressd_sidecar/cdp.py` `_Target`（:144-149） | 增 `parent_id∕top_target_id()`：自 `attachedToTarget.targetInfo` 記 parentId，沿 parent 鏈爬到 `type=="page"`（OOPIF∕iframe 歸屬 top-level，規格 R1） |
| `egressd_sidecar/cdp.py` `_on_paused`（:497） | 分類器：`params["type"]=="Document"` 且 frameId 屬該 page target 主框∕（iframe target 依 parent 鏈歸 top）且 host 映射桶已掛 page 制 ⇒ `page_open`（並記本頁 canonical 主文件 URL＝**最終**落點 URL，redirect 跳見 §7-b）；同站非主文件 ⇒ `page_subresource`（帶既有 page_id）；其餘 ⇒ `per_request`。redirect 中間跳：沿用 :505-515 結算上一跳，新 hop 以 `page_subresource` 續同一頁（不另吃令牌） |
| `egressd_sidecar/governor.py` `acquire`（:102） | 參數∕RPC payload 增 `page_id`∕`phase`（None 時不附欄＝wire 向後相容） |
| `egressd_sidecar/ledger.py` `acquire`（:49） | 透傳參數；`_Entry` 記 phase（結算∕snapshot 需要） |
| `egressd_sidecar/browser_gate.py` `on_paused`∕`PausedRequest`（:16-40） | 協定增 `page_id∕phase` 唯讀屬性；准入失敗 fail-closed 語義逐字不变 |
| `policy/buckets.yaml` | `bsinyi`∕`b591` 先試：`unit: page`＋`page_hard_cap: 300`（推導 §7-a）＋每數字附推導註解（現行文件紀律） |
### L4（hermes-realestate-core）
- **零代碼改動**（受管瀏覽器全鏈在 sidecar）。新增**只讀**對帳腳本 `tools/reconcile_two_ledger.py`：讀 daemon `state()`＋audit diff，輸出「頁次∕令牌∕daily∕上游真 request」四欄對照表（G2′ 證據產器）。
### 審計
- `egressd/audit.py` `emit` 為泛型欄位透傳（零改碼）；新事件名：`page_open`∕`page_close`∕`page_orphan`∕`subresource_lease_expired`∕`page_hard_cap`，各附 `page_id∕phase∕host`。

## 6. 頁次狀態機（daemon 視角，含崩潰路徑）
```
(absent) ──page_open 發證──▶ OPEN(req=1)
OPEN     ──page_subresource─▶ OPEN(req+1)          …每筆 daily+1
OPEN     ──req>page_hard_cap▶ 拒絕子資源＋ANOMALY（頁不死，其他頁不受影響）
OPEN     ──idle > page_idle_s──▶ CLOSED（回收）
daemon 重啟 ──▶ 舊頁全丟失；孤兒子資源→就地隱式開頁（§4）＋page_orphan 稽核
```
- `page_idle_s = 2 × lease_s`（**同源綁定**：頁生命訊號就是頁內 permit 的租約；租約能活多久，頁的空窗就容忍多久。預設 2×120＝240s）。
- 「結算」不需 load 事件：daemon 以「頁內 permit 全部歸還＋idle TTL」為完結——比上層 load 事件可靠（崩潰∕導航中止都不會漏帳）。
- 併發槽語義重定義（僅 page 桶）：**併發＝同時打開的主文件數**；子資源不佔槽（推導：子資源佔槽會自我死鎖——頁內 20 個圖等不到自己頁的槽）。

## 7. 關鍵裁決∕每個數字的推導
- **a. `page_hard_cap: 300`**＝2× 實測自有域名單頁真請求 ≈150（A6 產物∕Q1 證據鏈 `docs/q1-sinyi-20261220.md`）；2 倍＝正常長頁（圖∕字體∕analytics 全載）不觸頂、失控頁（無限滾∕第三方迴圈）2 分鐘內被停。觸頂動作：停發**該頁**後續子資源（abort）＋`page_hard_cap` 稽核；主文件∕其他頁不動。
- **b. redirect＝同一頁次**：302 鏈的最終落點才是規格「主文件 URL」。中間跳已吃過令牌？——**只有首跳吃**：首跳＝`page_open` 吃 1 令牌，其後每跳＝`page_subresource` 吃 0（現行碼每跳重新 acquire 會重複吃令牌，本案修正之；daily 仍每跳 +1，跳也是真 request，帳目誠實）。
- **c. iframe 歸屬**：同站 OOPIF→parent 鏈歸 top-level 頁，其文件∕子資源皆 `page_subresource`；**跨站** iframe→按 host 落自己桶逐筆 `per_request`（O3）。parentId 可得性以 E14 實測閘證（§10-2）。
- **d. 子資源租約逾期不記 violation**：violations 是熔斷輸入，熔斷要抓的是「我方放出去卻被站方打回」的信號；瀏覽器換頁∕中止導航會留下一批永遠不會 finish 的子資源 permit（12-20 favicon 教訓：violations+2 汙染熔斷輸入），這是**瀏覽器生命週期常態、不是被封信號**。主文件 permit 照舊記 violation。daily∕令牌不退還（誠實：請求真的發出去了）。
- **e. 桶速率語義**（政策檔註解改寫，數值不动）：`bsinyi 10/min` 由「10 request∕分」改讀「10 頁∕分（＋每頁 ≤300 子資源直通、daily 硬頂 3000 真 request∕日不变）」。灰度期用 G2′ 對帳表確認對站日流量不升（预期降：重複重掃消失）。

## 8. L0 介面測試矩陣（全要證據，skip＝未過）
### G1 單元（新檔 `tests/test_pageunit.py`，fake clock 現行紀律）
| # | 斷言 |
|---|---|
| T1 | `page_open` 吃 1 令牌∕佔 1 槽∕daily+1∕建頁 |
| T2 | 同頁 `page_subresource` × N：令牌消耗 0、槽占用不变、daily+N、頁計數 N |
| T3 | 新 `page_id`（重載∕跳頁構造）→ 新頁、再吃 1 令牌（O4） |
| T4 | 頁計數 > `page_hard_cap` → 該頁子資源拒發＋`page_hard_cap` 事件；他頁不受影響（R5） |
| T5 | 第三方 host → `per_request` 落自己桶逐筆語義（令牌∕槽全計） |
| T6 | 每日檢查：unit=page 桶 `daily_used` 以真 request 計（非頁數）（O2∕兩帳一致） |
| T7 | `phase` 缺席＝現行逐筆行為逐字不变（回歸錨；HTTP 直連路徑不破）（G3） |
| T8 | 桶未掛 `unit: page` 而請求帶 phase → `DENY_POLICY/page_unit_not_enabled` |
| T9 | 孤兒 `page_id`（無 open）→ 隱式開頁＋`page_orphan`，不拒（daemon 重啟路徑） |
| T10 | 子資源 permit 租約逾期 → 釋放、`subresource_lease_expired`、**violations==0**；主文件逾期 → violations+1 照舊 |
| T11 | `page_idle_s` 回收＝2×lease_s 綁定式驗證（改 lease_s，閘值跟著動） |
| T12 | server dispatch 漏傳欄位反捕：經**真 RPC 端到端**（非直接呼 core）送 phase，斷言 daemon 端收到 |
| T13 | 政策載入：`unit: page` 缺 `page_hard_cap` → 拒絕載入；非法 phase 字串 → bad_params |
### G2 整合（真 Chromium∕loopback fixture，`tests/test_sidecar_browser.py` 擴充 E11–E15，CI browser job）
| # | 場景∕斷言 |
|---|---|
| E11 | fixture 頁 1 主文件＋20 同站子資源，smoke 桶掛 page 制：令牌消耗 **1**、daily **21**、close 後 violations **0** |
| E12 | 302 一跳導航：令牌 1、daily 2（跳亦入帳） |
| E13 | 同站 iframe：全部請求同一 page_id、無第二枚令牌 |
| E14 | OOPIF 跨站 iframe：parent 鏈歸屬∕跨站子資源落自己桶逐筆——**可得性實測閘**（失敗即紅牌上報，不繞） |
| E15 | 重新整理∕后退∕popup：各成新頁次（令牌∕頁計數對照表） |
### CI∕上線閘
- `ci.yml` browser job 新增具名步驟 **B7**：跑 E11–E15＋`tools/check_diagnostic_junit.py --min-tests 5`（B6 同模式）；`L0_DIAG_PIN`∕E1–E10∕B4∕B5 全量不回退（G3）；回報**逐閘** commit SHA∕executed∕skipped∕failed∕errors（專家紀律）。
- **G2′ 真站人工**（嚴禁進 CI）：A6 同指令重跑新信義列表頁 ×2（unit 開∕關各一）→ `tools/reconcile_two_ledger.py` 出四欄對照表（頁次∕令牌∕daily∕audit diff 上游真 request）；判定：卡數 ≥18、自有域名必要資源零 fail、violation 0、daily 兩帳互對。

## 9. 遷移∕灰度∕回滾
1. **PR#1（L0 全部代碼∕測試∕CI；政策檔只加欄位定義、不掛桶）**＝合併後**零行為變更**（T7 擔保）。
2. 灰度：僅 `bsinyi` 加 `unit: page`＋`page_hard_cap` → G2′ 對帳 → 真實掃描一輪觀察（兩帳表貼回覆）。
3. 穩定 ≥1 週 → `b591` 跟進（同流程）。
4. 回滾＝yaml 刪 `unit: page` 一行（daemon reload 即回逐筆制；無 DB∕狀態遷移，頁計數器是純記憶體）。
5. 部署順序：daemon 先新版（可收可不收新欄）→ sidecar 再送新欄（server dispatch 顯式驗證 T12）。

## 10. 我自認最脆弱、請專家優先攻擊的五點
1. **主框判定**：`params["type"]=="Document"` 加 frameId 歸屬在「站內 pushState 軟導航」時不會再觸發 Document——軟導航算同一頁次（無新文件請求），符合直覺但規格未明寫，請裁。
2. **OOPIF parentId**：`attachedToTarget.targetInfo.parentId` 在 headless＋auto-attach 下的可得性未實測（E14 就是為它設的閘）；若拿不到，降級方案＝iframe 一律按其 top session 的 host 歸頁（可能把跨站 iframe 誤歸保護頁），需專家選邊。
3. **子資源不佔槽**：單頁 300 併發子資源直通的下游衝擊（loopback 不怕；真站靠 R5∕daily 兜底）是否需要每頁併發軟上限（例 16）？我方目前倾向不加（R5 已限總量、瀏覽器自身有併發池），請裁。
4. **隱式開頁的帳目**：daemon 重啟後舊頁令牌已隨記憶體消失＝該頁只花了 0 枚准入帳——誠實性以 `page_orphan` 稽核補洞，是否需要更嚴（例重啟後首 N 分鐘降速）？
5. **daily 在發證時 +1**（:970）：被 abort 的站內子資源（R5 觸頂前已發證者）不退還——對站方帳目這是对的（請求已出網），但灰度期 daily 消耗可能比逐筆制**快**（不再排隊自然篩掉一部分），需 G2′ 實測後才准 b591 上線。

## 11. 非目標
不动 HTTP 直連路徑∕熔斷∕租約∕407 憑證協定∕域名冊∕daily 數值；不存任何 body∕headers（本層欄位紀律不变）；不動 raw 產物治理（v0.2 定稿）；不在本案處理 Q1∕Q4∕排程。

## 12. 交付清單（完成定義）
① PR#1 合併 SHA；② 各 CI 閘（unit×2∕integration×2∕browser B7＋E1–E15∕diagnostic）逐閘 SHA＋executed/skipped/failed/errors（日誌逐行，不信顏色）；③ 灰度 bsinyi G2′ 四欄對帳表；④ 一輪真實掃描後兩帳觀察報告；⑤ `b591` 上線報告。任一項未達＝該段未完成，不得回報「已上線」。
