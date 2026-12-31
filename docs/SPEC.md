# L0 出口層規格 — hermes-egressd

版本：v0.4（2026-12-16；狀態更新 2026-12-17）｜實作對應：`egressd/` 0.1.0（代碼基線 `be94c23`；**H1-05 全域閘契約已發布（§6.7）、實作完成**——驗收見 `docs/reviews/2026-12-17-h1-05-final-green.md`、進度板 `docs/IMPLEMENT-h1-05.md`）｜測試：`tests/`（repo 全量綠；`interface_version`=`l0.2` 已生效）
> v0.4＝H1-05（全域出口閘＋DRR 公平仲裁）：採納外部整合提案為契約正典（`docs/reviews/2026-12-16-h1-05-consolidated-external-proposal.md`＋採納紀錄），新增 §6.7、§4.9、政策 `egress_gate`/`server` 段、退出碼 4、客戶端 `EgressAcquireUncertain`。設計与審查脈絡：`docs/DESIGN-global-gate.md` v5。
> v0.2 為外部審查修訂輪：H0-01（過期探測隔離 probe_stale）、H0-03（逐跳領證、bucket 綁定域名冊、domains 唯讀方法）、H1-01（政策驗證邊界對齊）、H1-02（到頂 give_up、protected 一律 null）、H1-03（資料面/管理面雙 socket 分權）、H1-04（歸證失敗不靜默）。回滾點：tag `pre-review-fixes`。
> v0.3 補上 H0-02（Ed 准，A 案）：治理狀態持久化——日誌＋快照、單寫鎖、fail-closed（§6.6）。設計依據：`docs/DESIGN-state-persistence.md`。
> 2026-12-15：外部合規包 `hermes-l0-conformance`（倉庫外獨立 12 案：整形模型、in-process 佇列、真實 socket RPC）**全綠**；其併發案打出 listen backlog 缺陷——`request_queue_size` 5→128（commit `64a1dbc`），本倉庫以 `test_concurrent_connect_backlog` 釘死。

> 本檔是 L0 的**介面正典**。上層（L4 抓取鏈、L5 口徑、L6 任務）只准透過本檔定義的
> 介面與本層互動；實作細節可換，介面不可繞。審查者請以本檔為準逐條核對程式碼。

---

## 0. Repo 位置與對應

| 項目 | 值 |
|------|-----|
| 本機工作樹（現在就在這裡） | `~/Rebuild202612/hermes-egressd/` |
| 遠端 repo（已上線） | **https://github.com/edwei-2021/hermes-egressd**（public，main＝`feb1703`） |
| 上層對應計畫 | 本 repo 根 `REBUILD-PLAN.md` §4「GitHub 檔案結構」：本 repo 即其中 `hermes-egressd/` 一棵；13 份需求檔與口徑屬後續 repo，尚未公開（兩份含聊天室 ID，待脫敏） |

目錄結構（repo 根）：

```
egressd/                 daemon 套件
  policy.py              政策載入＋嚴格驗證（DEFAULT_BREAKER 正典）
  core.py                Governor：令牌桶/併發槽/每日預算/熔斷/許可證生命週期
  audit.py               JSONL 稽核（逐行 flush）
  server.py              UDS JSON-RPC＋方法白名單
  __main__.py            CLI（§10）
egressd_client.py        被認可客戶端（上層唯一准用抓取入口）
tests/
  conftest.py            假政策＋daemon 子程序控制器＋127.0.0.1 假站
  test_rpc_protocol.py   協定與參數校驗（每參數合法+非法路徑）
  test_rate_limits.py    令牌桶/併發槽/租約/每日預算
  test_breaker.py        熔斷全狀態機
  test_policy_reload.py  熱重載＋啟動閘門(exit 2)＋CLI
  test_client.py         客戶端端到端（deny 時站方 hits 不增）
  test_audit_coverage.py 12 種稽核事件全觸發
policy/buckets.example.yaml   政策樣板（速度參數唯一來源）
docs/SPEC.md             本檔：L0 介面正典
systemd/egressd.service  正式機部署單元
scripts/run_dev.sh       本地開發起 daemon
README.md                快速開始與紅線
REBUILD-PLAN.md          重建總計畫 v1.0（全層架構、層間介面正典 §3、P0~P9 開發計畫）
```

---

## 1. 定位與不變式

L0 是全域**對外請求的速率治理層**（egress governor）。它只回答兩個問題：

1. 「這個請求現在准不准發？」（發許可證 / 拒絕＋要等多久）
2. 「剛才那個結果要不要把這個站鎖起來？」（熔斷）

**六條不變式（系統性設計的地基，審查逐條驗）：**

| # | 不變式 | 結構性保證 |
|---|--------|-----------|
| I1 | 控制面不經手任何流量位元組 | Governor 只有 acquire/complete 兩個資料入口，無 HTTP 程式碼；真實請求由 `egressd_client.EgressClient` 執行 |
| I2 | 速度參數唯一來源是政策檔 | 上層程式碼裡不準出現 sleep/間隔常數；非法政策檔啟動即 exit 2，不靜默容錯 |
| I3 | 沒領證就發不出去 | 上層唯一准用的抓取入口是 `EgressClient`，其 request 流程強制「先領證→發真實請求→必歸證」 |
| I4 | 拒絕必回報，絕不靜默跳過 | deny 一律拋型別化例外（§7），呼叫端無法假裝沒發生 |
| I5 | 每個決定都留痕 | 每次 acquire/complete/熔斷/重載都寫一行 JSONL 稽核（§8） |
| I6 | 崩潰也要收尾 | 領證後沒歸證 → lease 過期自動釋放槽位＋計 violations（§6.3） |

**L0 元件邊界**：Governor 控制面是純 UDS RPC，既不代打 HTTP，也不處理回應內容；同 repo 的受管瀏覽器 sidecar 含經認證的 loopback proxy（§13）。HTTP client 的來源重試策略、頁面內容解析、來源業務語意與診斷證據的持久化歸上層實例。L0 可以在受管路徑中機械地暫時轉送通用 CDP 事件；這不賦予 L0 解析或保存特定應用資料的責任。L0 的 Network 稽核只記自身治理所需欄位，並非禁止上層在獨立實例保存必要的 body、origin headers 或 origin cookies。代理憑證與 Governor 密鑰仍只歸 L0。

**威脅模型（L0-3，12-18 外部覆核定稿——誠實聲明保證範圍）**：本系統為**單機單使用者**。L0 保證的對象是「誠實客戶端的錯誤與投機取巧」——防忘領證、防繞速率、防未在册主機（§9 嚴格域閘）。對抗面**不是**同 uid 的本機惡意進程：這種進程本來就能直連任何外部站，也能繞過 `EgressClient` 直接對資料面 socket 自行領證——任何 daemon 端檢查都擋不住它，把「擋得住」寫進文件就是虛假保證。因此分層是：客戶端 `_gate` 為**主保證**（唯一准用管道，未在册零位元組不發）；daemon 域檢查是**自報式防衛縱深**（抓錯誤、不抓攻擊）；UDS 權限（資料面 0660／管理面 0600）防的是**其他使用者**的誤存取，不是同使用者。

---

## 2. 架構

```
              進程 A (L4 掃描)          進程 B (cron 任務)
             ┌──────────────┐         ┌──────────────┐
             │ EgressClient │         │ EgressClient │   ← 上層唯一准用入口
             └──────┬───────┘         └──────┬───────┘
        ①acquire    │  UDS + newline-JSON    │
        ④complete   ▼─────────┬──────────────▼
                    ┌───────────────────┐
                    │  egressd daemon   │  server.py（方法白名單＋協定校驗）
                    │  ┌─────────────┐  │
                    │  │  Governor   │  │  core.py（桶治理＋熔斷＋許可證生命週期）
                    │  └──┬───────┬──┘  │
                    │ policy.py   audit.py │
                    └───┬──────────┬─────┘
              政策檔 YAML│          │ JSONL 稽核日誌
              （mtime熱重載）        │（逐行 flush，事後復盤唯一證據）
                                    ▼
      真實 HTTP 請求由 EgressClient 自己發 → 127.0.0.1 fixture / 正式站點
      （L0 本體全程不碰位元組）
```

元件對照：

| 檔案 | 職責 |
|------|------|
| `egressd/policy.py` | 政策檔載入＋**嚴格驗證**（未知鍵、非法數值一律拒絕）；`DEFAULT_BREAKER` 正典值 |
| `egressd/core.py` | `Governor`：令牌桶、併發槽、每日預算、熔斷狀態機、許可證生命週期、租約回收、熱重載 |
| `egressd/audit.py` | 一行一 JSON 的稽核日誌（逐行 flush、執行緒鎖） |
| `egressd/statestore.py` | **治理狀態持久化（H0-02，§6.6）**：只追加日誌＋原子快照＋單寫 flock；`NullStore`＝未啟用時行為同 v0.2 |
| `egressd/server.py` | Unix domain socket 伺服器；newline-delimited JSON-RPC；方法白名單 |
| `egressd/__main__.py` | CLI 啟動（§10）；非法政策 exit 2；狀態層拒絕開工 exit 3 |
| `egressd_client.py` | 被認可客戶端（§9）：強制領證→發→歸證；型別化例外 |

