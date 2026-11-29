"""The names a caller may replace on `proc_lib.core`, and the late-bound handle that reads them."""

from __future__ import annotations

import time

from proc_lib import core, corelink


def test_the_defaults_are_a_real_clock_and_the_documented_kill_timing():
    assert abs(core.now() - time.time()) < 5
    assert core.KILL_GRACE_SECONDS == 10.0
    assert core.KILL_DRAIN_POLLS == 50
    assert core.SCOPE_OK in (None, True, False)


def test_the_handle_reads_and_writes_the_attributes_of_core(monkeypatch):
    monkeypatch.setattr(core, "now", core.now)
    assert corelink.core.BASE == core.BASE
    corelink.core.now = lambda: 123.0
    assert core.now() == 123.0
