# H1-05 現況交接（供外部專家審查）— 2026-12-17

## 1. 一句話現況
外部合規閘五個階段已四階段全綠；唯一未收的是 `consolidated_h1`（`tests_spec/` 29 題）之 **12 紅（8 ERROR + 4 FAIL）**。紅案全貌、逐案 traceback、根因假設與檔案位置如下。

## 2. 專案與座標
- 實作 repo（public）：https://github.com/edwei-2021/hermes-egressd （HEAD `e17921c`，CI 綠）
- 書面契約：`docs/SPEC.md`（v0.4，介面版本 `l0.2`）；外部提案正典：`docs/reviews/2026-12-16-h1-05-consolidated-external-proposal.md`（全案採納）
- 實作進度與紅綠證據表：`docs/IMPLEMENT-h1-05.md`
- 原始測試包（零改動，自帶完整性閘，改一檔即 exit 3）：`conformance/hermes-h1-05-consolidated-testkit/`（外層 ZIP sha256 `d8b8cc567535463ec067a98d7306485c5981a2cb855b936eb1d55cf33ebd3f73`）
- 透明適配副本（partial 14 案正典跑法，14/14 綠）：`conformance/legacy-adapted/`＋改動逐條記錄 `conformance/legacy-adapted/ADAPTATION.md`
- 引擎原始碼：`egressd/core.py`（治理器/調度/等待者）、`egressd/gate.py`（全域令牌閘）、`egressd/statestore.py`（journal＋快照＋epoch 帳）、`egressd/server.py`（雙 socket selector＋工作緒池）、`egressd/__main__.py`（啟動/退出碼）、`egressd/egressd_client.py`（客戶端）、`egressd/policy.py`（政策驗證）

## 3. 五階段門檻現況（kit `--mode all`，對乾淨 checkout）
| 階段 | 結果 |
|---|---|
| selfcheck（包完整性） | ✅ exit 0 |
| repository（自家 197 案於遠端碼） | ✅ exit 0 |
| independent_l0（獨立 L0 12 案） | ✅ exit 0 |
| partial_h1_legacy（原始包此階段紅 1＝期望已被擁有者裁決作廢；**正典＝adapted 副本 14/14 綠**） | ✅（adapted） |
| consolidated_h1（tests_spec 29 題） | ❌ 12 紅（`Ran 29 tests in 43.458s — FAILED (failures=4, errors=8)`） |

## 4. 12 紅逐案（分 6 簇）

### 簇 A（3 案）＝測試包支援層未對接 l0.2，**非引擎缺陷**（待專家確認定性）
- 案：`test_randomized.RandomizedModelG02G03.test_two_thousand_arrivals_against_real_governor`（seed `0x1a05`/`0xd2a7`）、`test_valid_reload_clamps_credit_and_invalid_reload_preserves_it`
- 錯誤：`StateError: misconfig: 啟用出口閘未設定 state-dir：決策狀態無法持久，拒絕啟動`
- 鏈：`tests_spec/test_randomized.py:63/95` → 原始包 `h1test/support.py:107` 以 `Governor(str(path), audit, seed=…)` 建構（未傳 `store`）→ `egressd/core.py:156` fail-closed 拒動（SPEC v0.4／提案：啟用閘時 state store 為必要，決策狀態必須持久）。
- 定性假設：與 `legacy-adapted/ADAPTATION.md` 第 1 條同根因（該處同樣的建構已補 `store=StateStore(...)` 轉綠 14/14）。**擬對 `tests_spec` 建同法 adapted 副本（原件仍不動）**。請專家确认：(a) 定性是否正確；(b) 對 spec 階段建 adapted 是否為正當做法。

