# 2026-12-17 G 系列正式案完成記錄（提案 §12 G01–G12）

## 結論
提案 §12 的 G01–G12 十二面正式測試案全部到齊並綠：

| 面 | 檔 | 案數 | 備註 |
|---|---|---|---|
| G01 政策 API | `test_g01_policy_api.py` | 9 | 早前已有 |
| G02/G05 | `test_g02_g05_formal.py` | 6 | 早前已有 |
| G03/G04 | `test_g03_g04_formal.py` | 4 | 早前已有 |
| G06 排程／拒因優先序 | `test_g06_priority_reasons.py` | 6 | 本輪新增 |
| G07 閘 epoch／GEP | （G02/G03 覆蓋） | — | 前輪已判定非缺口 |
| G08 重放／epoch 邊界矩陣 | `test_g08_replay_epoch.py` | 7 | 本輪新增（原不在缺口清單，補強） |
| G09 日誌故障注入 | `test_g09_journal_faults.py` | 10 | 本輪新增 |
| G10 退役桶全鏈 | `test_g10_retired_buckets.py` | 4 | 本輪新增 |
| G11 關機／傳輸層 | `test_g11_shutdown_transport.py` | 4 | 本輪新增 |
| G12 真客戶端端到端 | `test_g12_outcomes_breaker.py` | 4 | 本輪新增（逐跳/重定向由 test_client_redirect 覆蓋） |

合規：全案僅打 `127.0.0.1` 假站，零外部站點、零 TLS 攔截。

## 本輪驗證數字（全部原始輸出，未加管道）
- 自家全量（Python 3.14.7）：`243 passed, 3 subtests passed in 204.32s` EXIT=0
- 自家全量（Python 3.13.17 本地重現 venv）：`243 passed, 3 subtests passed in 222.68s` EXIT=0
- 六個 G 新檔合跑（3.14.7）：`35 passed in 48.30s`；（3.13.17）：`35 passed in 47.24s`
- CI `99f355d`：3.11 `1m55s` ✓、3.13 `1m57s` ✓（run 49985185659）
- CI `4756818`：success（run 49982547342）

## G06 兩個紅案的定性（測試設定問題，非產品缺口）
1. 「新來者 `global_rate_exhausted`」首跑拿到 permit：根因＝全域 tokens 未真正見底
   （補水與排空賽跑）。改法＝一直領到 `global_rate_exhausted` 才算見底，再排隊。
2. 「>64 queued」首跑 `waiters_total=0`：根因＝refill 10/s 下 65 位排隊者邊排邊被放。
   改法＝80 位快速註冊取峰值斷言 >64；FIFO 全序改由確定性註冊案
   （`test_same_bucket_fifo_deterministic`：逐位輪詢入隊後才發下一位）以
   server 端稽核 `acquire_ok` 序作證據。微延遲起Thread不能保證入隊序——教訓。

## CI 3.13 job 卡 20 分鐘事件（環境假紅，非程式問題）
- 現象：run 49985185659 的 3.13 job pytest 步驟 20 分鐘未動；同 commit 3.11 job 1m55s 完成。
- 本地 3.13.17 重現：全量 222s 綠 → 排除版本相容性。
- 處置：cancel → GitHub 自動重排 → 重跑 3.13 `1m57s` ✓。
- 定性：**runner 端資源/佇列抖動**。若再現，先本地同版本重現再決定，不改測試湊綠。

## 提案標籤現況（§12 收尾條件）
「G01–G12 全綠」已成立；§12 另一收尾條件「randomized runs 綠」的**真實
socket 偽隨機長跑（CI 雙 Python＋五面向＋種子 manifest）**仍未做——
這是 H1-05 從 "specification approved, implementation pending" 升級前的
最後一個工作項。

## 譜系
`4756818`（G09/G08/G11）→ `99f355d`（G06/G10/G12）＝当前 main。
