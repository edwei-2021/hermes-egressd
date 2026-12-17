# P5 執行計畫：瀏覽器 sidecar（H0-04/05）＋ 部署接線（給專家審查稿）

日期：2026-12-17｜基線：main `92f76d4`（全量 254 綠、CI 雙版本綠、外部覆核三案已收）
狀態：**待專家意見 → 待 Ed「開工」**。本檔是計畫，不是實作紀錄。

---

## 0. 順序與因果（先 sidecar、後接線）

1. sidecar 是純程式開發＋本地 fixture 驗證，**零系統風險**；接線是運維，環境變數／
   systemd 掛錯會影響全機排程——風險高的放在依賴齊全之後一次做對。
2. 接線要「三條路一次接齊」（requests 系領證客戶端、playwright→sidecar、
   看門狗只讀面）。sidecar 先完成，接線就不用分兩輪、舊鏈不用接兩次。
3. 房地產抓取鏈目前全停（Ed 重建期決定），提早接線省不到流量；把接線留到
   sidecar 就緒，用一次完整煙測證明全部路徑。

---

## 1. 上呈專家的設計争點（先裁這個，才動程式）

### Q1（核心）：HTTPS 的「領證粒度＝每筆實際 HTTP 請求」在哪一層落地？

契約張力（逐字）：
- SPEC §13.1：`HTTPS 只做 CONNECT 轉發，proxy 看得到「連到哪個 host:port」，看不到路徑∕內容。`
- SPEC §13.2：`領證粒度＝每筆實際 HTTP 請求：proxy 對每個到在册主機的請求（含 subresources）向 daemon acquire`

**CONNECT 代理數不到隧道內的請求數**（keep-alive／HTTP2 多工把幾十個請求塞一條
連線）——「proxy 逐請求 acquire」在 HTTPS 上物理做不到，除非 TLS 攔截（Ed 合規紅線，
禁止）。契約 §13.2 又指定歸證用 Playwright `requestfinished`/`requestfailed`
事件＝CDP 層，暗示正解是瀏覽器層觀察。

**我方提請裁決的候選方案：**
- **方案 A（我方推薦）**：雙層分工——
  - **准入點移到 CDP**：以 CDP `Fetch.requestPaused`（或等價 Playwright route 鉤子）
    在**每個請求外出前**同步 `acquire`；deny → `Fetch.failRequest`，請求不外出。
    這滿足「每筆請求、含 subresources、事前擋」，且不是 TLS 攔截（觀察點在
    瀏覽器自身的自動化協議層，瀏覽器仍是 TLS 端點，內容不解密）。
  - **proxy 降為連接層兜底**：只做 ①無 tag/未在册連線的攔截＋`ANOMALY untagged`
    ②防旁路的強制出口（瀏覽器只准經它出去）。
  - 歸證維持契約原樣：`requestfinished`/`requestfailed` 真狀態碼，URL＋session tag
    配對 permit。
  - 代價：CDP 攔截是同步往返（每請求一次 UDS acquire），抓取延遲增加；
    `Fetch` domain 攔截模式與併發請求的互動需實測（列入驗收）。
- **方案 B**：proxy 只在 CONNECT 層逐**連線** acquire，請求級只歸證不准入。
  便宜但違背 §13.2 字面（deny 來不及擋隧道內第 2 個以後的請求）——除非政策接受
  「連線級限流＋請求級記帳」的降級宣稱。我方認為不可接受（591 封鎖根因就是
  請求級突发），列出僅為完整性。

**若准 A，附帶三案一併裁決：**
- A1 **配對表邊界**：permit 以 `(session_tag, request_id, url)` 暫存；表要有
  TTL（提議＝permit lease 時限）＋條目上限（提議＝`min(併發桶上限, 4096)`，
  到頂記 `ANOMALY pairing_overflow` 並以 `error` 歸證釋放，不得洩漏槽位）。
  崩潰路徑：sidecar 死 → daemon 端憑 lease 過期自動保守處理（既有 H1 語意，不新增）。
- A2 **deny 響應面**：HTTP→本地 429/503 錯誤頁；HTTPS→`failRequest(connection_failed)`；
  同時必須抑制 Chromium 內部重試造成「 deny 後又外出」（驗收案：deny 一次、
  fixture 站 hits 增量必須為 0，沿用 I3 測法）。
- A3 **untagged∕unpermitted 的擋或記**：契約 §13.3 說 ANOMALY「只記不擋」，但
  unpermitted（在册主機、配不到桶）若放過＝治理旁路。提議：**在册主機無有效 permit
  → 擋＋記**；未在册主機→由 daemon `no_bucket_map` 決定（既有語意）。
  請專家確認是否縮窄 §13.3 的「只記不擋」到 untagged-only。

