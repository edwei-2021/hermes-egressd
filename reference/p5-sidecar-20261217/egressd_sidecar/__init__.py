"""Reference components for an L0-governed browser sidecar.

These components are repository-independent. A verified pre-network Chromium
interceptor must call PairingLedger before allowing each request to leave.
"""

from .governor import AcquireUncertain, GovernorDenied, GovernorProtocolError, UnixGovernor
from .ledger import PairingLedger, PairingError
from .proxy import AuthenticatedProxy, SessionRegistry

__all__ = ["AcquireUncertain", "GovernorDenied", "GovernorProtocolError",
           "UnixGovernor", "PairingLedger", "PairingError",
           "AuthenticatedProxy", "SessionRegistry"]
