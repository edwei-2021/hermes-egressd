# 房地產域分層重建｜總計畫規格 v1.0（2026-12-14）

> 定案依據：Ed 12-14 決策鏈——通通重建不要覆蓋／四層基礎設施中性沉底（L4/L5 中性就放 L2/L3）／開發 repo 一律 public。
> 需求基線：`requirements/00–12` 十三份（本檔把它們組成系統）。本檔送專家審查版，Ed 說「准」才動工。

---

## 1. 原則（不變式，違反任何一條即退回）

1. **通通重建，不要覆蓋**：每個 repo 新建；舊 repo 全部 `frozen-20261214` tag，零 PR 零 push。
2. **編號＝通用性**：中性層沉底。L0～L3 是公共財（任何域可用），L4～L6 是房地產域。
3. **中性判準**：介面簽名拿掉房地產名詞仍成立 → 中性層；不成立 → 域層。域名詞只准出現在 L5 口徑層與任務設定。
4. **換軌＝開關，絕不雙軌**：新舊軌不得同時打同一站（591 同站併發是封鎖根因）。
5. **資料不是 repo**：池／DB 留 `/mnt/d/h-data`；舊 DB 唯讀保留；任何層不得提供「直接刪除」API。
6. **repo public**：嚴禁提交密鑰與個資；政策檔只寫環境變數**名稱**。
7. **PR 守則跨 repo 適算**：任何時刻未合併 PR 不得達 2。
8. **每個階段都有 rollback 節點**：git tag＋換軌開關表＋排程登記表（原時程逐支可還原）。

---

## 2. 分層與 repo 對應

| 層 | 名稱 | 中性 | Repo |
|---|---|---|---|
| L0 | 出口層（egressd＋唯一被認可抓取客戶端） | ✔ | `hermes-egressd`（新建，public） |
| L1 | 資料基礎設施（池註冊/新鮮度/變更歷史/出處/遷移） | ✔ | `hermes-datacore`（新建，public） |
| L2 | 排程框架（註冊/讓路/冷卻狀態機/watchdog 引擎） | ✔ | `hermes-opscore`（新建，public） |
| L3 | 交付框架（路由/格式/投遞） | ✔ | `hermes-opscore/delivery`（同 repo） |
| L4 | 抓取鏈（591／信義／法院站／Open Data） | ✘ 域 | `hermes-realestate-core`（新建，public） |
| L5 | 口徑層（schema、分類詞彙、比對器、錨定器） | ✘ 域 | 同 repo |
| L6 | 任務實例（5A、1122A…＝一份 YAML） | ✘ 域 | 同 repo |

域 repo 以 **tag 鎖版**依賴三個平台 repo（`platform_lock.yaml`），升級走 PR。

---

## 3. 層間互動介面與機制（本計畫核心）

### 3.0 全域機制（貫穿所有層）
- **trace_id**：一次任務執行生成一組 id，貫穿「排程起跑 → L0 每張許可證 → L1 每筆入庫 → L3 每則訊息」。任何一筆交付可回溯到它用了哪些請求、哪些資料版本。
- **錯誤分類正典**（各層只准抛這四類，上游據此決策）：
  `RETRY_AFTER`（站方限流，附 retry_after）／`BLOCKED`（熔斷中）／`DENY_POLICY`（政策不允許）／`DATA_MISMATCH`（schema 驗證失敗）。
- **契約測試**：每個層界在域 repo `tests/contracts/` 有測試，用**假的下層**（fixture）驗介面相與錯誤語意；平台 repo 升級若弄壞介面，契約測試先紅。
- **殭屍執行防呆**（12-14 教訓）：關鍵寫入一律「寫入→讀回比對」雙痕跡；排程狀態用兩段式 journal（start/end 都落盤）。