### 簇 B（3 案）＝啟動/重播期 journal 錯誤未映射退出碼 3（引擎缺口，修法明確）
- 案：`EpochAndFaultsG08G09.test_torn_or_missing_gep_fails_closed_on_replay`（stage `before`/`mid`）、`test_complete_gep_then_reported_io_failure_can_recover`
- 錯誤：`AssertionError: 1 != 3`——測試以 `fault_hook/sitecustomize.py`（kit 目錄，行 30/39/42）注入 `ENOSPC`（GEP append 前／寫到一半）與 `EIO`（GEP 完整落盤後），期望 daemon **退出碼 3**（提案逐字：「A journal error exits 3.」）；現況 `OSError` traceback 冒出 `sys.exit(main())`（`egressd/__main__.py:63→99`）成未捕捉例外 → Python 預設退 1。
- 鏈：`__main__.py:63 Governor(...)` → `core.py:162 store.load(self)` → `statestore.py:351 _gate_boot` → `:383 transition("reload")` → `:205 append(EV_GEP)` → 注入點。
- 修法假設：`__main__.py` 啟動路徑捕捉 `StateError`（kind ∈ {io, corrupt}）與 `OSError` → 退出 3；`misconfig` 維持其他碼。**請專家檢視**：`_gate_boot` 於開機時對「檔面政策與 journal 最後 epoch 相同→不發新 GEP」vs「不同→發 reload GEP」的判定（`statestore.py:383`）是否正當要求開機可寫——注入點正落在此寫入；提案對「開機需補寫 GEP 卻寫不了」的正確行為是否就是 exit 3。

### 簇 C（1 案）＝崩於 GEP 前後的崩溃重播語意
- 案：`EpochAndFaultsG08G09.test_complete_gep_replays_after_kill_before_live_apply`
- 錯誤：`KeyError: 'deny'`（`tests_spec/test_persistence_lifecycle.py:86`：重啟重播完整 GEP 後 `daemon.acquire("a")` 期望 `deny`，實際拿到非 deny 回覆）
- 待查假設：重播套用 GEP 的 `post_tokens` 鉗制（`statestore.py` `_apply_gep`，近期 commit `6bdb538` 動過水位基準）與啟動保守重定基準（提案 §8「set the monotonic refill base to startup time」）的互動，可能讓重啟後第一張證誤發。請專家優先看：`egressd/statestore.py` `_gate_boot`/`_apply_gep`/`transition` 三者的水位∕epoch 順序 vs 提案 §8 與 §「A complete GEP is **applied**, even if the process crashed before mutating in-memory state」。

### 簇 D（1 案）＝閘停用時等待者遣散的回覆形状
- 案：`DisabledEpochG01G08.test_waiting_acquire_is_canceled_when_gate_disabled`
- 錯誤：`KeyError: 'deny'`（`tests_spec/test_edges.py:73`：期望 `result["deny"]["reason"] == "gate_disabled"`）
- 假設：我方 disable 遣散路徑回的不是 `{"deny": {"reason": "gate_disabled", ...}}` 形状（可能在 `core.py` disable/cancel 分支回 `cancel` 形状或另一 reason）。提案逐字：「cancel only waiters whose bucket disappeared or gate was disabled」，且既有契約 `deny` 為唯一拒證形状。**請專家確認** `gate_disabled` 的 reason 命名與 `retry_after_s` 語意（提案有「不重試類 retry_after=null」）。

### 簇 E（3 案）＝伺服器面（`egressd/server.py`）
1. `BoundedServerG07.test_idle_connections_do_not_consume_all_method_workers`
   - 錯誤：`BlockingIOError: [Errno 11]`於 `sock.connect(daemon.sock)`（`tests_spec/test_contract_rpc.py:156`）——測試企圖先掛一批閒置連線（可能超過我方 `max_connections` 或 listen backlog），connect 即 EAGAIN。
   - 我方設計：`max_connections` 跨雙 socket 全域、池滿不排隊（第 4 步實作）；疑 backlog 過小或連線計數在握手前就佔額。請專家看提案對「idle connections 不消耗 method workers」的精確要求 vs 我方准入計數點。
2. `BoundedServerG07.test_oversized_state_response_is_bounded`
   - 錯誤：`KeyError: 'error'`（`test_contract_rpc.py:188`：期望回覆為 `{"error": {"code": "response_too_large"}}`，實際回覆沒有 error 欄＝我方把超大的 `gate_state`/state_snapshot 回覆直接放出去了）。
   - 假設：`max_response_bytes` 上限只套用在部分回應路徑，state 讀取路徑漏套。
