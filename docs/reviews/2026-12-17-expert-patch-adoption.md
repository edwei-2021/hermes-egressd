# H1-05 外部專家審查包採用決策記錄（2026-12-17）

- 專家包：`Hermes-H1-05-reference-code-2026-12-17.zip`（16 檔；
  `verify_package.py` → `Package integrity PASS (16 files)`；
  包內 `SHA256SUMS` 檔 sha256=`18c9d9ae86fbdd98a9aec7bb5d63ca82e4e64d167dd91241b383662f5cbfbac2`）。
- 專家基準：`e17921c`（本 repo public main）。我方落地基準：`12893fe`。
- 環境：WSL Linux、Python 3.14.7；kit 一律經 `run.py`／同環境注入
  `HERMES_REPO=<repo>` **＋** `PYTHONPATH=<repo>`（缺任一會假紅：
  `ModuleNotFoundError: egressd_client`、`KeyError: HERMES_REPO`）。
  種子 `0x1A05`、`0xD2A7`。合規：無任何測試打真實站點，一律
  `127.0.0.1` fixture 與 Unix socket 隔離場。
- 紀律：kit 原件 27 檔零改動（完整性閘）；所有對接走具名 adapted 副本。
  擁有者對 §8（重啟保守、不補停機水）之 2026-12-17 裁決維持不動。

## 逐簇裁決
| 專家簇 | 裁決 | 落地 |
|---|---|---|
| A：kit adapter 未給強制 StateStore（`support.py` 起 Governor 無 store → 我方 `misconfig` fail-closed 正確） | 採納「做具名 adapted 副本」；我方實作不動 | `scripts/prepare_review_spec.py` 產出 adapted spec（manifest PASS；原件紅綠分開報） |
| B：GEP 寫入 OSError 未收斂 → 啟動未 fail-closed | 採納 | 刀1：`statestore.append` OSError→`StateError(io)`＋`journal_ok=False`；`__main__` OSError→exit 3；reload io/corrupt 上抛（§197 exit 3） |
| C：journal `w` 被當成治理器單調鐘 → 重播憑空補水（P0） | 採納＋舊帳簿相容 shim | 刀1：移除 `store.clock` 覆寫；`_event_wall/_event_mono` 辨識「w 是 uptime」的舊帳簿（無法還原牆鐘者保守錨當下）；`rebase_startup` 移到換政策補水**前**；快照/截日誌後 fsync 目錄 |
| D：disable GEP 後倖存等待者未遣散 | 採納＋我方持鎖修正 | 刀2：`_cancel_gate_disabled_waiters` 自備 `with self._lock:`（RLock 可重入；未持鎖 notify 即引擎 A 同根雷，專家版會 `RuntimeError: cannot notify on un-acquired lock`，實測） |
| E1：300 idle connect `BlockingIOError` | 方向採納、根因修正 | 專家猜 worker 耗盡；實測根因＝`min(max_conn, socket.SOMAXCONN)`，WSL `SOMAXCONN`=128 封頂 backlog（核心 `net.core.somaxconn`=4096 非瓶頸）。探針：修前 `182/300 EAGAIN`→修後 `300/300`。刀2 後另加每輪批量 accept（≤128）防突發飢餓 |
| E2：oversized state 回覆仍 `KeyError: 'error'` | 採納「fixture 前提不成立」，**非**實作漏網 | 我方自行重算（非引用專家數字）：64 permits 的 state 回覆實測 **3,509 bytes < 4,096** 合法上限 → 伺服器不錯誤是正確行為；adapted fixture（3 桶 96 permits 推過 4 KiB）後 29/29 |
| 其他（retry_hint 不歸零、`isfinite`、非標準 JSON 常數拒絕、`older_ready` 反插隊、gate_state 同鐘＋牆鐘欄、容量重載需重啟、client `retry_after_s`、shutdown begin/finish＋§9 drain 2s＋中斷出口 4、close 失敗上抛） | 全採納 | 刀2/刀3 |

## 我方偏離專家的修正（各有實據）
1. **容量重載比對基準**：專家只寫了「server 段不同→`restart_required`」；直接比
   effective 段會把「啟用閘」誤判成改容量（推導預設依 `egress_gate` 開關在
   `64/128 ↔ 280/640` 變形；探針實測 `DIFF max_connections 128 vs 640`、
   `gate enabled after reload: False`）。刀3 改用 `policy.explicit_server()`
   （只看使用者顯式寫入的 server 段）→ `tests/test_staged_reload.py` 兩案轉綠。
2. **遣散持鎖**：見 D 簇。
3. **backlog**：`backlog = self.max_conn`，真實上限交核心依 `net.core.somaxconn`
   夾取；不拿編譯期常數封頂。

## 公平紅綠表（同環境注入；跑批腳本留 scratch，命令見 HANDOFF 檔）
| 場 | 基準 `12893fe` | 最終樹 |
|---|---|---|
| repo `pytest -q tests` | 197 passed | **208 passed, 3 subtests**（exit 0；含專家 11 案） |
| kit 原件 `tests_spec`（29） | `Ran 29 … failures=4, errors=8` | **4 紅＝3 adapter 案＋E2 fixture 案（皆測試端）** |
| **adapted spec（29）** | — | **`Ran 29 … OK`（exit 0）** |
| kit 原件 `tests_gate`（14） | `failures=1, errors=5` | 6 紅＝5 adapter 案＋§8 裁決案（預期紅，`ADAPTATION.md` 第 3 條） |
| adapted `legacy`（14） | 13/14 | **14/14 PASS** ×2 連跑 |
| kit `selfcheck`／`repository`／`independent_l0` | PASS | PASS（0.208s／167.548s／4.332s；`final_kit_all.log`）。原件 `consolidated_h1` 紅單恰為 `test_oversized…`（E2 fixture）＋`test_two_thousand…`（×2 種子）＋`test_valid_reload…`（adapter）；原件 `partial_h1_legacy` 紅單＝5 adapter ERROR＋§8 裁決案 FAIL（預期） |

## 已知未結案
- 時序抖動：`test_waiter_wakes_when_credit_arrives_before_reaper_tick` 在外部
  GPU 工作（Strata/LM Studio）搶 CPU 時出現過 1 次 `waited_s 1.958` 假紅；
  單案 3 連綠＋批次 2 連綠。列觀察，不改代碼規避。
- G01–G12 自家正式案、雙 Python CI、真實 socket 偽隨機长跑：下一步。
- CI 於本記錄 commit 後查證並記錄 run id。