### 3.1 L0 出口層（hermes-egressd）
**介面正典以 repo 內 `docs/SPEC.md` §4（RPC）∕§9（客戶端）為準**（審查裁決對帳#1），本節只留摘要。控制面（不碰流量位元組，UDS JSON-RPC，雙 socket 分權）：
```
acquire(bucket, op, timeout_s, trace_id) -> Permit | Deny
    Permit { permit_id, lease_expire_in_s, waited_s, probe }  # 租約到期未歸證 → lease_expired 違規
    Deny   { reason, retry_after_s }                          # RETRY_AFTER｜BLOCKED｜BUDGET；null＝等人工
complete(permit_id, {http_status, latency_ms, bytes} | {error})  # 異常路徑也必須歸證；client 內部保证
state(bucket?) · domains() · health{interface_version:"l0.1",...}
管理面(0600)：breaker_reset(bucket, reason) · policy_get() · shutdown()
```
**被認可客戶端**（上層唯一准用抓取入口，`egressd_client.py`）：
- `EgressClient.get/post/request(...)`：requests 相容簽名；**逐跳領證**（重定向每跳重新定桶領證，未註冊主機零位元組外出，見 SPEC §9）。
- Playwright 接線：走 SPEC §13 瀏覽器 sidecar 契約（loopback proxy＋session tag，實作隨 P5）。
**政策檔** `policy/buckets.yaml`（速度參數唯一來源，禁止散落；欄位∕邊界正典見 SPEC §5）：
```yaml
buckets:
  "591":   { rate_per_min: 6, burst: 2, daily: 8000, protected: true,
             breaker: { base_s: 21600, max_s: 172800, jitter: 0.2 } }
  sinyi:   { rate_per_min: 10, daily: 20000 }
domains:                       # 域名冊：host 完全符合 或 *.母域名 最長後綴
  "*.591.com.tw": "591"
```
`protected: true` → 熔斷期間 **fail-closed**（retry_after_s 一律 null，等人工 reset）。未在册主機預設拒發。
**對上承諾**：同桶全域排隊＝全系統一個出入口；**對上要求**：所有抓取必須經被認可客戶端（程式審查守則＋稽核線比對）。

### 3.2 L1 資料基礎設施（hermes-datacore）
```
pool_register(name, source_url, freshness_max_days, rescan_rule, schema_validator)   # 註冊表=機器可讀
ingest(pool, records:[{key, payload, source_url, fetched_at, lat?, lng?}], trace_id)
    -> {inserted, updated, unchanged, marked_gone}
    # 自然鍵 upsert；變更必留 append-only revision（欄位級 diff）；一輪未見 ≠ 刪除，只標 gone_at（N 輪閘）
freshness(pool) -> {status: FRESH|STALE|UNKNOWN, as_of}     # STALE：可讀但任務必須先重掃或在輸出標註（Ed 11-14）
query: SQL＋視圖約定（每 pool 提供 v_<pool>）；重寫期間唯讀查詢必帶 busy_timeout（12-11 教訓）
migrate(pool, migrations_dir)                                # 遞增 SQL＋schema_version
```
**無 delete API**。硬刪除＝人工核准流程（寫 `deletion_log`，池刪除一律先問 Ed——11-04 政策程式化）。
**介面中性含義**：payload 是 JSON＋域層註冊的 validator；「hid_area 是權狀坪正典」這種話在 L5 的 validator 裡，不在 datacore。
單寫者策略：每 pool 一個 writer lease；崩潰自動釋放。

### 3.3 L2 排程框架（hermes-opscore/scheduler）
```
task_register(name, cron, priority, bucket_tags[], entrypoint, config)   # 註冊表→產生/暫停 Hermes cron（不取代 cron）
task_pause(name, restore_note)                                           # 暫停必記原時程＝可逐支還原
run_slot(name, priority) -> Slot | Yielded        # 讓路：互動 > 新請求 > 排程；讓路點＝檢查點，非硬砍
FSM: IDLE→RUNNING→DONE|FAILED|CRASHED→COOLDOWN(until)→IDLE
watchdog_watch(name, snapshot_fn->dict, diff_fn->events[], emitter)      # 只發差異事件，不知道什麼是房子
```
- **狀態機完整**（Ed 12-09 要求）：start/end 兩段 journal；心跳消失由守門標 CRASHED 並補 end（崩潰路徑也收尾）。
- **冷卻**：L0 `state()` 顯示桶熔斷 → 桶上任務自動 COOLDOWN，不排空轉。
- 停機正典：全停＝把 registry 全部 `task_pause`，一支不刪。