---

## 3. 通訊協定

* 傳輸：**Unix domain socket**，**兩條、分權限面（H1-03）**：
  * 資料面 `--socket`（daemon 建檔 `chmod 0660`）：`acquire`｜`complete`｜`state`｜`domains`｜`health`
  * 管理面 `--admin-socket`（預設 `<socket>.admin`，`chmod 0600`）：`breaker_reset`｜`shutdown`｜`policy_get`｜`health`｜`daily_override`
  * 在錯誤的面呼叫合法方法 → `DENY_POLICY/method_not_allowed`（拒絕≠執行，daemon 照常服務）。
* 幀式：**newline-delimited JSON**，一行一請求、一行一应答。長連線，一個連線可發多筆。
* 請求：`{"id": <any>, "method": "<白名單方法>", "params": { ... }}\n`
* 成功：`{"id": <同>, "result": { ... }}\n`
* 失敗：`{"id": <同>, "error": {"class": "...", "code": "...", "message": "..."}}\n`
* 協定層錯誤（不是業務拒絕）：非 JSON 行 → `DENY_POLICY/bad_json`；`params` 非映射 → `DENY_POLICY/bad_params`；白名單外方法 → `DENY_POLICY/unknown_method`；任何未預料內部異常 → `DENY_POLICY/internal`（**回錯＋stderr 留痕，絕不讓連線無聲死掉**）。

**方法白名單**：資料面 `acquire`｜`complete`｜`state`｜`domains`｜`health`；管理面 `breaker_reset`｜`policy_get`｜`health`｜`shutdown`｜`daily_override`。兩面皆無 → `unknown_method`。

---

## 4. 介面定義（逐方法、逐參數）

失敗語意等級：`RETRY_AFTER`＝等一下再問；`BLOCKED`＝短時間內問也一樣；
`DENY_POLICY`＝你用法錯了，修呼叫端；`DATA_MISMATCH`＝你給的資料對不上。

### 4.1 `acquire` — 領一張出口許可證

```
acquire(bucket: str, op: str|null = null, timeout_s: float = 0.0,
        trace_id: str|null = null)
  → result: {permit: {...}}  或  {deny: {...}}
```

| 參數 | 型別 | 必填 | 預設 | 說明 |
|------|------|------|------|------|
| `bucket` | str | 是 | — | 桶名，必須已在政策檔註冊 |
| `op` | str∕null | 否 | null | 操作名（如 `list-search`），只進稽核與 state，不影響治理決策 |
| `timeout_s` | num 0~3600 | 否 | 0.0 | 拿不到證時**在 daemon 內等待**的上限秒數；0＝立即拒。超過等待上限仍拿不到→回 deny，`waited_s` 記實際等待 |
| `trace_id` | str∕null | 否 | null | 貫穿追蹤碼（L2 排程→L6 任務→L0 竄連用），進所有稽核事件 |

permit 欄位：

| 欄位 | 說明 |
|------|------|
| `permit_id` | uuid hex；歸證憑證 |
| `bucket` / `op` / `trace_id` | 回顯 |
| `issued_at` | epoch 秒（發證當下，牆鐘） |
| `expires_at` | epoch 秒＝issued_at＋lease_s；超過未歸證視為崩潰 |
| `lease_s` | 本證租約（政策 `lease_s`，可被桶級或 CLI 覆寫） |
| `probe` | 布爾；`true`＝熔斷半開探測證（全桶同時只發一張） |

deny 欄位：

| 欄位 | 說明 |
|------|------|
| `reason` | `rate_exhausted` ∣ `no_slot` ∣ `breaker_open` ∣ `daily_budget` ∣（l0.2，§6.7）`global_rate_exhausted` ∣ `queued_ahead` ∣ `queue_full` ∣ `wait_timeout` ∣ `gate_disabled` ∣ `bucket_removed` ∣ `daemon_shutdown` |
| `retry_after_s` | 建議等待秒數；`null`＝不會自動開（protected 桶、或冷卻已到 `max_s` 頂 give_up），等人工 reset。**protected 桶從熔斷那一刻起一律 null**（H1-02） |
| `protected` | 布爾；此桶是否 fail-closed |
| `waited_s` | 本次已在 daemon 內實際等待的秒數 |

參數錯誤（一律 `DENY_POLICY/bad_params`，不發證不等待）：
`bucket` 非字串或未知桶（`DENY_POLICY/unknown_bucket`）、`op`/`trace_id` 非 str∕null、`timeout_s` 非數字∕布爾∕超出 0~3600。

失敗語意：`rate_exhausted`/`no_slot` → **RETRY_AFTER**；`breaker_open`/`daily_budget` → **BLOCKED**。

### 4.2 `complete` — 歸證（回報真實結果）

```
complete(permit_id: str, outcome: map|null = null, error: str|null = null)
  → result: {ok: true, late: bool, duplicate?: true}
```

| 參數 | 型別 | 必填 | 說明 |
|------|------|------|------|
| `permit_id` | str | 是 | acquire 發的憑證 |
| `outcome` | map | 二擇一 | `http_status`(int，必填欄)＋選填 `latency_ms`(num)、`bytes`(int) |
| `error` | str | 二擇一 | 請求沒拿到 HTTP 響應時的異常名（連線重置、逾時等）；與 outcome 至少給一個 |

行為定義（熔斷判定的正典，審查逐條核對）：

* `http_status == 429` → 計一次限流事件；熔斷中且此證為探測證 → **升級重新熔斷**（level+1）。
* `http_status >= 500` → 計錯誤；探測證 → **收熔斷**（5xx 不是限流，不能用來證明恢復也不能用來續熔）。
* 其餘 2xx/3xx/4xx → 正常；探測證 → **收熔斷**（站還在、沒鎖我們）。
* `error` 非空 → 計錯誤；探測證 → 收熔斷（連不上無法證明還被限流）。
* **重複歸證**（同一 `permit_id` 第二次）→ `{ok, late: true, duplicate: true}`，**不重複扣併發槽、不重複計熔斷**（結構性防呆：崩潰被租約回收後遲到的歸證不能造成二次傷害）。
* **過期世代的探測結果**（探測證已被租約回收、熔斷已由更新探測重開）→ `{ok, late, probe_stale: true}`：只計 counters＋發 `probe_stale` 稽核，**絕不动當前熔斷**（H0-01；遲到的 200 不能誤關新一代熔斷）。
* 過期後才歸證（permit 已被租約回收）→ `late: true`，熔斷效果仍計一次。
* `permit_id` 從未存在 → `DATA_MISMATCH/unknown_permit`。
* `outcome` 非映射∕缺 `http_status`∕`http_status` 非整數∕`error` 非字串∕兩者皆省 → `DATA_MISMATCH/bad_params`（這是資料對不上，不是用法錯，故級別為 DATA_MISMATCH）。

### 4.3 `state` — 讀治理即時狀態（唯讀）

```
state(bucket: str|null = null)
  → result: {桶名: {...}}  或單桶 {...}
```

每桶欄位：`policy`（生效政策鏡像）、`breaker{open, level, open_until_in_s, protected, probe_outstanding, give_up}`、`daily{used, limit, date}`、`concurrency{in_use, limit}`、`tokens`、`violations`、`counters{acquired, denied, throttle, completed, errors}`、`outstanding`（在途 permit_id 清單）。未知桶 → `DENY_POLICY/unknown_bucket`。

### 4.4 `breaker_reset` — 人工解除熔斷（唯一解 protected 的途徑）

```
breaker_reset(bucket: str, reason: str)   → {ok: true, was: {level, open_until}}
```

`reason` 必填非空（人工核准留痕）；缺∕空字串 → `bad_params`。熔斷本来就關 → 照常回 ok（冪等）。未知桶 → `unknown_bucket`。

### 4.5 `policy_get` — 讀目前生效政策

`policy_get()` → `{version, path, hash, policy}`；`hash` ＝政策內容 SHA256 前 8 碼，呼叫端用它確認自己看到的與 daemon 生效的是同一份。此呼叫會觸發 mtime 熱重載檢查。

### 4.6 `health` — 存活探针

`health()` → `{status: "ok", version, interface_version, api_version?, uptime_s, buckets: [桶名...], policy_hash, gate?}`。`interface_version`（`l0.1`→H1-05 生效時 `l0.2`）是上層該認的版號：介面升級採「只加不改不刪」，上層啟動時核對它。l0.2 起另附 `api_version: "l0.2"` 別名欄與 `gate: {enabled, epoch, journal_ok}` 摘要（§6.7）。

### 4.7 `shutdown` — 優序停機

`shutdown()` → `{ok: true}`；先寫 `shutdown` 稽核事件、停租約回收執行緒，再退出進程。**只准管理腳本用，禁止上層任務呼叫。**（僅管理面 socket 可達，H1-03）

