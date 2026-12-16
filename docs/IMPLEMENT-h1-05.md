# H1-05 實作狀態板（依整合提案 §12 六步）

紀律：一步一個或多個 commit；**一案一 commit＝一跑全量**；逐案先紅後綠（紅證據＝失敗案名＋種子，記於本檔）；CI 綠才進下一步；PR 不累積（直推 main）。
合併門檻（提案 §12 定案）：repo 全量（報 CI 實數）＋ L0 合規包 12 ＋ H1 新案（G01–G12＋偽隨機）＋外部 partial kit 14 續跑全綠；雙 Python；固定種子、失敗印種子。

| 步 | 內容 | 產出物 | 狀態 |
|---|------|--------|------|
| 1 | 公開契約：SPEC v0.4／`l0.2`（§4.9∕§6.7∕§7∕§8∕§9∕§10∕§12）＋DESIGN v5 採納收斂 | `docs/SPEC.md` v0.4、`docs/DESIGN-global-gate.md` v5、本檔 | ✅ 完成（CI 49751692995 success） |
| 2 | 狀態層：完整 GEP 套用、intent 檔六態開機矩陣、保守 rebase、定點精度、`l0.1→l0.2` 快照遷移、`(name,generation)` 退役帳簿 | `statestore.py`、遷移器、`tests/test_gate_state.py` | ✅ 完成（CI 49753741105／49757306340）。政策驗證器 18 案（紅基線＝`canonical_sha256` 不存在）；狀態層 16 案（紅基線＝冷啟動無 GEP、intent 不拒服、NullStore 不拒啟）；全量 **126 passed**。**退役帳簿 `(name,generation)` 未完**（提案列於 §9 桶世代，維持本步尾刀）。**（12-16 更新：退役帳簿已完成，見第 5 步 B 證據）** |
| 3 | 調度器：等待者狀態機、有界 pass（64∕512）、持久 active visit、不合格丟棄餘額、Condition 喚醒、future-only 計時、deadline 全堆 | `core.py`、`tests/test_scheduler_gate.py`＋`tests/test_global_gate.py`（G01–G06…） | ✅ 代碼完成（`test_scheduler_gate.py` 12 案；紅基線＝舊碼無 `Waiter`∕`_scheduler_pass`∕`gate_state`，import 即敗）。AAABAAAB 權重公平∕失格丟量子∕`queued_ahead`∕burst-1 新來者 `global_rate_exhausted`∕`queue_full`∕期限恰一次終態（含非頭部）∕寫帳失敗回隊 fail-closed∕future-only 喚醒∕`gate_state()` 兩態同形 全綠；全量 **138 passed**。G01–G12 正式案屬第 6 步閘門。時鐘注入：`GateState`∕桶∕租約∕帳簿事件統一走 `Governor(clock=...)` |
| 4 | 服務面：免緒 selector 預准入、工作緒池劃分、首行∕大小限制、`server_overloaded`、優雅關機排空→**exit 4** | `server.py`、`__main__.py`、systemd 檔 | ✅ 完成（`test_server_intake.py` 10 案；紅基線＝舊 server 連線起緒∕無連線上限∕無首行期限∕無位元組上限∕無池准入∕`gate_state` 非資料面方法∕`health` 無 `api_version`∕`shutdown` 不遣散等待者∕排空後仍收新請求）。單 selector 同管雙 socket＋自我喚醒管道；`max_connections` 跨兩 socket 全域；池劃分 acquire∕complete∕admin＋semaphore，池滿**不排隊**即刻 `server_overloaded`＋0.5；每連線同瞬間至多一個 in-flight（管線自然序列：flush 完成接續派工緩衝幀）；排空＝停接受→遣散 WAITING（`daemon_shutdown`＋0.5，於 `Governor._draining`，繞過 server 直接呼叫亦同）→收閒置連線→全成才 exit 0、逾時 exit 4；池內 `StateError`→極力一行後 `os._exit(3)`；`ValueError`（池容量不足）→exit 2。`INTERFACE_VERSION`→**`l0.2`**；`health` 增 `api_version`。systemd unit 檔在 repo 外，exit 4 策略已載 SPEC §6.7.6。**實作事故實錄**：`0e7d89b` 曾在「全量 148 passed」的**誤讀輸出**下 commit∕push→CI `49775625172` **FAILURE**（實況 51 failed：重寫 `_call` 時發明了契約名稱∕參數序）。回修＝依 `git show 0170ac6:egressd/server.py` 回正契約（`unknown_method`、`domains_map()`、`state_snapshot(bucket)`、`complete(3 參數)`、`breaker_reset(bucket, reason)`）＋「統一調度路徑」語意回歸修復（見已知偏差 3）。**紀律修正：全量一律不加管道跑，以結尾行∕exit code 為證。**最終全量 **148 passed（exit 0，本檔修訂當輪實測）**；CI 於修復 commit 複驗 |
| 5 | 政策∕驗證器：`egress_gate`∕`server` 全表∕嚴格 int∕桶名字串∕啟用閘需 state-dir；熱重載 staged（intent→GEP fsync→可見轉換） | `policy.py`、`__main__.py`、IF 系列案 | ✅ 完成。5A 政策全表＋嚴格 int＋G01 18 案（`3731b27`）；5B 桶世代退役帳簿（`bfc5c93`）；5C 熱重載 staged（`test_staged_reload.py` 5 案）：啟用閘下改檔走 `transition` 事務（先驗世代上限→intent→GEP fsync→可見→清 intent）；禁用閘維持記憶體路徑＋`policy_reload` 稽核；運行中冒出閘∕無 state-dir＝整檔拒收；GEP/intent 記完整 canonical 哈希；內容相同重寫不白推進代；開機即記 mtime 基準。全量 **176 passed** |
| 6 | 客戶端∕收斂：`EgressAcquireUncertain`、`gate_state()` 助手、映射表、vendored `conformance/`＋sha256、偽隨機模型閘（≥2 種子×≥2000 動作）、最終案數∕種子公布 | `egressd_client.py`、`conformance/`、`tests/test_gate_randomized.py` | 🟡 6A 客戶端 ✅（`test_client_l02.py` 6 案：映射全表∕acquire 未確定第五類∕gate_state 助手兩態∕complete 同證重試∕文件化）；模型閘∕G 系列正式案 ⬜ |

