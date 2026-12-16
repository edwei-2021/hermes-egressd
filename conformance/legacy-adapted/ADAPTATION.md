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

## 改動清單（全部兩處，零斷言弱化）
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
   契約已明確修訂，此為唯一被允許的預期改寫。

## 重建档法
改動任何檔後於本目錄跑 `python regenerate_sums.py`（本檔與
SHA256SUMS 除外之全部檔案入列），完整性閘即可通過。

## 用法
    ../../.venv/bin/python run.py --mode legacy --repo <隔離 checkout>

## 結果基準（2026-12-16）
14 案：13 綠。剩餘 1 紅 =
`test_rate_reload_and_sigkill_replay_match_live_decision`
（journal 重播須按歷史費率分區重算全域令牌——引擎真實缺口，
修复中，見 docs/IMPLEMENT-h1-05.md 進度表）。