### 3.4 L3 交付框架（hermes-opscore/delivery）
```
Message { task_id, permanent_ids[], intent: info|alert|report|question,
          text（純文字預設，禁表格）, attachments[], target_hint }
deliver(Message) -> receipt {sent_to, platform_msg_id}     # 失敗入重試佇列＋告警
routing.yaml（版本化、單點定義）: targets[{chat_id, platform, allowed_tasks[], whitelist[]}]
```
- **路由參數不准出现在任何任務碼與腳本預設值**（tgwrap 預設群 ID 兩度翻覆的教訓，結構性根治）。
- 渲染器可換不換口徑：plain／pdf（Ed 版式正典＝逐筆換行）；附件策略按平台能力（TG `MEDIA:`、LINE 無附件→檔走 TG＋文字通知）。
- 合規閘：收件者不在白名單 → 拒送並記錄，不靜默改送。

### 3.5 L4 抓取鏈（hermes-realestate-core/fetch）
```
class SiteModule:  name; bucket_tag
    seeds() -> [Seed]                          # 種子型沿用舊語意：bff591:// spa591:// sinyi:// auction://
    fetch(seed, client, trace_id) -> [Snapshot]      # client 只能是 L0 被認可客戶端
    parse(snapshot) -> [Record]                      # Record 必過 L5 validator 才可 ingest
```
雙源規則（Ed 11-19）落在任務設定：`fetch: [m591, msinyi]` 兩個模組、共用 L5 口徑。抓取鏈**不开任何 socket、不碰 SQL**。

### 3.6 L5 口徑層（hermes-realestate-core/calibers）
- **validator**：`listing_v1`（必填 hid_area、永久掛牌代碼格式＝591 完整代碼）、`land_v1`、`park_v1`…，註冊給 L1。
- **taxonomy.yaml**：受控詞彙（房屋{電梯大樓|華廈|公寓|透天}／套房／土地{建地|農林漁畜…}／車位）× 管道{銷售開價|出租|法拍底價|實價成交}＋**各站映射表**＋**覆核規則**（建物形態欄不可採信→樓層＋格局反推；14 件透天 6 件誤標教訓）。
- **共用口徑元件**：同件判定器（座標錨＋屬性閘＋dHash≤6）、比率分母器（2km 同型、行政區中位禁用）、三源定錨器（OSM addr＋實價 geocode＋掛牌 pin，兩源差>100m 停）。每個元件＝規格檔＋測試案例，可溯源到需求檔與 Ed 定案日期。

### 3.7 L6 任務實例（hermes-realestate-core/tasks）
一任務一 YAML，只做組裝：
```yaml
task: 1122A
fetch: [sinyi_detail]        # L4 模組
calibers: [same_item_v2, geo_anchor]   # L5
watch: { snapshot: listing_price+status, diff: [price_delta>2%, delisted], cooldown: 24h }  # L2 引擎
deliver: { intent: alert, target: tg-realestate }        # L3
schedule: { cron: "20 9,21 * * *", priority: schedule }  # L2
buckets: [sinyi]             # L0 預算歸屬
```
任務層禁直接 import L0/L1 套件——只能經 L2/L4/L5 元件（CI 用 import lint 擋）。

### 3.8 平台依賴與換軌
- `platform_lock.yaml { egressd: v0.x, datacore: v0.x, opscore: v0.x }`；升版走 PR＋契約測試綠。
- `switch.yaml`（每任務）：`track: old|new`。換軌流程＝停舊軌該任務 → 新軌跑同快照比對 → 翻開關。同站永遠單軌。

---

## 4. GitHub repo 檔案結構

