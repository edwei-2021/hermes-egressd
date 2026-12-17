# 外部覆核（12-17）處理紀錄 — R1/R2/T1 全數採納並修復

覆核对象：`main @ 09d35c1`。原文：
`docs/reviews/2026-12-17-external-review-runtime-capacity-framing.md`；
紅綠案原檔一字未改入庫於 `tests/test_review_runtime_boundaries.py`。
收料流程沿用本 repo 紀律：先在 `09d35c1` 跑紅基線親驗宣稱
（實測 `2 failed, 1 passed`，紅案與覆核敘述一致），再逐案定性、逐案修復。

## 定性

三案全部成立、全部採納。R1/R2 屬「契約已有規定、實作漏做」
（SPEC §6.7.2／§6.7.3、提案 §2/§7/§8），非 §8 裁決爭點；T1 屬
宣稱覆蓋缺口（覆核自身亦註明 non-defect）。

## R1（P1）熱啟用未預留容量 — commit `28a2b59`

- 修法依覆核建議：`Governor.__init__` 於 `store.load(self)` 之後存
  `_server_runtime`（啟動實際分配的不可變基準）；`reload_if_changed`
  採雙層守衛——顯式 `server` 段編輯 → `restart_required`（原檢查保留）；
  **effective server 與啟動實際分配不同 → 同樣 `restart_required`**，
  舊政策/epoch 不動、不寫 transition-intent/GEP。
- 用戶不寫 `server` 段時的隱式跳變（停用 64/128 → 啟用預設 280/640）
  是舊檢查的漏判面，本次補上。
- 真 AF_UNIX daemon 驗收 `tests/test_r1_capacity.py`（覆核要求補的
  real-socket 面）：
  1. 無預留起手（64/128）熱啟用 256-waiter 閘 → `policy_reload_failed`
     +`restart_required`、閘維持停用、`policy_get.server` 仍報 64（報告面不說謊）；
  2. 預留 280/640 下 270 併發打 256-waiter 全域閘 →
     `server_overloaded == 0`、飽和拒因全為 `queue_full`/`wait_timeout`。
- 自家三個熱重載測試的policy factory補上顯式 `280/640` 預留
  （提案 §2 運轉姿態）；未動任何既有斷言。

## R2（P2）管線緩衝誤判為單一大幀 — commit `45f4ef7`

- `max_request_bytes` 改套「單一幀（含換行）」：先找換行再驗長度；
  無換行且超過上限才判過長（提案 §2:56 含換行、§7）。
- 每連線至多一枚在途 RPC：`inflight` 期間暫停讀取（selector
  unregister），回應寫完才派下一緩衝幀並自然回掛 READ（提案 §7）。
- 有界尾緩衝：上限 = 單幀上限 + 一個 recv 塊，超出即協定錯誤收線。
- 派工逐幀重計行時限（提案 §2:55「resets for each subsequent frame」）；
  長管線串行不再被「首行逾時」誤殺。
- 覆核修法中「unregister 以暫停讀取」在本機 Python 3.14 暴露第二個
  真缺陷：`selectors.get_key` 對未註冊 socket **拋 KeyError**（非回
  None），原同步段會炸掉主迴圈——已修（KeyError → 視為未註冊）。
  此點覆核環境（無 AF_UNIX）不可見。
- 真 daemon 驗收 `tests/test_r2_pipeline.py`（覆核點名四情境）：
  1. 聚合 >65536 的 250 張合法小幀一次送出 → 250 條回應全數有序送達；
  2. 65546 字节超大單幀 → `bad_request` + 收線；
  3. 慢 `acquire` 在途時管線 `health` → 嚴格串行（id 序 1,2）、無空轉；
  4. 配置 `max_request_bytes=1024` → 200B 幀管線過、1200B 單幀拒。

## T1 隨機證據強化 — commit `38999cc`

- C2 重複結帳：改「實際完成的首結成功＋重複拒」配對計數，
  每種子斷言 `> 0`（雙種子 0x1A05/0xD2A7 實測自然達標，未注入）。
- C4 epoch：每次政策改檔在**同一序列化鎖內**讀取並追蹤逐次 epoch，
  斷言全程每值 ≥ 前值（原只比首尾兩點）。
- 本地 HTTP fixture 一律 `shutdown()` + `server_close()` 雙關
  （`test_socket_randomized.py`、`conftest.py`；redirect/G12 兩檔原已雙關）。

## 修復後驗證（本機 Linux/WSL，覆核指定的收尾順序）

| 檢查 | 結果 |
|---|---|
| `tests/test_review_runtime_boundaries.py`（原檔一字未動） | **3 passed**（紅基線 2F/1P → 全綠） |
| `tests/test_r1_capacity.py` + `tests/test_r2_pipeline.py`（真 AF_UNIX） | 6 passed（R1 重跑兩回 9.59s/9.09s 穩定） |
| 真 socket 偽隨機（強化後） | 2 passed |
| 全量 `pytest tests/ -q`（Python 3.14.7） | **254 passed, 3 subtests passed**，daemon 殘留 0 |
| CI 3.11/3.13 | **終態綠**：`10c37e9`（含全部修復的最終樹）`test (3.11)`＋`test (3.13)` 雙 job completed/success。中途 `ff83ebd` 曾因「隨機配對覆蓋」在 CI 排程下紅（seed 0xD2a7 零配對）→ 改採覆核指定的另一解法：隨機動作前注入確定性配對（`10c37e9`），本地雙種子綠＋CI 綠 |

「implementation complete」標籤在 R1/R2 修復＋focused/full 綠之後回復
成立；`consolidated_h1` 原件 E2/§8 紅案的既有侷限繼續在驗收報告可見。

## 保留給 Ed / 後續

- 覆核提的「未来可允許容量足夠時的熱啟用（保留實際 effective 值）」
  屬新契約設計，覆核自身要求先明確定義並測試——**不擅自做**，維持
  現行「server 變更一律重啟」。
- 部署接線（各 profile 出口走 L0）仍屬後續段，需 Ed 准後另開。
