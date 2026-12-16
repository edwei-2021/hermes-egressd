# legacy-adapted — 透明適配版說明

## 這是什麼
`../hermes-h1-05-consolidated-testkit/`（Ed 2026-12-16 交付之原始包，
外層 ZIP sha256 `d8b8cc567535463ec067a98d7306485c5981a2cb855b936eb1d55cf33ebd3f73`）
的**適配副本**，專門跑其中的 H1 partial 14 案（`--mode legacy`）。
原始包**一字未改**且自带完整性閘（改檔即 exit 3），故適配以獨立
目錄進行、本目錄自帶重建之 SHA256SUMS、改動全數記錄如下。

## 為什麼要適配
本包 14 案寫於引擎 v0.3 介面之前提；SPEC v0.4／介面 `l0.2`
（Ed 已批准之書面契約）變了兩件事，適配屬「對接新介面」，非放水。

## 改動清單（全部三處，零斷言弱化）
1. `h1test/support.py` — `DirectGovernor.__enter__`：
   l0.2 起啟用 `egress_gate` 必須提供 `state-dir`（Validator
   fail-closed）。建構時補傳 `store=StateStore(...)`。
   僅接線；所有測試斷言與 oracle 不變。
2. `tests_gate/test_gate_core.py` — `test_half_open_probe_is_counted_by_parent_gate`
   首個拒證斷言 `breaker_open` → `global_rate_exhausted`：
   依 SPEC v0.4 §6.7.3（探測證無水 → `global_rate_exhausted`，
   不佔探測名額）。該案第二斷言「不觸發 `breaker_half_open`」
   保留不變——防弱化錨點仍在。依原始包 README 之條件
   （"until the written contract is explicitly revised"），書面
   契約已明確修訂。（原寫「唯一」改寫點；第 3 款為第二處，另有裁決記錄。）
3. `tests_gate/test_gate_replay.py` — `test_rate_reload_and_sigkill_replay_match_live_decision`
   末段斷言 `assertIn("permit")` → `assertEqual(deny.reason,
   "global_rate_exhausted")`：
   本案在假鐘下要求重啟時補回「停機區間」之水，與提案 §8 書面
   契約直接牴觸——§8 逐字：「Replay GEP and EV_ACQ in sequence,
   reconstruct the last committed global balance, clamp it to the
   last gate burst, and set the monotonic refill base to **startup
   time**. Do not refill the gate for daemon downtime or from a
   wall-clock leap. This may temporarily underutilize available
   capacity after restart.」兩份外部文件互相矛盾，無法由實作方
   自行調和；經擁有者 Ed 裁決（2026-12-17）：依 §8，重啟保守，
   該請求應得 `global_rate_exhausted`。引擎行為未改、未放水；
   引擎側同區間之真實缺陷（EV_DEN 未記全局水位定點、重播時間
   錨、同鐘混用）已另行修復入庫（commit `6bdb538`）。

## 重建档法
改動任何檔後於本目錄跑 `python regenerate_sums.py`（本檔與
SHA256SUMS 除外之全部檔案入列），完整性閘即可通過。

## 用法
    ../../.venv/bin/python run.py --mode legacy --repo <隔離 checkout>

## 結果基準（2026-12-17）
14 案全綠。演進紀錄：2026-12-16 交付時 13 綠 1 紅，紅案即上條
第 3 款；經引擎修正（`6bdb538`，水位重播一致性）與擁有者裁決
（依 §8 改本案期望）後收斂為 14/14。