```
hermes-egressd/                     # L0，public
├── README.md                       # 領證式設計 30 行版＋快速開始
├── docs/                           # v2/v3 WORKPLAN 定案【複製副本】＋ADR（含 ANOMALY 教訓）
├── egressd/                        # daemon：uds_server / buckets / leases / breaker / auditlog
├── client/                         # egress_requests.py、playwright_tagger.py（唯一被認可客戶端）
├── policy/buckets.yaml             # 桶政策正典（無域名詞）
├── tests/{unit,contracts}/         # contracts/ = 對上層承諾的固定測試
└── tags: v0.1…（core 以 tag 引用）

hermes-datacore/                    # L1，public
├── datacore/                       # registry / ingest / revisions / freshness / migrate / tombstone / writer_lease
├── schemas/envelope.json           # 通用記錄殼
├── tests/{unit,contracts}/
└── docs/ADR-001-no-delete.md       # 刪除＝人工核准的政策化

hermes-opscore/                     # L2+L3，public
├── scheduler/                      # task_registry(→Hermes cron) / run_slot(讓路) / fsm+journal / watchdog / cooldown
├── delivery/                       # message / router(routing.yaml) / renderers(plain,pdf) / sender / compliance_gate
├── routing.example.yaml
├── tests/{unit,contracts}/
└── docs/ADR-001-sits-on-cron-send.md

hermes-realestate-core/             # L4+L5+L6，public（密鑰與個資零容忍）
├── specs/                          # ← requirements/00–12 批注定稿版原樣進版控
├── fetch/                          # m591.py msinyi.py mauction.py mopendata.py seeds.yaml
├── calibers/                       # validators.py taxonomy.yaml same_item.py ratio.py geo_anchor.py
├── tasks/                          # 5A.yaml 1122A.yaml 1114D.yaml t2_*.yaml 1108_*.yaml 1127A.yaml …
├── migration/                      # 舊 houses.db→新 datacore（單向、舊庫唯讀）
├── platform_lock.yaml
├── switch.yaml                     # 每任務新/舊軌開關
└── tests/contracts/                # 對三個平台的契約測試＋口徑回歸案例

hermes-legacy-freeze/               # 凍結快照（public 與否見附註）：散落腳本全量＋cron 對照表
hermes-housedb/  hermes-egress-gate/  # frozen-20261214 tag，零動靜
```
對應規則：需求檔→`specs/`；口徑→`calibers/`（每檔註明出處需求檔與 Ed 日期）；看門狗族→同一 L2 引擎＋各自 `tasks/*.yaml`；「對新系統的要求」章節＝各層驗收測試清單來源。
附註：legacy-freeze 內含 cron 路徑與腳本，若含個資痕跡（群 ID 等）由 Ed 決定 public 或先脫敏。

---

## 5. 開發計畫（階段與閘門；每階段出口＝tag）