3. `ProbeAndFramingG02G07.test_overload_protocol_error_maps_to_retryable_client_exception`（FAIL）
   - 錯誤：`AssertionError: None != 0.5`（`test_edges.py:150`）——協定錯誤轉出的可重試例外需 `retry_after_s == 0.5`；我方 `egressd/egressd_client.py` 映射表該項未填 0.5。
   - 注：提案逐字 `server.line_read_timeout_s` 預設 5、池滿即刻 `server_overloaded`＋0.5；協定錯誤是否同享 0.5 請專家確認映射表完整清單。

### 簇 F（1 案）＝優雅關機「快照失敗不得報成功」
- 案：`RetirementAndShutdownG10G11.test_failed_final_snapshot_cannot_report_success_exit`
- 錯誤：`subprocess.TimeoutExpired`（`tests_spec/test_persistence_lifecycle.py:224`：SIGTERM 後 4 秒內 daemon 未退出）
- 假設：排空末段最終快照寫入失敗（fault_hook 注入）時，我方 drain 狀態機未收尾（例外被吞或阻塞），既非 exit 0 也非 exit 4，直接卡死。提案逐字：「Report success only if the snapshot and close succeed… never use `os._exit(0)` to conceal a failed drain or snapshot」。我方已定「排空逾時＝exit 4、journal error＝exit 3」，唯「drain 成功但末次快照失敗」的退出碼與不卡死要求需在 `server.py` 排空路徑補完。

## 5. 精確重現
```bash
# 全閘五階段（本機 venv＝Python 3.14.7）
cd <repo>/conformance
git clone https://github.com/edwei-2021/hermes-egressd /tmp/egressd-review-clone
.venv/bin/python hermes-h1-05-consolidated-testkit/run.py --mode all --repo /tmp/egressd-review-clone

# 只跑 spec 29 題
.venv/bin/python hermes-h1-05-consolidated-testkit/run.py --mode spec --repo /tmp/egressd-review-clone

# partial 14 案正典（adapted 副本）
.venv/bin/python legacy-adapted/run.py --mode legacy --repo /tmp/egressd-review-clone
```
限制：測試全程 `127.0.0.1`/unix socket，不碰公網；原始包不可改（exit 3）；spec 測試用注入時鐘（FakeClock）與 `fault_hook/sitecustomize.py` 故障注入。

## 6. 已定裁決（請專家覆核，勿輕忽）
1. **§8 重啟保守**：`legacy-adapted` 末案期望由 `permit` 改 `global_rate_exhausted`——因該案在假鐘下要求補回「停機區間」之水，與提案 §8 逐字「Do not refill the gate for daemon downtime or from a wall-clock leap」牴觸；擁有者 2026-12-17 裁決依 §8。記錄：`legacy-adapted/ADAPTATION.md` 第 3 條、commit `e17921c`。**若專家認為 §8 與該案可兩立，請提出調和方式。**
2. `half_open` 案首斷言 `breaker_open`→`global_rate_exhausted`（SPEC v0.4 §6.7.3 探測不扣令牌∕不佔名額）。記錄：同檔第 2 條。
3. 引擎已由本包抓出並修復 4 真 bug（開機 GEP 重播未持鎖 `9fc30de`；clock def 期綁死 `d016fd2`；發證後回頭沉睡 `e5b7982`；重播水位定點/同鐘 `6bdb538`）——請順覆核這四刀的修法是否正當。

## 7. 想請專家回答的問題（依優先序）
1. 簇 B/C：啟動期 journal 故障（GEP 前/中/後三注入點）的正確狀態機——何時 exit 3、何時可續服、開機補寫 GEP 的合法性？（`statestore.py` `_gate_boot`）
2. 簇 E-1：idle 連線的資源計價——提案是否允許 `max_connections` 小於「測試意圖的閒置連線數」？backlog 與准入計數點放哪裡正確？
3. 簇 D：`gate_disabled` 遣散的回應形状與 reason 正字標記。
4. 簇 A：對 `tests_spec` 依 `legacy-adapted` 同法建 adapted 副本是否正當（原件不動、改動逐條記錄）。
5. 第 6 節兩條期望改寫裁決有無反例。
