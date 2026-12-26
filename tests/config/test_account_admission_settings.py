"""Account admission limits are independent hot settings, never upstream quotas."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.config import Settings
from src.runtime_settings import HOT_BY_KEY, InvalidSetting, RuntimeSettings
from tests.helpers.constants import SECRET


class MemoryStore:
    def __init__(self):
        self.rows = {}

    def load(self):
        return dict(self.rows)

    def set(self, key, value, now=None):
        self.rows[key] = value

    def delete(self, key):
        self.rows.pop(key, None)


def test_admission_defaults_are_independent_and_hot_values_apply():
    settings = Settings(_env_file=None, APP_SECRET=SECRET)
    store = MemoryStore()
    runtime = RuntimeSettings(settings, store)
    assert runtime.account_admission_timeout_seconds == 60
    assert runtime.account_admission_max_queued_requests == 32
    original_resources = (runtime.resource_max_active_requests, runtime.resource_input_budget_mb)
    runtime.set("account_admission_timeout_seconds", 12.5)
    runtime.set("account_admission_max_queued_requests", 8)
    assert runtime.account_admission_timeout_seconds == 12.5
    assert runtime.account_admission_max_queued_requests == 8
    assert (runtime.resource_max_active_requests, runtime.resource_input_budget_mb) == (
        original_resources)
    runtime.reset("account_admission_timeout_seconds")
    runtime.reset("account_admission_max_queued_requests")
    assert runtime.account_admission_timeout_seconds == 60
    assert runtime.account_admission_max_queued_requests == 32
    assert store.rows == {}


@pytest.mark.parametrize("key,value", [
    ("account_admission_timeout_seconds", -1),
    ("account_admission_timeout_seconds", 301),
    ("account_admission_max_queued_requests", -1),
    ("account_admission_max_queued_requests", 257),
])
def test_invalid_admission_config_is_rejected_before_storage(key, value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, APP_SECRET=SECRET, **{key: value})
    store = MemoryStore()
    runtime = RuntimeSettings(Settings(_env_file=None, APP_SECRET=SECRET), store)
    with pytest.raises(InvalidSetting):
        runtime.set(key, value)
    assert store.rows == {}


@pytest.mark.parametrize("key,value", [
    ("account_admission_timeout_seconds", 0),
    ("account_admission_timeout_seconds", 300),
    ("account_admission_max_queued_requests", 0),
    ("account_admission_max_queued_requests", 256),
])
def test_admission_boundaries_and_metadata_are_explicit(key, value):
    runtime = RuntimeSettings(Settings(_env_file=None, APP_SECRET=SECRET), MemoryStore())
    runtime.set(key, value)
    assert getattr(runtime, key) == value
    spec = HOT_BY_KEY[key]
    assert spec.group == "resources"
    assert spec.env_name == key.upper()
    snapshot = next(item for item in runtime.snapshot() if item["key"] == key)
    assert snapshot["value"] == value
    assert snapshot["overridden"] is True
