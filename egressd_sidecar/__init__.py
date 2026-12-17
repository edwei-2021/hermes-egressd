"""L0-governed browser sidecar — 官方實作（P5，12-17 開工）。

來源：本包四模組自 `reference/p5-sidecar-20261217/egressd_sidecar/`（專家
參考包）原樣落地，經 `tests/test_sidecar_governor.py`（真 egressd daemon 整合
12 案）與專家原 14 案雙重驗證零漂移。CDP 適配器（真瀏覽器 `Fetch.requestPaused`
→ PairingLedger）由我方撰寫，見 `cdp.py`（A2 刀）。契約正典：SPEC §13 v2。

These components are repository-independent. A verified pre-network Chromium
interceptor must call PairingLedger before allowing each request to leave.
"""

from .governor import AcquireUncertain, GovernorDenied, GovernorProtocolError, UnixGovernor
from .ledger import PairingLedger, PairingError
from .proxy import AuthenticatedProxy, SessionRegistry

__all__ = ["AcquireUncertain", "GovernorDenied", "GovernorProtocolError",
           "UnixGovernor", "PairingLedger", "PairingError",
           "AuthenticatedProxy", "SessionRegistry"]