## 紅綠證據登記（逐案）
| 案 | 紅（首跑失敗摘要） | 綠（複測∕commit） |
|---|---|---|
| `test_server_intake.py` 1..10 | 首跑 10F：`DaemonDied`（舊 server 無 `Daemon` 類）；次跑 5F：`KeyError: 'api_version'`（測試未拆 JSON-RPC 信封）、`TimeoutError`（遣散漏等停用閘輪詢者）、管線幀無回應 | 修復後 10/10 綠（`0e7d89b` 同批）；test_8 後因語意回歸二次紅（`queued_ahead` 留尾∕理由未刷新）→ 刷新制修復後連跑 8/8 綠 |
| 契約回歸（`test_admin_socket.py`、`test_rpc_protocol.py`、`test_state_*.py`、`test_client_redirect.py`、`test_policy_validation.py` 共 48 案） | `0e7d89b` CI FAILURE `49775625172`＋本地 51 failed：`unknown_method` 錯碼、`domains_map()` 誤名、`state_snapshot(bucket)` 缺參、`complete` 多參、`health` 信封回包 | 依 `git show 0170ac6:egressd/server.py` 契約回正 → 全綠 |
| 語意回歸（`test_rate_limits.py`×2、`test_client.py`×1、`test_server_intake.py::test_8`） | 統一調度路徑吃掉 l0.1「到期以最後理由拒」＋停用閘時排程不發證∕喚醒不排注水∕租約期限：`assert 'wait_timeout' == 'no_slot'` 等 | `_scheduler_pass` 停用閘走 `_fifo_pass_disabled`∕`_refresh_soft_reasons`∕租約入 `_next_wake`∕pass 頭 `_reap_all` → 全綠 |
| 全量 | `0e7d89b`：51 failed∕97 passed（誤報 148 已更正） | 修復輪：**148 passed∕exit 0**（不加管道實測） |
| G01 政策∕API 面（`test_g01_policy_api.py` 18 案） | 紅基準（stash 掉 `policy.py` 補刀）：`3 failed, 15 passed`（`req_bytes為float` 等） | 修復後 `18 passed`；全量 **166 passed∕exit 0**（`3731b27`） |
| 桶世代退役帳簿（`test_bucket_generation.py` 5 案） | 紅基準（stash 掉 `core.py`∕`statestore.py` 新碼）：`5 failed`（無 `bucket_removed` 遣散∕無世代∕重啟退役帳簿消失∕重放孤兒） | 實作後單檔 `5 passed`；全量 **171 passed∕exit 0**。測試抓到兩個真 bug 並修復：合成世代空 cfg 炸 `BucketState`；退役世代在途證結帳未標 `settled` 致重複歸證重複計數 |
| 熱重載 staged（`test_staged_reload.py` 5 案） | 紅基準（stash 掉 `core.py` 5C 改動）：`5 failed in 1.56s`（改檔不生效∕無 GEP∕冒出閘照收∕超限留痕）。中途回歸：`test_gate_state.py` 4 案紅——開機後首個操作觸發「內容沒變的 reload」白推 epoch（`[1,2,3]≠[1,2]`、`e:2≠1`） | 開機即記 mtime 基準＋同內容重寫跳過閘；`runtime` GEP/intent 改用完整 canonical 哈希與開機矩陣同基準 → 單檔 5 綠、`test_gate_state` 16 綠、全量 **176 passed∕exit 0** |
| 客戶端 l0.2 收斂（`test_client_l02.py` 6 案） | 紅基準（stash 掉 `egressd_client.py` 改動）：collection error（`EgressAcquireUncertain`∕新映射不存在）。中途認錯：誤把 `EgressComplete.class_` 由 `DENY_POLICY` 改成 `COMPLETE`（既有契約）→ 依 `git show HEAD` 回正 | 映射全表∕acquire 第五類（失聯→UNCERTAIN＋站方零流量）∕非 acquire 傳輸失敗維持原形∕`gate_state()` 兩態∕complete 同 permit_id 重試 → 客戶端族 23 綠、全量 **182 passed∕exit 0** |

