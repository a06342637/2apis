"""Local account wait errors are controlled failures, never account penalties."""
from __future__ import annotations

import pytest

from src.engine.admission import AccountQueueFull, AccountQueueTimeout
from src.engine.executor import _stream_error_type
from src.stats.collector import CONTROLLED_ERROR_TYPES, StatsCollector, _normalize_error_type


@pytest.mark.parametrize("failure", [AccountQueueFull, AccountQueueTimeout])
def test_account_queue_errors_are_registered_without_leaking_details(memory_repo, failure):
    error = failure()
    assert error.status_code == 503
    assert _stream_error_type(error) == error.error_code
    assert error.error_code in CONTROLLED_ERROR_TYPES
    assert _normalize_error_type(error.error_code) == error.error_code
    _credentials, db = memory_repo
    collector = StatsCollector(db)
    collector.record(username="u", provider="miora", model="m", ok=False,
                     error_type=error.error_code)
    row = db.connect().execute("SELECT error_type FROM usage_events").fetchone()
    assert row["error_type"] == error.error_code
    assert collector.error_totals() == [("miora", error.error_code, 1)]
