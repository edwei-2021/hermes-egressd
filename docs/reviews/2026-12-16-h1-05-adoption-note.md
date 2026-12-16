# 本倉庫對外部整合提案的採納紀錄（2026-12-16）

對象：同目錄 `2026-12-16-h1-05-consolidated-external-proposal.md`（sha256 見 handoff ZIP 之 SHA256SUMS：`cf3aa8ee…abdc91`），及對應 `2026-12-16-h1-05-v4-external-review.md`（V4-01～V4-13）。

- **採納方式：全案採納**。提案 §12 准「整份接受或逐條偏離」；本輪**無偏離條目**。其 §13 對照表逐條覆蓋 V4-01～13，抽證四處實碼引用（`egressd_client.py` 全部協定錯誤→`EgressPolicy`、`__main__.py` 空 `--state-dir`→`NullStore`、`_apply_snapshot`「政策已刪的桶：忽略」、`_read_journal` 丟棄末行截斷）全部命中。
- **自訂微決定（提案未指定處）**：優雅關機排空逾時之退出碼＝**exit 4**（非成功碼；systemd `SuccessExitStatus` 維持 `2 3`，故 4 會觸發監理告警）。
- **自 DESIGN v4 本文的跟進變更（屬採納內容、非偏離）**：
  1. 本地不合格之拜訪餘額：v4「保留有界差額」→ 提案 §5「**丟棄**、下次合格拜訪領全新量子」（消除 v4 偽代碼與本文矛盾，V4-04）。
  2. `queued_ahead`：收斂到提案定義的可達邊界（pass 預算 64 張讓位、同桶 FIFO；burst=1 情境改回 `global_rate_exhausted`，V4-06）。
  3. 喚醒時刻：僅計「嚴格未來且會改變決策」的事件；無可用計時事件時無限等待（V4-05 零延遲自旋）。
  4. 領證 transport error 語意：v4「視同未發單可安全重試」**作廢**→「結果未確定、禁止自動重試、`EgressAcquireUncertain`」（V4-01）。
- 代碼基線維持 `be94c23` 零變動。實作依提案 §12 六步順序（契約＋測試→狀態遷移→調度器→server∕client→故障測試→全量回歸），**待 Ed 核准開工**。
