# conformance/ — 外部獨立合規閘（vendored）

## 來源與可重現性

- 交付方式：Ed 2026-12-16 經 Telegram 送來
  `Hermes-H1-05-Consolidated-Testkit-2026-12-16.zip`（本目錄同名檔）。
- 外層 ZIP sha256：
  `d8b8cc567535463ec067a98d7306485c5981a2cb855b936eb1d55cf33ebd3f73`
- -kit 自帶 `SHA256SUMS` 27 檔，入庫時逐檔驗證 **27/27 吻合**（清單見
  `MANIFEST-sha256.txt`，含每檔 sha256）。
- 本目錄即取得路徑：任何人在 repo 內可直接重跑，無需外部來源。
  此即提案 §11「Vendor independent conformance sources and their
  SHA-256 manifest or provide another reproducible, verified
  acquisition path」之履行。
- 前一版 `Hermes-H1-05-Complete-Handoff`（含 PARTIAL-TESTKIT 14 案）
  已被本 consolidated 版完整取代，不再入庫。

## 內容

- `hermes-h1-05-consolidated-testkit/` — 外部測試包原始碼（未改一字）：
  - `l0_tests/` 獨立 L0 模型閘 12 案（不信任引擎帳簿、獨立信用參考）
  - `tests_gate*/` H1 partial 14 案（legacy）
  - `tests_spec/` G01–G12 正式案 29 案（真實 UDS＋固定種子偽隨機
    `0x1a05`/`0xd2a7`＋故障注入 sitecustomize）
  - `run.py` 六模式：verify / selfcheck / baseline / legacy / spec / all

## 用法

    cd conformance
    ../.venv/bin/python hermes-h1-05-consolidated-testkit/run.py \
        --mode all --repo <乾淨 checkout>

## 與本倉測試的關係

- 提案 §12 合併門檻：repo 全綠 **且** 本包各階段全綠，才算 H1 結案；
  「A pass of the original 62- or 92-case suite alone is not H1
  acceptance.」
- 本包對 repo 只讀；引擎若不合規以紅燈表示，禁止改包放水
  （README：不可弱化 oracle）。
- 入庫至今引擎側修正（各自獨立 commit、附紅綠對照）：
  1. 開機重播未持鎖 → notify 崩潰（`9fc30de`）
  2. clock 預設 def 期綁死 → 外部假鐘注入失效回歸（`d016fd2`）

## 執行結果

各階段最新結果存 `h1-test-results/`（本機重跑产物，不入庫；
最終收證以 commit 訊息與 `docs/IMPLEMENT-h1-05.md` 紅綠表為準）。
