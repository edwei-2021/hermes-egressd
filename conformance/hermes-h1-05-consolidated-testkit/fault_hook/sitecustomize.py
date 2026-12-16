"""Optional subprocess-only GEP fault injector (故障注入).

Python imports sitecustomize at interpreter startup when this directory is on
PYTHONPATH. The target repository files remain untouched. The hook is inert
unless HERMES_FAULT_GEP_STAGE is set; it fires only on the requested epoch.

The four modes isolate journal boundaries: before write, torn last line,
complete append followed by a reported failure, and a hard process kill just
after complete append. The outer test inspects process exit/restart behavior.
"""
from __future__ import annotations

import errno
import os


stage = os.environ.get("HERMES_FAULT_GEP_STAGE")
if stage:
    from egressd import statestore

    original_append = statestore.StateStore.append
    target_epoch = int(os.environ.get("HERMES_FAULT_EPOCH", "2"))
    armed = True

    def injected_append(self, kind, **fields):
        global armed
        if armed and kind == "G" and fields.get("epoch") == target_epoch:
            armed = False  # a retry must not inject a second fault
            if stage == "before":
                raise OSError(errno.ENOSPC, "injected before GEP append")
            if stage == "mid":
                # The intentionally missing newline mimics a torn JSONL
                # record. Its intent marker must distinguish it from the
                # ordinary high-frequency torn-tail recovery rule.
                self.seq += 1
                self._journal().write(
                    '{"s":' + str(self.seq) + ',"t":"G","epoch":')
                self._journal().flush()
                raise OSError(errno.ENOSPC, "injected torn GEP")
            result = original_append(self, kind, **fields)
            if stage == "after":
                raise OSError(errno.EIO, "injected after complete GEP")
            if stage == "kill_after":
                os._exit(77)  # deliberately bypass Python cleanup
            raise RuntimeError(f"unsupported fault stage: {stage}")
        return original_append(self, kind, **fields)

    statestore.StateStore.append = injected_append

if os.environ.get("HERMES_FAULT_SNAPSHOT") == "1":
    # This hook fires only on final snapshot, after ordinary serving has
    # started. A shutdown that reports exit 0 despite this injected I/O error
    # would falsely claim a durable, successfully drained state.
    from egressd import statestore

    def failing_snapshot(self, gov):
        raise OSError(errno.EIO, "injected final snapshot failure")

    statestore.StateStore.final_snapshot = failing_snapshot
