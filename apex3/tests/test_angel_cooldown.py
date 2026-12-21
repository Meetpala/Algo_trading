"""Regression test for the Angel One re-auth cooldown window.

The bug this pins: the cooldown was measured from machine uptime zero, so a
process that started inside the machine's first minute skipped its first
self-heal. The fix starts the stamp as "never attempted" and measures the 60s
window from the last attempt.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from apex3.broker import hybrid_adapter
from apex3.broker.hybrid_adapter import HybridBrokerAdapter


@pytest.fixture
def fake_clock(monkeypatch):
    """Replace time.monotonic in the adapter module with a clock we control."""
    now = {"t": 1_000.0}
    monkeypatch.setattr(hybrid_adapter.time, "monotonic", lambda: now["t"])
    return now


def _adapter():
    provider = MagicMock()
    provider.is_session_valid.return_value = False
    provider.authenticate.return_value = False
    execution = MagicMock()
    execution.is_session_valid.return_value = True
    return HybridBrokerAdapter(data_provider=provider, execution_broker=execution), provider


def test_first_check_self_heals_immediately_even_on_a_fresh_machine(fake_clock):
    """A process booting at uptime 1s must still attempt the first self-heal."""
    adapter, provider = _adapter()

    # The first session check is the one that self-heals. With the old
    # uptime-based stamp this attempt was skipped whenever the machine was young.
    adapter.is_session_valid()

    assert provider.authenticate.call_count == 1
    assert adapter._last_angel_reauth_attempt == pytest.approx(fake_clock["t"])


def test_second_attempt_waits_out_the_sixty_second_cooldown(fake_clock):
    adapter, provider = _adapter()
    adapter.is_session_valid()
    assert provider.authenticate.call_count == 1

    # Immediately after: inside the cooldown, so no new attempt.
    adapter.is_session_valid()
    assert provider.authenticate.call_count == 1

    # 59 seconds later: still inside the window.
    fake_clock["t"] += 59.0
    adapter.is_session_valid()
    assert provider.authenticate.call_count == 1

    # Past 60 seconds: the cooldown expires and the next check tries again.
    fake_clock["t"] += 2.0
    adapter.is_session_valid()
    assert provider.authenticate.call_count == 2

    # And the stamp moves to the latest attempt, not the first one.
    assert adapter._last_angel_reauth_attempt == pytest.approx(fake_clock["t"])