### 4.8 `domains` — 讀域名冊（資料面唯讀，H0-03）

`domains()` → `{domains: {模式: 桶名}}`。客戶端**每跳**用它推桶（不做客戶端快取，政策熱重載即時生效）。只回域名冊，不含政策其他內容。

註：`breaker_reset`∕`policy_get`∕`shutdown`∕`daily_override` 只存在於**管理面 socket（0600）**；在資料面呼叫回 `DENY_POLICY/method_not_allowed`（H1-03）。`breaker_reset` 同時清除 protected 與 give_up 態。

`daily_override(bucket, extra_daily, until, reason)` — 人工放額（Ed 12-31：自家額度閘必能被人工覆寫，有風險只告知、不得擋）。語意：生效日額＝原生效日額（含被標降額）＋`extra_daily`；**只抬日額閘**，rate／容量／熔斷一律不動（熔斷要停手仍用 `breaker_reset` 的對偶權限）。約束：`0 < extra_daily ≤ daily`（政策額度上限，可推導）、`until`＝UTC ISO 帶時區（**到期 fail-closed**：判鐘不判計時器，過期自動失效、崩潰不殘閘）、`reason` 必填非空（審計）、`bucket`＝政策桶名（×出口拆對共用同一放額，同 `breaker_reset` 慣例）。同時僅一筆生效，再呼叫＝覆寫；`{disable: true}`＝收回。持久化 `<state_dir>/budget_override.json`（0600）跨重啟續存，開機讀檔發 `budget_override_loaded` 審計。非法輸入 → `POLICY_ERROR/override_invalid`（不動閘）。審計：`budget_override_set`∕`budget_override_removed`。

### 4.9 `gate_state` — 讀全域出口閘狀態（資料面唯讀，l0.2）

```
gate_state()   → result: §6.7.4 之固定欄位集（啟用∕停用同形）
```

唯讀：不得補水、不得改寫任何水位（可回 `observed_at_wall_s` 供呼叫端自行推算展示值）。未知方法行為同協定。客戶端輔助：`EgressClient.gate_state()`。

---

## 5. 政策檔格式（速度參數唯一來源）

`policy/buckets.example.yaml`：

```yaml
version: 1
lease_s: 120            # 全域許可證租約（可被桶級 lease_s 覆寫）
breaker:                # 全域熔斷預設值（DEFAULT_BREAKER 正典）
  window_s: 60          # 觀測窗：窗內累計 trip_count 次 429 即熔斷
  trip_count: 2
  base_s: 21600         # 首次熔斷冷卻 6 小時（Ed 12-13 定案）
  max_s: 172800         # 指數升級上限 48 小時；到頂＝放棄自動恢復，等人工 reset
  jitter: 0.2           # 冷卻加註 0~20%，防多任務同步重試風暴
buckets:
  591:
    rate_per_min: 6     # 令牌桶平均速率（次/分）
    burst: 2            # 桶深（瞬間可借用額度）
    concurrency: 1      # 同時在途請求上限
    daily: 3000         # 每日配額（當地午夜翻頁）；省略或 null＝不限
    protected: false    # true＝熔斷後永不自動半開，只能人工 breaker_reset
    breaker: {base_s: 43200}   # 可逐桶覆寫熔斷參數
    lease_s: 300        # 可逐桶覆寫租約
domains:                # 域名冊：客戶端由 URL 推桶的唯一依據
  www.591.com.tw: 591
```

驗證規則（`policy.py`，全部**拒絕制**，無一處靜默修正）：

* 頂層只准 `version, lease_s, breaker, buckets, domains`，未知鍵 → 拒絕。
* 桶欄位只准 `rate_per_min, burst, concurrency, daily, protected, breaker, lease_s`；熔斷欄只准 `window_s, trip_count, base_s, max_s, jitter`。
* 數值有上下界（`policy.py::_num`，H1-01 與本節完全對齊）：
  * `rate_per_min ∈ (0, 1e6]`、`window_s ∈ [0.1, 86400]`、`lease_s ∈ [0.5, 86400]`、`base_s ∈ [0.05, 7天]`、`max_s ∈ [0.05, 30天]`、`jitter ∈ [0,1)`（**上界 exclusive**）。
  * `burst`∕`concurrency`∕`trip_count`∕`daily` 需為**整數**（小數直接拒絕，不無聲截尾）。
  * `daily` 省略**或 null** ＝不限；给了就必須是合法整數。
  * `base_s ≤ max_s` 以**生效合併值**（全域預設＋桶級覆寫）驗證，不是只看桶內那幾行。
  * `protected` 需布林；布爾一律不充当數字。
* `domains` 的值必須指向已註冊桶；比對規則：主機名**完全符合**，或 `*.母域名` 萬用字元（最長後綴取勝），其餘一律視為未在册 → 拒發。
* **主機正規化正典（Ed 裁定 12-21 第二版：「中文域名要能入冊」；取代第一版裁 (b) 之「僅准登記 punycode 形＋後續硬拒非 ASCII 鍵」）**：域名冊的**登記端與比對端必經同一正規化函數** `host_to_ascii`（實作於 `egressd/policy.py`，客戶端∕daemon∕policy 載入單一共用，演算法不可能漂移）：去空白∕去尾點∕lower∕逐標籤 IDNA ToASCII 成 ACE（`xn--…`）。載入時：無法正規化或非法∕非正典 `xn--` 標籤的鍵＝`PolicyError`（拒載）；兩鍵正規化後碰撞＝`PolicyError`（同域雙形登記是靜默遮蔽的來源，fail-closed）。冊以正規化 ACE 鍵入冊∕顯示，人類可讀中文放檔內註解。比對端：無法正規化的 host＝未在册→拒發（保留第一版裁 (b) 的 fail-closed 語意）。受管瀏覽器流量 Chromium 上線前已轉 punycode，正規化對其為恒等，既有冊逐字不受影響。已知邊界：stdlib IDNA（IDNA2003∕nameprep）對極少數邊界標籤（如 `ß`）與 Chromium UTS-46 可能不同形，此類域入冊前須另行評估——非安全洞，屬待評估功能邊界。
* **啟動時**政策非法 → daemon **exit 2**（宁可不開，不帶病上崗）。
* **熱重載時**（mtime 變動）非法 → 拒絕換版、**保留舊政策繼續服務**、寫 `policy_reload_failed` 稽核。

## 6. 治理語意

### 6.1 令牌桶
`tokens` 以 `rate_per_min/60` 每秒連續回填、上限 `burst`。每張正常證扣 1 令牌；
令牌不足 → `rate_exhausted`，`retry_after_s` = 湊齊 1 令牌所需秒數。探測證**不扣令牌**（熔斷恢復優先於吞吐）。

### 6.2 併發槽
在途證數 < `concurrency`。已滿 → `no_slot`，`retry_after_s` = 最早到期的在途證剩餘秒數（下限 0.05）。

### 6.3 許可證生命週期
```
acquire ──permit──► 在途(active+1, daily+1) ──complete──► closed(留最近2000筆)
                        │ 超過 lease_s 未歸證
                        ▼
              reaper（每秒掃）：槽釋放、記 violations+1、
              稽核 lease_expired{settled:false}
              （之後若遲到 complete → late:true，熔斷仍計一次）
```
`violations` 累積在 state 可查——「領了不用」的程式會被看得見。

### 6.4 每日預算
`daily_used` 逹 `daily` → `daily_budget`，`retry_after_s` = 距午夜秒數；跨日自動翻頁（惰性 rollover）。

### 6.5 熔斷狀態機（正典）

```
CLOSED ──窗內 trip_count 次 429──► OPEN(level=1, 冷卻 base_s·2^0+jitter)
  ▲                                   │
  │ 探測成功(2xx/3xx/4xx/             ├─ 冷卻期內所有 acquire → breaker_open
  │  error/5xx)                        │  （protected：無條件擋到人工 reset，
  │                                   ▼     retry_after_s=null）
  └────────── HALF_OPEN ◄──冷卻到期且非 protected、非 give_up
               發 1 張探測證(probe=true)；其餘請求照樣擋(0.5s 一問)
               探測 429 → 回 OPEN(level+1)，冷卻 min(base·2^(level-1)·(1+jitter), max_s)
               jitter 加註後仍不得超過 max_s
               **到頂 give_up**：raw 冷卻 ≥ max_s 那一刻起停止一切自動探測，
               retry_after_s 一律 null，只准人工 breaker_reset（H1-02）
               探測證身分：全桶同時只認 active_probe_id 一張；被租約回收後
               遲到的探測結果走 probe_stale（只計數、不动熔斷，H0-01）
```

### 6.6 治理狀態持久化（H0-02；正典 `docs/DESIGN-state-persistence.md`）

**病根**：v0.2 的治理態全在記憶體——daemon 一死重啟即失憶，daily 歸零、熔斷歸零、
在途蒸發＝同一天配額可被無限重刷（風暴根因復活）。

**模型**：只追加日誌（journal，唯一真相）＋間歇快照（加速重啟）；重啟＝載快照＋重放
`seq >` 快照邊界的日誌事件（seq 過濾，杜絕雙計）。記憶體態只是日誌的快取。