## 已知偏差∕自訂決定
1. 排空逾時退出碼＝**4**（提案留白，Hermes 拍板；`SuccessExitStatus` 維持 `2 3`）。
2. 池滿即刻拒 `server_overloaded`＋0.5、不排隊（提案 §7）。
3. **停用閘守舊語意（統一調度路徑下的等價實作）**：l0.1 停用閘用 0.02s 輪詢、「到期以最後理由拒」；l0.2 改統一調度（等待者∕遣散∕期限終態全模式共用，根治關機漏等）後，停用閘由 `_fifo_pass_disabled`（桶內 FIFO、無全局水∕DRR）＋`_refresh_soft_reasons`（桶級最新理由全隊覆蓋）＋租約∕注水入 `_next_wake` 重現同語意——到期：停用閘報最後軟性理由（`rate_exhausted`∕`no_slot`∕`queued_ahead`），啟用閘一律 `wait_timeout`（SPEC §3 表）。`queue_full` 僅啟用閘套用。
4. 退役世代界限（提案 §9 未給數值，Hermes 拍板、寫成常數可調）：同名世代上限 `MAX_GENERATIONS_PER_NAME=1024`（超限＝驗證失敗，現行政策不動＋audit `policy_reload_failed`）；已結案記錄每桶 `CLOSED_CAP=2000` 筆∕`CLOSED_RETENTION_S=24h`；空退役世代超過 24h 由回收執行緒整帳清除。崩潰窗口重放遇「政策已刪名」的 permit：合成退役世代接帳（`_adopt_unknown_bucket`），不留孤兒。退役世代結案（`_complete_retired`）無熔斷語意、冪等回 `duplicate`。
5. **熱重載＝每次都算一次 epoch 轉換（提案 §8 對運行中重載未逐字明示，Hermes 拍板）**：只要內容有變且啟用閘，就推進 epoch 並將全域水位 clamp 至 `min(新burst, 現值)`；GEP/intent 記完整 canonical 哈希（與開機矩陣同基準），`self.policy_hash`∕API 仍用 8 字元短哈希。同內容重寫∕開機即讀檔不產生轉換（不白推進代）。無持久層（NullStore）時維持直接式；運行中政策冒出 `egress_gate`＝整檔拒收＋audit `policy_reload_failed`。
6. 其餘零偏離（採納紀錄：`docs/reviews/2026-12-16-h1-05-adoption-note.md`）。