| 階段 | 內容 | 出口閘門（驗收） | rollback |
|---|---|---|---|
| P0 凍結 | 停 11 支 ACTIVE cron（pause＋登記原時程）；housedb 回填收尾；兩舊 repo 上 frozen tag；legacy freeze 快照＋cron 對照表 | 全房地產 cron 無一 RUNNING；快照讀回比對 ✓ | 逐支 unfreeze 回舊軌 |
| P1 骨架 | 4 個 public repo 建立＋目錄骨架＋契約測試 harness＋CI（本地 pytest 腳本） | 四 repo 可 pip install -e 且空測試綠 | 刪 repo（零資產期） |
| P2 L0 | egressd MVP：HTTP 核心（acquire/complete/桶/熔斷/政策檔）＋被認可 requests；**只在本地 fixture server 驗，不打真站** | 契約測試全綠；429 fixture 觸發熔斷且 fail-closed；崩潰 lease 過期自動收尾 → tag v0.1 | repo 凍結棄用 |
| P3 L1 | registry/ingest/revision/freshness/migrate；舊 houses.db→新庫遷移腳本（單向） | 遷移後計數與舊庫逐池對平；revision 可重放；無 delete 路徑 → tag v0.1 | 新庫作廢，舊庫原樣 |
| P4 L2/L3 | task registry→cron 生成、讓路、FSM 崩潰收尾、watchdog 引擎、交付路由；**路由單點定義**驗證 | 故意 kill -9 → FSM 標 CRASHED 且 end journal 補齊；routing 改一檔全站生效 → tag v0.1 | 同上 |
| P5 L4 | 三站模組接 egressd＋datacore；雙源任務跑通（離線快照重放＋一次受控線上試跑） | 離線重放結果與舊管線同日快照人工 diff ≤ 已知差異清單；線上試跑零 429 → tag | 模組停用 |
| P6 L5 | taxonomy＋三大口徑元件＋validators；拿需求檔的验收案例做測試集 | 誤標覆核、比率分母、三源定錨全部案例過（含 11-21 合江街偏移反例） → tag | — |
| P7 L6 遷移 | 任務分批換軌：第一批唯讀查詢（1114D）→第二批掃描（1127A、任務3）→第三批複合（1108 族、1122A、5A、任務2） | 每批：新軌觀察 ≥3 天零假報＋交付送達覆核，才翻 switch.yaml | 單任務 switch 翻回 old |
| P8 複歸 | 全量對照日：新舊軌**串行**跑同一快照，逐任務 diff 報告給 Ed | Ed 簽收 → 全部 switch=new | 逐任務回退 |
| P9 收尾 | 舊軌 cron 保持 paused（不刪）；本檔更新為 as-built；skill 更新 | — | — |

時間量級（粗估，P2 起每階段都要 Ed 審查出口）：P0–P1 一日；P2 與 P3 各 2–4 日；P4 2–3 日；P5–P6 各 3–5 日；P7 依批次觀察期 ≥2 週；P8–P9 數日。

---

## 6. 執行步驟（P0 開工 checklist，Ed 說「准」後照跑）

1. `date` 確認日期；宣告凍結開始（TG Home）。
2. 掃 `~/.hermes/{,profiles/*/}cron/jobs.json` → 逐支 pause＋寫 `freeze/cron-registry-20261214.json`（id/名稱/原時程/腳本路徑/profile）。
3. housedb 回填 worker：等目前批次收尾（不 mid-page 硬砍），記錄最終計數＝凍結基線。
4. `gh repo edit` 凍結：housedb、egress-gate → 打 `frozen-20261214` tag；README 頂端加「FROZEN 2026-12-14，復用見 legacy-freeze」。
5. legacy freeze：散落腳本（`~/.hermes/scripts`、profiles/*/scripts、Task3/Task5/Task1127A 管線腳本）全量 commit 進 `hermes-legacy-freeze`＋cron 對照表；讀回比對（幽靈執行防呆）。
6. 建 4 個 public repo（含本結構骨架）；需求檔定稿版進 `specs/`。
7. 依 P2→P8 逐階段執行；**任何時刻未合併 PR <2**；每階段出口在 TG Home 發進度＋tag 號。
8. 全程紅線：不刪任何資料；不碰非房地產域排程（crypto/invest/sysops）；舊軌新軌不同時打同一站。

---

## 7. 風險與未決

- **egressd 範圍控制**：本期只做 HTTP 核心＋playwright 標籤記帳；瀏覽器深整合（UA/排程）與 mitm 全部二期。範圍膨脹是 v3 的头號風險（已裁）。
- **實價登錄四表與 taxonomy** 的欄位級規格屬 P6 產出（本檔只定介面）。
- **公時代價**：抓取方法公開＝站方可見；合規灰部由 Ed 拍板（已確認公開政策）。
- **WSL 依賴**：egressd 以 systemd user service 跑（已實測 `Linger=yes` ✓）；重開機自啟要列進 P2 驗收。
- **未決（等 Ed）**：① 13 份需求檔逐份批注；② legacy-freeze repo 可見度；③ 第 14 份「分類與詞彙表」是否立檔（本檔暫以 3.6 節承接）。