| 事件 | 記錄時機 | 落盤強度（Ed 准，A 案） |
|------|----------|--------------------------|
| `a` 領證（含桶水位/租約到期 wall） | `acquire` 回包**之前** | write＋flush |
| `c` 歸證（duplicate/probe_stale 旁路也留痕） | `complete` 回包之前 | write＋flush |
| `d` 拒絕 · `t` 限流計數 | 回包之前 | write＋flush |
| `x` 租約回收（探測證帶 `pr`） | reaper 掃到時 | write＋flush |
| `k` 熔斷轉換（open/close/halfopen/reset） | 狀態轉換當下 | write＋flush＋**fsync**（生死事件零誤差） |

**邊界**：
* `seq` 單調＝防重放防雙計；`seq` 倒退 → 拒絕開工。
* 時間基底：runtime 用 monotonic，落盤一律換算 wall（重啟後 monotonic 歸零）。
* 壓實：日誌 >50,000 行或快照舊於 900s → 原子換檔（tmp→os.replace）＋截日誌。
* 優雅關機：落完整快照＋截日誌 → 重啟零重放。
* 單寫：state-dir 內 `daemon.lock` 排他 flock——第二個 daemon 拿不到鎖 → **exit 3**，
  絕不雙寫；鎖在程式退出自動釋放（OS 語意，崩潰無殘留）。
* **fail-closed**：快照破損／日誌**中間**非法 → `state_corrupt` 稽核＋**exit 3**
  （不猜、不覆寫、不擦除；人工介入）。唯一寬容：末行無換行（寫一半被 kill）→
  丟棄末行＋`journal_tail_dropped` 續啟。
* 目錄權限 0700；落盤內容僅計數/時間/permit id——零 URL 零個資。
* 未給 `--state-dir`（空字串）→ `NullStore`：行為與 v0.2 完全一致（向後相容）。

## 6.7 全域出口閘＋DRR 公平仲裁（H1-05；介面 `l0.2`）

> 契約全文正典＝`docs/reviews/2026-12-16-h1-05-consolidated-external-proposal.md`（外部整合提案，全案採納，採納紀錄同目錄）。本節是介面可見面的_normative 摘要_，兩者衝突以提案＋本節之交集為準並即刻修檔。設計決策脈絡：`docs/DESIGN-global-gate.md` v5。

### 6.7.1 範圍與安全不變式
* 全局閘只計**許可證**不計位元組；每張發出的證（含半開探測證）扣全局 1 令牌；普通證另扣桶令牌 1＋併發槽 1＋每日用量 1。探測證照舊跳過桶令牌、最多佔額外 1 槽。
* 六條不變式（提案 §1）：①證未落帳（含 epoch）不對外回傳；②每張落帳證全局恰扣一次，deny/逾時/取消/重複歸證/唯讀 RPC 永不扣、歸證不退；③同一生效 epoch 內任意長度 T 視窗至多 `burst + rate/60 × T` 張（容忍浮點比較誤差、絕不多一整張；reload 另起包絡）；④同桶 WAITING 嚴格 FIFO、逾時∕取消恰好離隊一次；連續有需求∕合格∕未逾時的桶獲加權服務；⑤待證請求∕已接受連線∕解析緩衝∕工作緒∕回應緩衝**各自有界**且各有指定結果；⑥**acquire 回包遺失＝領證結果未確定**，client 絕不把斷線當成「沒發證」的證據。

### 6.7.2 政策鍵與驗證（違規→exit 2；細節＝提案 §2）
* `egress_gate`（缺席∕null＝停用）：`rate_per_min`∕`burst` 必填（rate ≤600000、**burst 嚴格整數** 1–1000000、bool∕NaN∕∞ 拒）；`max_waiters_total` 1–488 預設 256、`max_waiters_per_bucket` 1–total 預設 32（皆嚴格 int）。**僅約束 WAITING 紀錄**。
* `server`（與閘啟用與否無關）：`max_workers`（啟用預設 280 且 ≥ total+24；停用預設 64）、`max_connections`（≥workers+1、預設 640∕128）、`line_read_timeout_s` 0.1–30 預設 5、`max_request_bytes` 1024–1048576 預設 65536、`max_response_bytes` 4096–8388608 預設 1048576。數值為**整個 daemon 跨兩個 socket 共用**。
* 桶鍵∕域名鍵**必須是字串**（裸 `591:` 整數鍵→exit 2）；`gate_weight` 嚴格 int 1–100 預設 1（停用也驗證）。
* **啟用閘時 `--state-dir ""` 非法（exit 2）**——持久化是閘的硬前提。熱重載改 `server.*` 容量或現有進程容量不足→回 `restart_required`、舊政策續跑。
* 起手值 `480/min, burst 240`＝**experimental**（首 60 秒包絡上限 720 張），只能經實測政策審查變更，禁止寫死在 client 延遲裡。

### 6.7.3 `acquire` 拒證分階段表（l0.2；第一命中即回，優先序＝提案 §3）
`驗證∕退役桶 → 熔斷 → 每日預算 → 有界 schedule pass（先服務在先輪次）→ 同桶 FIFO∕較老合格輪次 → 全局令牌 → 桶令牌 → 槽`

| reason | 條件 | retry_after_s | 客戶端類 |
|---|---|---|---|
| `queue_full` | 需排隊但 WAITING 容量已滿 | 0.5 | `EgressRetryAfter` |
| `queued_ahead` | pass 預算（單次 64 張∕512 拜訪）用盡仍有合格舊輪次∕水，或同桶 FIFO 在後 | 0.5 | `EgressRetryAfter` |
| `global_rate_exhausted` | 供完舊佇列後全局無水（含探測證無水：不佔探測名額） | 進位至補滿 1 令牌 | `EgressRetryAfter` |
| `wait_timeout` | 排隊者自己的 deadline 到 | 0.5（`waited_s`＝實際等待） | `EgressRetryAfter` |
| `gate_disabled`∕`daemon_shutdown` | 等待中被撤閘∕關機取消 | 0.5 | `EgressRetryAfter` |
| `bucket_removed` | 等待中所在桶被政策移除 | `null` | `EgressBlocked` |
| `server_overloaded`（**協定錯誤**非 deny） | 已解析請求配不到工作緒 | 0.5 | `EgressRetryAfter` |
| `state_unavailable`（協定錯誤） | 決策中寫帳失敗（進程接著 exit 3） | — | `EgressBlocked`∕傳輸層未確定 |
| 既有 `breaker_open`∕`daily_budget`∕`rate_exhausted`∕`no_slot` | 語意不動（`retry_after_s` 一律**進位**到 3 位小數，正值 ≥0.001） | | |

* `timeout_s>0`：以上任何制約擋下且有佇列容量→排隊；`timeout_s=0`：回第一適用即時理由。**期限與發證同輪被看到→期限贏**。排隊期間遇硬熔斷∕預算→即刻以該拒由離隊。
* 協定幀錯誤（首行逾時∕過長∕壞 JSON）→ `DENY_POLICY/bad_request|bad_json`（不可解析時 `id:null`）後關連線；回應過大→`DENY_POLICY/response_too_large`（能塞下精簡錯誤行時）後關連線。

### 6.7.4 `gate_state()` 固定欄位集（啟用∕停用同形）
啟用：`{enabled:true, epoch, rate_per_min, burst, tokens, denied, waiters_total, waiters{桶:數}, cursor_bucket, active_visit, journal_ok, observed_at_wall_s}`。
停用：`{enabled:false, epoch(最後落帳值，僅未啟用過=0，單調), rate_per_min:null, burst:null, tokens:null, denied(跨停用保留), waiters_total:0, waiters:{}, cursor_bucket:null, active_visit:null, journal_ok:true, observed_at_wall_s}`。

### 6.7.5 調度器契約（實作細則＝提案 §5∕§6；此處為行為正典）
* 整數量子 DRR：拜訪跨通知∕跨補水**持久**（`active_bucket`∕`remaining_quantum`）；`cursor`＝上一**完成**拜訪；量子在拜訪開始恰好加一次，冗餘通知不加量子。
* 本地不合格（桶令牌∕槽∕熔斷∕預算）→**丟棄**餘下量子、結束拜訪（v4「保留餘額」作廢）；公平宣稱僅適用於**持續本地合格**的桶。
* pass 有界：單次 ≤64 發證∕512 拜訪，用盡→釋放鎖、立刻排下一次 pass（不經計時事件）；全環零進歩→等**未來**狀態改變事件。逾時優先於發證。
* 喚醒：單一綁在治理鎖上的 `Condition`；生產者持鎖改狀態＋`notify_all`；計時只排「嚴格未來且會改變決策」的事件（全局補水僅當 <1 令牌且有輪次等它；槽滿走 complete∕租約；無可用事件＝無限等待）。全桶本地卡死∕全局滿水**不得**零延遲自旋。
* 等待者狀態機：`WAITING→GRANTED|TIMED_OUT|CANCELLED|DENIED` 單向、鎖內、恰一次終態∕回包∕稽核；deadline 最小堆含**全部** WAITING（非隊頭照時逾時、自 FIFO 原位移除）；斷線偵測可提前清但正確性承諾只有 deadline∕關機清理。

