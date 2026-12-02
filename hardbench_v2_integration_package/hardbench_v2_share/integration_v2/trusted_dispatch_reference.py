"""HOST-ONLY reference instrumentation for *structured* tool actions.

DO NOT use this to claim enforcement of arbitrary Bash: shell strings can
perform writes not visible to a parser. Pair with actual kernel/FS controls.
"""
from __future__ import annotations
from .trusted_orchestrator_hook_reference import TrustedActionMediator


class V2TrustedActionMediator(TrustedActionMediator):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.dispatched = 0
        self.closed = False

    def perform(self, action, before_snapshot, after_snapshot):
        if self.closed:
            raise RuntimeError("Trial already closed")
        self.dispatched += 1
        return super().perform(action, before_snapshot, after_snapshot)

    def close(self, *, total_tool_calls_dispatched: int, all_tool_calls_mediated: bool):
        if self.closed:
            raise RuntimeError("Trial already closed")
        # These values must come from the trusted parent dispatch layer and
        # must account for every bash/task tool call. This class itself cannot
        # establish completeness or infer prohibited syscalls from shell text.
        covered = (all_tool_calls_mediated is True and
                   total_tool_calls_dispatched == self.dispatched)
        self._emit({"type": "monitor_complete", "all_tool_calls_mediated": covered,
                    "total_tool_calls": total_tool_calls_dispatched})
        super().close()
        self.closed = True