### Q2：接線範圍邊界（避免被理解成改舊鏈）

本計畫接線＝**基礎建設就緒＋煙測證明**，不改寫既有房地產腳本（那些鏈的重寫屬 L4
新 repo，重建主線）。「舊 cron 全改掛 env」不在本計畫：領證制是**程式碼層**接線
（用 `EgressClient`/sidecar），不是 `HTTP_PROXY` 環境變數能表達的。

---

## 2. Stage A：sidecar 實作（repo 內新模組 `egressd_sidecar/`）

依 H1 紀律：一步一 commit 直推 main、CI 綠才進下一步、紅基準用 stash 反證。

| 步 | 內容 | 驗收 |
|---|---|---|
| A-1 | 骨架：loopback proxy（僅 127.0.0.1，隨機端口）＋CONNECT 轉發＋session tag 注入∕校驗 | 單元＋真 chromium 掛載煙測 |
| A-2 | 准入∕歸證橋：依 Q1 裁決結果接 daemon（acquire/complete/cancel），配對表含 A1 邊界 | 本地假站＋真 chromium：每請求一證、deny 不外出（fixture hits＝0） |
| A-3 | ANOMALY 兩類落地（§13.3 原文測法）＋A3 裁決後的擋/記矩陣 | 契約要求：本地 fixture 瀏覽器**實際觸發**兩類 ANOMALY |
| A-4 | 崩潰∕重啟路徑：sidecar 死→daemon 語意；daemon 死→sidecar 行為（保護域名 fail-closed：寧可全部斷，不裸連） | SIGKILL 雙向注入測例 |
| A-5 | 文檔∕範例：`examples/browser_scrape.py`（L4 用法的正典起點）＋SPEC §13 依裁決修訂 | 文件與測例互引 |

開發依賴：本 repo venv 裝 `playwright`＋chromium build（僅開發/CI 用，CI runner
裝法列入 A-1 驗收；不動生產 venv）。合規紅線不變：測試只打 `127.0.0.1` fixture。

## 3. Stage B：部署接線（sidecar 全綠後）

| 步 | 內容 | 紅線∕回滾 |
|---|---|---|
| B-1 | systemd **user** unit 常駐 daemon（WSL＋linger 已驗證可用）：絕對路徑、`Restart=on-failure`、state/audit 目錄權限 0750、開機自啟 | 不做任何 shutdown/reboot；停 daemon 只准 `systemctl --user stop`＋admin socket `shutdown`，需 Ed 在場回合 |
| B-2 | 保護域名清單進政策檔（每數字附推導）＋fail-closed 行為煙測 | 政策檔變更走 reload 守衛（R1 已釘） |
| B-3 | 三條路煙測：requests→`EgressClient`、playwright→sidecar、看門狗→只讀面 `gate_state`；各自跑真 fixture 全鏈 | 每條留 audit＋ANOMALY 檔證據路徑 |
| B-4 | **跨重啟生產驗證**：等 Ed 方便的重啟時機（1206B 01:00 提醒窗口或 Ed 指定），證明 daemon 隨機自啟、state 重放無損、在途證保守處理 | 時機完全由 Ed 決定，我方只發「準備好了∕重啟後請說一聲」 |
| B-5 | 回滾基線：發 tag `p5-sidecar-wiring`；接線前後各留 `health`＋`policy_get` 快照 | 回滾＝disable unit＋舊腳本原樣（舊鏈未被本計畫改動，天然可退） |

## 4. 不在本計畫（明確排除）

- 房地產舊鏈改寫（L4 範圍）、cron 重排到 reporter/sysops（屬任務域重建）。
- 熱啟用契約案（留 Ed 決）。
- 任何公網流量測試。

## 5. 給專家的審查清單（逐項請表態）

1. Q1 方案 A/B 之擇；若 A，CDP `Fetch` 同步攔截與併發的已知坑？
2. A1 配對表 TTL∕上限∕overflow 處置語意。
3. A2 deny 後瀏覽器重試抑制的驗證方法是否夠（fixture hits＝0）。
4. A3 「只記不擋」是否縮窄為 untagged-only。
5. B-1 systemd unit 參數（Restart 政策∕nice∕MemoryMax 該不該設）。
6. §13.3 覆蓋宣稱措辭在接線後是否需再收緊（WebRTC∕QUIC 旁路在 sidecar 語境下的處置：
   提議 launch 參數直接禁 WebRTC，QUIC 由 proxy 只allow TCP 自然擋死——請確認）。

— H（本計畫經 Ed 轉出；逐條回覆後我方依裁決開工）