### 6.7.6 容量三層∕關機∕退出碼
* WAITING 紀錄≤§6.7.2；已接受連線 FD≤`max_connections`（含 idle∕半行解析，不佔工作緒）；工作緒≤`max_workers` 且**先解析方法才配置**（selector 預准入；到頂→`server_overloaded` 尽力送、送不到＝傳輸失敗）。
* 工作緒池劃分：acquire ≥`max_waiters_total+8`、complete 8、其餘資料∕管理方法 8；保留額未滿足前不得挪用。
* 優雅關機：停接受→全部 WAITING 以 `daemon_shutdown` 取消→**排空 ≤2 秒**→最終快照＋關閉 store；全成才算成功。排空逾時→關剩餘連線（呼叫端可能見**結果未確定**的傳輸錯誤）並以**非零退出碼 4** 離開（禁止 `os._exit(0)` 掩蓋失敗快照；4＝告警）。**部署停止紀律（12-17 外部審查修正）**：`__main__` 只接 `KeyboardInterrupt`、不接 SIGTERM，故 systemd **禁止**以裸 signal 停止——`ExecStop` 必須同步走管理面 `shutdown` RPC（`scripts/admin_shutdown.py`）等到行程真正退出，`TimeoutStopSec` 取排空 2 秒＋回應∕退出餘量；**`SuccessExitStatus` 不得含 2∕3**（2＝政策非法、3＝狀態層∕鎖失敗，皆非成功），改以 `RestartPreventExitStatus=2 3` 讓單元留在可見失敗態，4 的重啟∕告警政策另案定義。
* 退出碼總表：0 正常∕優退｜2 政策非法∕啟用閘無 state-dir｜3 狀態讀不懂∕鎖被佔∕帳寫失敗 fail-closed｜**4 排空逾時（新增）**。

### 6.7.7 持久化（提案 §8∕§9 全文為準）
* 政策 epoch 雜湊改**規範化 effective-policy JSON 的全 64 碼 SHA-256**（舊 8 碼前綴保留供相容）。
* 完整 GEP 記錄：`{s,t:"G",w,epoch,action,policy_sha256,effective_policy,gate:{rate,burst,post_tokens}}`——可重放的**狀態切換**，不只是指針；啟用冷啟動先落帳 GEP(epoch=1) 再開 socket。每張 gated EV_ACQ 帶 `epoch`＋發證後全局餘額，**整數定點∕≥12 位小數**精度（舊 6 位宣稱作廢）。
* **轉換意圖檔（intent）**：`寫入→fsync→rename→fsync 目錄` 後才 append GEP＋fsync，生效後清 intent。開機矩陣六態（提案 §8 表）；意圖檔與部分 GEP 不一致→**exit 3 拒服**（高頻末行截斷的舊丟棄規則僅在「無待決 intent」時適用）。
* 保守重啟：重放重建最後全局餘額→鉗到新 burst→補水基準改**啟動時刻**（停機期間∕牆鐘跳變不補水）。完整 GEP 必**套用**，-hash 比對不足。
* 桶身分＝`(name, generation)`：退役桶保留舊證∕closed 帳簿可一次結清（延遲歸證冪等；每代 closed 保留 24h∕2000 筆取先）、同名重加＝新世代、`complete(permit_id)` 走 permit→generation 索引；retired 世代 ≤1024。快照 `l0.2` 含全政策∕世代∕permit 索引；舊 `l0.1` 狀態以鎖內遷移器轉換（含未結清證的真實舊格式 fixture 測試）。回滾到舊二進位僅准「證全部結清＋測試過的反向轉換」。

### 6.7.8 客戶端（l0.2）
* 新拒由映射見 §6.7.3 表；協定錯誤新增 `server_overloaded→EgressRetryAfter`、`state_unavailable→EgressBlocked`。
* **新增例外 `EgressAcquireUncertain`**（結果未確定）：acquire 傳輸層失敗∕回包遺失→丟擲此類、**絕不自動重試 acquire**、**無證絕不發 HTTP**；顯式應用層重試＝允許但必須文件化「可能多扣一張∕一條租約」。H1 範圍內 acquire **無冪等鍵**。
* `complete` 依 permit_id 冪等，傳輸失敗可安全重試同 ID（Eviction 後 `unknown_permit` 屬正常，不會二次結清）。
* 部署順序：先全量換 `l0.2` client→舊政策不動下遷移 daemon 狀態→再啟用閘（experimental 速率）；回滾路徑＝**以新 epoch 停用閘**，非降版。

## 7. 型別化錯誤正典（上層只認這四類）

| class | code（reason） | 呼叫端應變 |
|-------|----------------|-----------|
| `RETRY_AFTER` | `rate_exhausted`, `no_slot`；（l0.2）`global_rate_exhausted`, `queued_ahead`, `queue_full`, `wait_timeout`, `gate_disabled`, `daemon_shutdown`, `server_overloaded`(協定) | 依 `retry_after_s` 退避重試；可改期排程 |
| `BLOCKED` | `breaker_open` | 本次任務擱置該站；彙報僅當熔斷**新開**時（由稽核判新舊） |
| `BLOCKED` | `daily_budget` | 該桶今日停手，改排明日 |
| `BLOCKED` | （l0.2）`bucket_removed`, `breaker_circuit_open`(協定), `state_unavailable`(協定) | 擱置等政策∕狀態修復；其他桶照跑 |
| `DENY_POLICY` | `unknown_bucket`, `bad_params`, `bad_json`, `no_bucket`, `no_bucket_map`, `unknown_method`, `internal`；（l0.2）`bad_bucket`, `bad_url`, `restart_required`, `response_too_large`, `bad_epoch` | **是程式錯**，修呼叫端；禁止 catch 後略過 |
| `DATA_MISMATCH` | `unknown_permit`, `bad_params`(complete 專用) | 檢查歸證邏輯；不可靜默 |

## 8. 稽核事件目錄（JSONL，每行含 ts/event）

`daemon_start` · `acquire_ok`(bucket, op, trace_id, permit_id, probe, waited_s) · `acquire_deny`(reason, retry_after_s, waited_s) · `complete`(http_status, error, late, latency_ms, bytes, duplicate?) · `probe_stale`(bucket, permit_id, http_status, error, late — 過期世代探測結果，H0-01) · `lease_expired`(settled:false) · `breaker_open`(level, cooldown_s, reason, give_up) · `breaker_half_open` · `breaker_close`(via: probe_ok∣probe_error∣probe_5xx∣manual_reset) · `breaker_reset`(reason, was) · `policy_reload`(hash) · `policy_reload_failed`(error) · `shutdown` · **狀態層（H0-02）**：`state_replay`(snapshot, lines) · `state_snapshot_written`(seq, journal_lines) · `journal_tail_dropped`(detail) · `second_instance_refused`(code, detail) · `state_corrupt`(code, detail) · `state_snapshot_failed`(code, detail)。**全域閘（l0.2，H1-05；事件名以提案 §10 為準）**：`gate_enabled`∕`gate_reloaded`∕`gate_disabled`∕`gate_restored`（epoch 轉換∕恢復）· gated `acquire_ok` 附 epoch∕post_tokens · `gate_waiter_cancelled`（含 reason；等待者每終態恰一筆稽核）· `gate_bucket_retired` · `gate_journal_failed` · `server_overloaded`（協定層計數亦入 `gate_state`∕`health` 曝露）。

**覆蓋測試**（`test_audit_coverage.py`）要求核心事件型別在一輪操作裡全部實際出現過——日誌有事件型別從未被觸發，代表那條路徑根本沒被測到。狀態層事件（`state_replay`、`journal_tail_dropped`、`second_instance_refused`、`state_corrupt`）屬崩潰／損毀路徑，由 `test_state_persistence.py` 各自實測觸發。

## 9. 被認可客戶端 `egressd_client.EgressClient`（上層唯一准用抓取入口）

```python
EgressClient(socket_path, default_trace_id=None, infer_bucket=True,
             session=None, rpc_timeout_s=30.0)
c.get(url, bucket=None, op=None, timeout_s=0.0, trace_id=None, **requests_kwargs)
c.post(...) 同
c.state(bucket=None); c.health(); c.infer_bucket(url); c.close()
```

