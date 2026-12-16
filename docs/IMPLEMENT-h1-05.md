# H1-05 實作狀態板（依整合提案 §12 六步）

紀律：一步一個或多個 commit；**一案一 commit＝一跑全量**；逐案先紅後綠（紅證據＝失敗案名＋種子，記於本檔）；CI 綠才進下一步；PR 不累積（直推 main）。
合併門檻（提案 §12 定案）：repo 全量（報 CI 實數）＋ L0 合規包 12 ＋ H1 新案（G01–G12＋偽隨機）＋外部 partial kit 14 續跑全綠；雙 Python；固定種子、失敗印種子。

| 步 | 內容 | 產出物 | 狀態 |
|---|------|--------|------|
| 1 | 公開契約：SPEC v0.4／`l0.2`（§4.9∕§6.7∕§7∕§8∕§9∕§10∕§12）＋DESIGN v5 採納收斂 | `docs/SPEC.md` v0.4、`docs/DESIGN-global-gate.md` v5、本檔 | ☐ 進行中（本 commit） |
| 2 | 狀態層：完整 GEP 套用、intent 檔六態開機矩陣、保守 rebase、定點精度、`l0.1→l0.2` 快照遷移、`(name,generation)` 退役帳簿 | `statestore.py`、遷移器、`tests/test_state_gate.py` | ☐ |
| 3 | 調度器：等待者狀態機、有界 pass（64∕512）、持久 active visit、不合格丟棄餘額、Condition 喚醒、future-only 計時、deadline 全堆 | `core.py`、`tests/test_global_gate.py`（G01–G06…） | ☐ |
| 4 | 服務面：免緒 selector 預准入、工作緒池劃分、首行∕大小限制、`server_overloaded`、優雅關機排空→**exit 4** | `server.py`、`__main__.py`、systemd 檔 | ☐ |
| 5 | 政策∕驗證器：`egress_gate`∕`server` 全表∕嚴格 int∕桶名字串∕啟用閘需 state-dir；熱重載 staged（intent→GEP fsync→可見轉換） | `policy.py`、`__main__.py`、IF 系列案 | ☐ |
| 6 | 客戶端∕收斂：`EgressAcquireUncertain`、`gate_state()` 助手、映射表、vendored `conformance/`＋sha256、偽隨機模型閘（≥2 種子×≥2000 動作）、最終案數∕種子公布 | `egressd_client.py`、`conformance/`、`tests/test_gate_randomized.py` | ☐ |

## 紅綠證據登記（逐案）
（每一步完成時登記：案名｜紅＝失敗輸出摘要＋種子｜綠＝commit∕CI run。空表＝尚未開工實作。）

## 已知偏差∕自訂決定
1. 排空逾時退出碼＝**4**（提案留白，Hermes 拍板；`SuccessExitStatus` 維持 `2 3`）。
2. 其餘零偏離（採納紀錄：`docs/reviews/2026-12-16-h1-05-adoption-note.md`）。
