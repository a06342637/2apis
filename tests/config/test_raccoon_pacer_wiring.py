"""小浣熊 strict 起点间隔 / 独立窗口配置保持兼容且支持实时热更。"""

import pytest
from pydantic import ValidationError

from src.main import build_app
from src.runtime_settings import HOT_BY_KEY, InvalidSetting, RuntimeSettings, parse_value
from tests.helpers.auth import isolated_settings, settings_with
from tests.helpers.stores import MemoryStore


def test_raccoon_window_defaults_preserve_existing_deployments_and_env_aliases():
    settings = settings_with()
    assert settings.raccoon_max_concurrency == 2
    assert settings.raccoon_chat_min_interval == 0
    assert settings.raccoon_request_window_seconds == 0
    assert settings.raccoon_max_requests_per_window == 6
    configured = settings_with(RACCOON_REQUEST_WINDOW_SECONDS=60,
                               RACCOON_MAX_REQUESTS_PER_WINDOW=6)
    assert configured.raccoon_request_window_seconds == 60
    assert configured.raccoon_max_requests_per_window == 6


@pytest.mark.parametrize("key", [
    "raccoon_request_window_seconds", "raccoon_max_requests_per_window",
])
def test_raccoon_window_rejects_negative_env_and_hot_values(key):
    with pytest.raises(ValidationError):
        settings_with(**{key.upper(): -1})
    with pytest.raises(InvalidSetting):
        parse_value(key, "-1")


def test_raccoon_window_settings_hot_parse_reset_and_group():
    runtime = RuntimeSettings(settings_with(), MemoryStore())
    for key, value in (("raccoon_request_window_seconds", 60),
                       ("raccoon_max_requests_per_window", 6)):
        assert HOT_BY_KEY[key].group == "raccoon_account"
        assert parse_value(key, str(value)) == value
        runtime.set(key, value)
    assert runtime.raccoon_request_window_seconds == 60
    assert runtime.raccoon_max_requests_per_window == 6
    runtime.set("raccoon_request_window_seconds", 0)
    runtime.set("raccoon_max_requests_per_window", 0)
    assert runtime.raccoon_request_window_seconds == runtime.raccoon_max_requests_per_window == 0
    runtime.set("raccoon_request_window_seconds", None)
    runtime.set("raccoon_max_requests_per_window", None)
    assert runtime.raccoon_request_window_seconds == 0
    assert runtime.raccoon_max_requests_per_window == 6


async def test_raccoon_wiring_strict_start_only_and_production_policy_hot_update(tmp_path):
    app = build_app(isolated_settings(tmp_path))
    services = app.state.services
    pacer = services.registry["raccoon"].pacer
    try:
        assert pacer.allow_concurrent and pacer.strict_start_interval
        assert pacer.max_concurrency == 2
        assert pacer.min_seconds == pacer.max_seconds == pacer.window_seconds == 0
        assert pacer.max_requests_per_window == 6
        for name, provider in services.registry.items():
            other = getattr(provider, "pacer", None)
            if name != "raccoon" and other is not None:
                assert not other.strict_start_interval
        services.settings.set("raccoon_chat_min_interval", 3)
        services.settings.set("raccoon_max_concurrency", 1)
        services.settings.set("raccoon_request_window_seconds", 60)
        services.settings.set("raccoon_max_requests_per_window", 6)
        assert pacer.min_seconds == pacer.max_seconds == 3
        assert pacer.max_concurrency == 1
        assert pacer.window_seconds == 60 and pacer.max_requests_per_window == 6
        services.settings.set("raccoon_request_window_seconds", 0)
        services.settings.set("raccoon_max_requests_per_window", 0)
        assert pacer.window_seconds == pacer.max_requests_per_window == 0
        assert pacer.max_concurrency == 1 and pacer.min_seconds == 3
    finally:
        for provider in services.registry.values():
            await provider.aclose()