* 流程強制：**嚴格域閘 `_gate`**（L0-1，12-18 外部覆核後取代舊「域名綁定驗證」；域名冊**每跳現讀、不快取**）：只要域名冊非空，host 必在冊且與桶相符——`infer_bucket=False` **不再能繞過域名冊**，它只表示「不代为推桶」（未給 `bucket` → `EgressPolicy/no_bucket`）。域名冊查驗失敗（daemon 失聯）＝域無法確認 → **fail-closed**：零位元組發出、掛 `EgressAcquireUncertain`（寧可不做，不可越界）。空域名冊＝政策無域限制（H1 一致性 fixtures 語意），明示 bucket 通行。通過後 `acquire`（**一律附目的地 `host`**）→ 拿到證才發真實請求 → 讀完整 response body → `complete`（成功記 http_status/latency_ms/bytes；擲例外時先以 `error` 歸證再原樣重擲）。**deny 時一個位元組都不會發出去**（測試以假站 hits 計數證明）。
* **重定向正典（H0-03）**：客戶端一律 `allow_redirects=False`，自己逐跳處理（上限 `MAX_REDIRECTS=5`，超額 → `EgressPolicy/too_many_redirects`）。每一跳都用**當下 URL** 重新查域名冊→定桶→領證→歸證，才准發下一跳；A→B 重定向＝A 消費一張證、B 再領一張證；重導到**未註冊主機時第二跳請求根本不會發出**（測試證明）。呼叫端傳 `allow_redirects` 會被剝除。
* **明示 `bucket` 不能繞過域名冊（H0-03；L0-1 起為雙層硬閘）**：客戶端——域名冊非空時，host 不在冊 → `EgressPolicy/no_bucket_map`；在册但桶不符 → `EgressPolicy/bucket_mismatch`，均不領證不發請求，**與 `infer_bucket` 設定無關**。daemon（防衛縱深）——`acquire` 凡附 `host`：不在冊 → `host_not_allowlisted`、桶不符 → `host_bucket_mismatch`、型別錯 → `bad_params`；未附 `host` 為內部 API 相容路徑（同 uid 本地進程本可繞道直連，硬拒只誤傷排程∕測試換不来安全——單機單使用者威脅模型，嚴格性由客戶端∕governor 層保證）。舊文「只有 `infer_bucket=False` 才允許任意桶」自 L0-1 起**作廢**：該設定僅在空域名冊政策下才可能拿到任意桶。
* **歸證失敗不靜默（H1-04）**：成功請求後的 `complete` RPC 失敗 → 拋 `EgressComplete`（`DENY_POLICY` 級，chain 原因）；例外路徑的歸證失敗仍以原網路例外為主、stderr 留痕。RPC 逾時取 `max(rpc_timeout_s, timeout_s+10)`——**RPC 不得比請求先逾時**。
* deny → 例外對照：`rate_exhausted`/`no_slot`→`EgressRetryAfter`、`breaker_open`→`EgressBlocked`、`daily_budget`→`EgressBudget`、協定∕政策→`EgressPolicy`。例外帶 `.class_/.code/.retry_after_s`。**l0.2 增補（§6.7.8）**：`global_rate_exhausted`/`queued_ahead`/`queue_full`/`wait_timeout`/`gate_disabled`/`daemon_shutdown`/`server_overloaded`→`EgressRetryAfter`、`bucket_removed`/`state_unavailable`→`EgressBlocked`；**acquire 傳輸層失敗∕回包遺失→`EgressAcquireUncertain`（第五類，僅客戶端側）——結果未確定，絕不自動重試 acquire、無證絕不發 HTTP**；`complete` 同 permit_id 可安全重試。
* 助手：`c.gate_state()`（l0.2，§4.9）；`c.health()` 於 l0.2 起帶 `api_version`∕`gate` 摘要。
* 不在域名冊的主機 → `EgressPolicy/no_bucket_map`（**預設拒發**；要放行就先把域名寫進政策檔——政策檔即白名單）。
* 429 的真實響應如實回 `requests.Response`（不抛錯）——鎖不鎖由 daemon 依歸證決定，客戶端不擅自重試。
* **`EgressAdminClient(socket_path)`（管理面 0600）**：`breaker_reset(bucket, reason)`∕`policy_get()`∕`health()`∕`shutdown()`∕`daily_override(bucket=None, extra_daily=None, until=None, reason=None, disable=False)`。治理資料（政策全文、人工解封、人工放額）只從這條線走。

## 10. 執行

```bash
# 啟動 daemon（資料面 0660；管理面預設 <socket>.admin 0600，可用 --admin-socket 另指定）
python -m egressd --socket /run/user/1000/egressd.sock \
    --policy policy/buckets.yaml [--audit ~/.hermes/logs/egressd_audit.jsonl] \
    [--admin-socket PATH] [--state-dir DIR] [--lease-s 120] [--seed 0]
#   非法政策檔 → exit 2（l0.2：啟用全域閘卻 `--state-dir ""` 亦非法）；
#   狀態層讀不懂或單寫鎖被佔 → exit 3（H0-02，§6.6）；
#   優雅關機排空逾時 → exit 4（l0.2，§6.7.6；4 觸發告警。2∕3 皆非成功——
#   systemd 用 RestartPreventExitStatus="2 3"，停止一律走 admin shutdown RPC）
#   --audit 省略時預設 <socket>.audit.jsonl；--state-dir 預設 <socket>.state.d，
#   傳空字串＝停用持久化（NullStore，行為同 v0.2）

# 跑測試（全部流量只打 127.0.0.1 本地假站，零碰外部網站）
python -m venv .venv && .venv/bin/pip install pyyaml requests pytest
.venv/bin/python -m pytest tests -q     # 92 passed
```

本機開發用 `scripts/run_dev.sh`（起 fixture 政策 daemon 於 `/tmp`）；正式機部署見 `systemd/egressd.service`。

## 11. 安全與合規邊界

* 測試一律 127.0.0.1 fixture server；**不用外部真實網站做開發測試、不做 TLS 攔截**（Ed 合規紅線）。
* repo 內嚴禁密鑰∕個資；政策檔若需引用 token 只寫**環境變數名稱**，daemon 不碰密鑰（密鑰留在握有它的抓取端）。
* socket 兩面分權（H1-03）：資料面 `0660`（同組服務可領證/歸證/讀狀態）、管理面 `0600`（只有操作者本人可人工解封/停機/讀政策全文）。單機單用戶模型，不做 token 鑑權。
* 狀態層（H0-02）：state-dir `0700`、單寫 flock（第二實例 exit 3）、讀不懂 fail-closed（exit 3）；落盤零 URL 零個資。
* 熔斷 fail-closed 到 48h 上限＝寧可停工等人工，不試探站方——這是政策不是 bug。

## 12. 測試覆蓋矩陣（介面×參數×路徑）

| 介面∕參數 | 合法路徑測試 | 非法∕邊界測試 |
|-----------|--------------|----------------|
| `health` | `test_health_fields` | —（無參數） |
| 協定：方法白名單 | 各方法測試 | `test_unknown_method` |
| 協定：幀式 | 全部 | `test_bad_json_line`, `test_params_not_mapping` |
| `acquire.bucket` | `test_acquire_ok_full_permit_fields` | `test_acquire_unknown_bucket`, `test_acquire_bucket_not_string` |
| `acquire.op` | 同上（顯式） | `test_acquire_op_optional`（省略照發）, bad 型別測試在參數校驗系列 |
| `acquire.timeout_s` | `test_rate_exhausted_and_wait_success`（等待成功）, `test_client_timeout_s_waits_for_slot` | `test_acquire_timeout_s_out_of_range`; 0 立即拒（`waited_s==0`） |
| `acquire.trace_id` | `test_client_default_trace_id`（預設＋覆寫）, `test_audit_lines...` | `test_acquire_trace_id_type`, `test_acquire_defaults_trace_id_none` |
| `complete.permit_id` | `test_complete_full_outcome` | `test_complete_unknown_permit`, `test_complete_missing_permit_id`, `test_complete_error_wrong_type`(permit 型別系列) |
| `complete.outcome.http_status` | 200 系列散見各測試; 429→`test_breaker_full_cycle`; 5xx→`test_probe_error_and_5xx_close_breaker` | `test_complete_outcome_missing_status`, `test_complete_outcome_status_type`, `test_complete_outcome_not_mapping` |
| `complete.outcome.latency_ms/bytes` | `test_complete_full_outcome`＋稽核核對（`test_client_get_explicit_params`） | —（選填，隨 outcome 測） |
| `complete.error` | `test_complete_error_param`, `test_client_connection_error_still_completes` | `test_complete_error_wrong_type` |
| `complete` 重複∕缺失 | `test_complete_duplicate_not_double_counted` | `test_complete_outcome_and_error_both_missing` |
| `state.bucket` | `test_state_all_buckets`, `test_state_single_bucket` | `test_state_unknown_bucket` |
| `breaker_reset.bucket/reason` | `test_breaker_reset_ok_when_closed`, `test_protected_fail_closed_needs_manual_reset` | `test_breaker_reset_requires_reason`, `test_breaker_reset_unknown_bucket` |
| `policy_get` | `test_policy_get_fields`（hash 一致性） | —（無參數） |
| `shutdown` | `test_every_audit_event_emitted`（事件收尾） | —（無參數） |
| `domains`（H0-03） | `test_data_socket_has_readonly_domains` | 同測試：管理面呼叫 → `method_not_allowed` |
| socket 分權（H1-03） | `test_admin_methods_work_on_admin_socket`, `test_shutdown_only_on_admin` | `test_socket_permission_bits`(0660/0600), `test_admin_methods_rejected_on_data_socket`, `test_truly_unknown_method_still_unknown_method` |
| 治理：令牌桶 | `test_rate_exhausted_and_wait_success`, `test_burst_allows_burst_param` | rate 0 界限（`burst` 用盡即 `rate_exhausted`） |
| 治理：併發槽∕租約 | `test_concurrency_no_slot_and_lease_expiry`（violation 計數） | `test_lease_override_flag`（CLI 覆寫生效） |
| 治理：每日預算 | `test_daily_budget_exhausted`（距午夜提示） | `test_daily_none_means_unlimited` |
| 治理：熔斷全狀態機 | `test_breaker_full_cycle`（OPEN→HALF→升級→CLOSED） | `test_breaker_escalation_caps_at_max_s`（**到頂 give_up，停探測等人工**）, `test_protected_fail_closed_needs_manual_reset`, `test_protected_retry_null_during_cooldown`（H1-02 冷卻期也 null）, `test_window_s_outside_window_no_trip`, `test_jitter_range_with_seed`（--seed 可重現）, `test_non_throttle_status_does_not_trip` |
| 熔斷：過期探測隔離（H0-01） | `test_stale_probe_200_keeps_newer_breaker_open`（＋反向序、人工 reset 情境，`test_breaker_stale_probe.py` 4 案） | 同檔：`probe_stale` 稽核必出現、熔斷級數不動 |
| 治理：計數器 | `test_state_counters_track_activity` | — |
| 狀態：崩潰重放（H0-02） | `test_kill9_preserves_daily_breaker_and_permits`（SIGKILL 後 daily/熔斷/在途證俱在、新請求仍被擋）, `test_clean_restart_zero_replay_daily_continuous`（優雅關機＝快照＋截日誌→零重放）, `test_snapshot_compaction_equivalence`（壓實前後逐欄位等價） | `test_second_instance_refused_exit3`（單寫鎖→exit 3）, `test_corrupt_journal_mid_exit3`（中損→exit 3＋state_corrupt）, `test_partial_tail_line_dropped`（末行截斷→丟棄續啟） |
| 併發連線容量（backlog） | `test_concurrent_connect_backlog`（24 個 client 同時 connect 全過；缺陷由外部合規包實測打出，預設 5 即 EAGAIN） | — |
| 全域閘（l0.2，H1-05） | **實作完成（12-17）**：G01–G12（9 檔 66 案）＋模型式偽隨機（雙種子×≥2000 動作）＋真實 socket 偽隨機（雙種子×240）＋確定性故障注入全綠，證據 `docs/reviews/2026-12-17-h1-05-final-green.md`；同日外部覆核 R1/R2/T1 全採納修復（`28a2b59`/`45f4ef7`/`38999cc`，處理紀錄 `docs/reviews/2026-12-17-review-response.md`，全量 254 綠）；外部 partial kit 14 案屬**部分**參考、非 H1 結案證據 | 同左 |
| 政策：熱重載 | `test_policy_hot_reload` | `test_policy_reload_bad_file_keeps_old` |
| 政策：啟動閘門 | — | `test_startup_rejects_bad_policy`(exit 2), `test_startup_rejects_unknown_domain_target`, **H1-01 系列**（`test_policy_validation.py`：daily null 准、jitter≥1 拒、base>max 生效合併拒、小數整數欄位拒） |
| CLI | `test_cli_version_flag` | `test_cli_requires_socket_and_policy`（exit 2）, `--lease-s`∕`--seed` 經治理測試涵蓋 |
| 客戶端契約 | `test_client_get_explicit_params`, `test_client_infers_bucket_from_domains`, `test_client_kwargs_passthrough_headers`, `test_client_helpers_state_health` | `test_client_infer_bucket_disabled`, `test_client_unknown_host_denied`, `test_client_blocked_when_breaker_open`（**站方 hits 不增＝I3 證明**）, `test_client_retry_after_when_rate_exhausted`, `test_client_budget_exhausted` |
| 客戶端：重定向∕綁定（H0-03） | `test_redirect_between_buckets_needs_permit_each_hop`（A、B 各消費一證） | `test_redirect_to_unregistered_host_sends_no_request`, `test_explicit_wrong_bucket_rejected_without_request`（`test_client_redirect.py`） |
| 客戶端：歸證可靠（H0-03/H1-04） | `test_body_read_error_completes_permit`（截斷 body→error 歸證＋槽位歸還） | `test_complete_rpc_failure_raises_egress_complete`（complete 失敗→`EgressComplete`） |
| 稽核完整性 | `test_every_audit_event_emitted`（12 事件全觸發）, `test_audit_lines_are_valid_json_with_ts` | — |

已知未測（誠實聲明，供審查者補刀）：多進程同時 `breaker_reset` 的競態細節、`closed` Ring 期滿 2000 筆後的 late-complete 邊緣、socket 權限（0660/0600）在跨群組使用者下的實際 OS 層拒斥（目前測到的是權限位與方法面隔離，非多使用者環境）、系統時鐘大幅跳變／休眠醒來後 wall↔monotonic 換算的極端誤差（H0-02 有換算式與重放測試，未做時鐘操弄）、壓實中途（快照寫好、日誌未截）被 kill 的崩潰窗（重放有 seq 過濾保護，未實測該中點）。

## 13. 瀏覽器 sidecar 契約（H0-04∕H0-05；v2，依 2026-12-17 外部審查改寫，實作隨 P5 落地）

> 本節 v1（session tag 以 HTTP header 注入、proxy 逐請求 acquire）經外部審查判定在
> HTTPS 下物理不可達且會向目的站洩漏控制暗記，全文作廢。正典審查＝
> `docs/reviews/2026-12-17-p5-sidecar-external-review.md`；參考實作＝`reference/p5-sidecar-20261217/`。

**規範摘要（逐段對應審查 replacement）**：對受管 Chromium contexts，sidecar 在**經驗證的
網路前攔截點**對每個受支援的瀏覽器 HTTP(S) 請求**與每個 redirect 跳**設閘：依 governor
域名表解析當前行目的主機，在繼續該跳之前領一張證；deny∕unmapped∕結果未確定∕配不上
permit 的請求一律**在目的站 I/O 之前失敗**。每張證**恰好結帳一次**，結帳值取真實瀏覽器
回應或錯誤終端事件。context 以 `service_workers="block"`（設於 `new_context`，非
`launch`）＋**經認證的 loopback proxy** 啟動。proxy 在 HTTP∕CONNECT 邊界對 context
做認證並施加主機級准入；它**看不到** HTTPS 隧道內的請求∕內容∕數目，**不得把 CONNECT
成功當 200**，暗記不出現在 origin headers。`ANOMALY` 記錄可觀察到的違規連線∕請求並在
觀察點阻擋；受管面之外的直連（WebRTC∕QUIC∕未掛 proxy 的程式）在本里程碑宣稱之外，
需另立 OS 級網路隔離∕監控里程碑才能主張更強覆蓋。

**補條（12-20，Ed 定案「補進 L0 政策」）——瀏覽器出口紀律**：
* L4 以上**禁止**在本契約之外使用瀏覽器（裸 playwright∕未掛 proxy 的 launch＝繞道，
  政策上與 `policy/buckets.yaml` §瀏覽器出口紀律同文禁止；依賴不可用須源隔離，不得降級直連）。
* 受管瀏覽器渲染流量與 HTTP 出口**同域名冊∕同桶∕同熔斷∕同每日額度**，渲染不豁免。
* 收尾紀律：程式結束前必經 `ManagedBrowser.close()` 就地結算在途請求
  （12-20 實測：favicon∕interception-job 未收口 → daemon lease 回收誤記 violations，
  在 `breaker.trip_count=2` 下兩次誤記即可誤熔斷）；驗收 state 一律讀在 close 之後。
* 驗證入口：`examples/browser_scrape.py`（ok 需含 violations_new==0）＋
  `tests/test_sidecar_browser.py` E1–E10（含 E9 收尾∕E10 evaluate 語意）。
* **診斷資料責任**：L0 稽核與 CDP trace 的落盤範圍僅限本層通用網路事件。上層可選擇訂閱受管瀏覽器的通用事件，於自身任務實例解讀及保存頁面層證據；L0 只負責短暫轉交，不持久化∕聚合應用內容。上層對 body、origin headers、origin cookies 的受限保存並未被 L0 trace 的欄位限制禁止；若需新增擷取能力，必須另訂經受管路徑的介面與測試。L0 代理憑證不得轉交。

### 13.1 結構∕身分

* sidecar＝loopback HTTP(S) proxy（僅綁 `127.0.0.1`，隨機端口）＋瀏覽器層攔截 adapter。**不做 TLS 攔截**（Ed 紅線）。
* **context 身分＝per-context proxy credentials**（`Proxy-Authorization`）：每 context
  一組短效隨機憑證（`new_context(proxy={...username, password})`），綁定 context、
  不落日誌、到期∕錯誤即拒；缺失∕過期憑證**在開 CONNECT 之前**拒掉
  （`ANOMALY untagged_connect`，407）。同一 TCP 連線中途不得改賦 context。
* HTTP 路徑轉發前**剝除一切控制 headers**；HTTPS 不依賴隧道內 headers。
* 攔截∕事件監聽器（`requestPaused`∕`requestfinished`∕`requestfailed`）必須在
  **建立頁面∕導航之前**安裝；裝不齊的流量類別只能擋掉或明確除外，不留縫隙。

### 13.2 治理規則∕狀態機（逐請求身份序列化）

| 狀態 | 觸發 | 動作 |
|---|---|---|
| PAUSED | 攔截事件 | **先佔配對表槽位**再解析域名、`acquire`（有限 timeout）。無有效證不准有任何網路動作。 |
| DENIED | 政策拒∕unmapped∕表滿∕acquire 結果未確定 | 失敗該暫停請求。**無已知證絕不 `complete`**。未確定 acquire 可能已耗證：留稽核、讓 lease 過期，**絕不自動重試 acquire**。 |
| GRANTED | 有效 `permit_id` | 安裝唯一配對條目→繼續**這一**請求∕跳。continue 失敗→以 `complete(error="preflight_failed")` 結一次。 |
| IN_FLIGHT | 請求出發 | 於 `requestfinished` 以**真實狀態碼**結帳（404/429/503 不是網路失敗）；`requestfailed` 以 error 結。 |
| SETTLING | 終端事件∕context 關閉 | 按 permit ID `complete`；傳輸失敗**以同一 ID 重試**並保留未結記錄。恰好結一次。 |

* 配對表鍵＝`(browser_context_id, CDP target∕session_id, Fetch.requestId, redirect_hop)`；
  URL 只是屬性不是身分。上限：256∕context＋4096 全域（sidecar 准入上限，不同於
  governor 的 `max_waiters_total`），先佔位再 RPC；到頂＝擋＋記，不得洩漏槽位。
* **daemon 無 `cancel` RPC**：已領證而網路前失敗一律 `complete(error=...)`；不悄悄退預算。
* lease：條目存活至結帳或 lease 逾時；逾時**先中止瀏覽器 I/O**（中止無效→關 context）
  再 `complete(error=...)`；中止不了的保留條目並暴露失敗，絕不靜默刪除進行中請求。
* redirect：每個外發跳以**當前**目的主機重新查表∕領證；跳數上限 5（與 requests 客戶端
  同）；重複 URL 仍是新請求；route 層 supplied headers 不得沿 redirect 鏈傳遞。
* **deny 的響應面**：HTTP∕HTTPS 統一走瀏覽器層 fail-closed 錯誤（CDP abort→
  `requestfailed`）；**不得偽造 429**（會誤觸熔斷），synthetic deny 與真實 origin 4xx
  在所有稽核∕面板可區分。

### 13.3 流量類別矩陣（P5 宣稱邊界；實作未驗前一律 blocked 或 out-of-scope）

| 類別 | P5 處置 |
|---|---|
| navigation∕subresources∕同 URL 併發∕keep-alive∕HTTP/2 複用 | **supported**（每請求一證，E1 實測配對數＝fixture 實際數） |
| redirect（含跨協議∕跨網域） | **supported**，逐跳領證（E2）；普通 Playwright `route()` 對整條 redirect 鏈只叫一次 handler，**不得**冒充逐跳閘 |
| popup 第一發∕iframe∕frames | supported **僅限** CDP adapter 實測捕獲（E3）；捕不到→該類別 blocked |
| Service Workers | context 級 `service_workers="block"`（SW 會繞 proxy） |
| WebSocket∕下載∕chunked upload∕協議 Upgrade | **blocked**（fail closed，直至另行實作＋驗收） |
| page-created workers∕browser-originated requests（更新∕崩潰報送等） | out-of-scope＋**實測不得成流量**（E3 佐證），宣稱僅限受管面 |
| `APIRequestContext`（Playwright 內建 HTTP 客戶端） | **獨立網路客戶端**——不走 sidecar，必須改走 requests 系 `EgressClient` 受管路徑 |
| 受管面之外的直連（WebRTC∕QUIC∕未掛 proxy 程式） | 本里程碑外；Chromium 隱含 loopback bypass 與 `disable_non_proxied_udp` 均**不構成**全覆蓋證明（OS 級隔離＝另立里程碑） |

### 13.4 ANOMALY∕錯誤邊界（擋∕記矩陣）

| 觀察到的情況 | 網路動作 | 記帳 |
|---|---|---|
| proxy 連線缺∕錯∕過期 context 憑證 | 上游連線前拒（407） | `ANOMALY untagged_connect`；無憑證 |
| 受管請求主機不在域名表 | 網路前中止 | 本地 `DENY_POLICY∕no_bucket_map`（sidecar 本地判定——daemon 的 `acquire(bucket,...)` 不做這事）；不 `acquire` |
| governor 拒（deny） | 網路前中止 | 正常 `acquire_deny` 稽核；**無** `complete`、**無** ANOMALY |
| 有程式路徑繞過准入而無效證抵達攔截點 | 網路前中止 | `ANOMALY unpermitted_request`（含 context∕請求元數據），fail closed |
| 有證請求收到真實 429 | 放行回應並結帳 | `complete(http_status=429)` 恰好一次，熔斷照規 |
| 有證請求網路失敗∕context 關閉 | 中止∕關閉並結帳 | `complete(error=...)` 恰好一次；daemon 掛→未結∕lease 記錄 |
| 有效身分的 HTTPS CONNECT | 主機級准入准許≠隧道逐請求已核可 | 不做「已見每個隧道請求」之宣稱 |

**覆蓋宣稱（誠實版）**：L0 對瀏覽器的治理覆蓋＝「受管 context 經認證 proxy＋已驗證
攔截點的受支援流量類別」。fixture 測試需本地實觸 ANOMALY 兩類＋Chromium
`<-loopback>` 顯式扣除**僅限受控測試設定檔**，且「fixture 有命中而 proxy 無日誌」
＝測試失敗。完整驗收閘 E1–E8∕Stage B 修正見審查檔；CI 需釘死 Playwright＋Chromium
版本並與既有 L0 套件分開跑真瀏覽器案。

## 14. 人類節拍＋兩級 403 熔斷（介面 `l0.2` 向後兼容新增——新欄位全選配、缺省即舊語意，客戶端零改動；Ed 12-26 定案）

緣起（Ed 12-26）：『不要一次抓好幾頁，而是模仿人類動作……每分鐘限制速率，
兩次之間也必須有間隔時間』＋『見一次 403 就自我降速鎖 6 小時』＋
『先按照你的建議做看看，三天後檢討效果』。

**節拍（文件級 phase：`per_request`／`page_open`；子資源免、探測免等但計費）**
- `min_gap_s`＋`gap_jitter_s`：兩張文件級證之間強制隨機間隔
  （`min_gap ~ min_gap+gap_jitter`）。攔截以既有 `rate_exhausted` 回
  （上層零改動），實際節奏由 `next_grant_at` 決定並入 `_next_wake`。
- `rest_every_n`＋`rest_s`＋`rest_jitter_s`：每 n 頁（依發證計數，
  含探測）加休 `rest_s~rest_s+rest_jitter`，併入下一次 `next_grant_at`，
  併發稽核 `pacing_rest`。
- 驗證器：數值域 0~3600（n 為整數）；`rest_every_n=1`（每頁都休＝癱瘓）
  與「設 `rest_s` 卻無 n≥2」（靜默無效）一律拒絕。

**兩級 403（`breaker.soft_lock_s>0` 啟用；只對需要的桶開）**
- 滾動 24h（`SOFT_REARM_S`）內第 1 次熔斷級 403 → 板凳級：時長
  `soft_lock_s(1±jitter)`、`level` 不進階梯；`protected` 桶在板凳級
  **開放倒數＋到點半開探測**（硬鎖語意不變），探測 200 → 自動回場清帳。
- 24h 窗內第 2 次、或 HALF_OPEN 探測再被標 → 原硬鎖階梯
  （6h→12→24→48 到頂人工），`protected` fail-closed 語意不變。
- 稽核沿用 `breaker_open`，`reason="forbidden_403_soft"`＋`soft=True`。
- 持久化：快啟新增 `soft_open`/`soft_used_w`（舊快照相容）；`EV_BRK`
  重播 `soft`/`su_w`——跨重啟板凳不倒退、升級窗口不遺忘。
- 驗證器：effective `soft_lock_s` 必須 < `base_s`（板凳要比硬鎖短）。

b591 落地值（Ed 12-26 核准）：`rate 1.2/分、burst 1、concurrency 1、
min_gap 20+60j、rest_every 15 頁休 180+300j、daily 250、
breaker forbidden_trip_count=1、soft_lock_s=3000`。有效節奏
≈72 秒/頁 → 250 頁日額 ≈5 小時（10:30 起跑有整個白天餘裕）。
效果檢討點：2026-12-29（實測 403 次數／完成頁數／額度消耗）。
