"""Offline proxy lifecycle tests: no encrypted filesystem or real SSH dependencies."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from src.provider.proxy import EgressUnavailable
from src.provider.raccoon import proxy_service as mod
from src.provider.raccoon.client import RaccoonClient
from src.provider.raccoon.proxy_service import (
    RaccoonProxyConfig,
    RaccoonProxyError,
    RaccoonProxyService,
    SshSocksTunnel,
)

SSH = {"mode": "ssh", "ssh_host": "host.invalid", "ssh_password": "test-secret"}
HTTP = {"mode": "http", "scheme": "http", "host": "proxy.invalid"}


class MemoryStore:
    def __init__(self, config=None):
        self.config = config or RaccoonProxyConfig()
        self.writes = []
        self.fail = False

    def load(self):
        return self.config

    def save(self, config):
        if self.fail:
            raise OSError("disk failure")
        self.config = config
        self.writes.append(config)


class Tunnel:
    def __init__(self, *args):
        self.args = args
        self.local_port = None
        self.host_fingerprint = "SHA256:" + "A" * 43
        self.starts = self.repairs = self.closes = 0
        self.failure = None
        self.entered = self.release = None

    @property
    def proxy_url(self):
        return f"socks5h://127.0.0.1:{self.local_port}" if self.local_port else None

    def _work(self):
        if self.entered is not None:
            self.entered.set()
            assert self.release.wait(5)
        if self.failure is not None:
            raise self.failure

    def start(self):
        self.starts += 1
        self._work()
        self.local_port = 45123

    def repair(self):
        self.repairs += 1
        self._work()

    def close(self):
        self.closes += 1
        self.local_port = None

    def is_alive(self):
        raise AssertionError("Getter/status must not inspect SSH transport")


def service(config=None, **kwargs):
    tunnels = []

    def factory(*args):
        tunnel = Tunnel(*args)
        tunnels.append(tunnel)
        return tunnel

    return RaccoonProxyService(MemoryStore(config), tunnel_factory=factory, **kwargs), tunnels


def test_getter_snapshot_ignores_slow_state_lock_and_dead_transport():
    svc, tunnels = service(env_proxy="http://environment.invalid")
    svc.save(SSH)
    tunnel = tunnels[0]
    tunnel.failure = RaccoonProxyError("SSH authentication failed")
    entered, release = threading.Event(), threading.Event()

    def hold_lock():
        with svc._lock:
            entered.set()
            assert release.wait(5)

    with ThreadPoolExecutor() as pool:
        work = pool.submit(hold_lock)
        assert entered.wait(5)
        try:
            assert svc.override_proxy() == tunnel.proxy_url
            assert svc.effective_proxy() == tunnel.proxy_url
        finally:
            release.set()
        work.result(5)
    assert tunnel.starts == 1 and tunnel.repairs == 0
    assert svc.status()["runtime"]["tunnel_alive"] is True
    svc.maintain()
    assert svc.status()["runtime"]["tunnel_alive"] is False
    assert svc.override_proxy() == tunnel.proxy_url
    svc.stop()


def test_missing_explicit_ssh_route_fails_closed_and_off_falls_back():
    svc, tunnels = service(RaccoonProxyConfig(**SSH), env_proxy="http://environment.invalid")
    client = RaccoonClient(proxy="http://environment.invalid", proxy_resolver=svc.override_proxy)
    for getter in (svc.override_proxy, svc.effective_proxy, client._effective_proxy):
        with pytest.raises(EgressUnavailable) as raised:
            getter()
        assert raised.value.retry_after >= 1
        assert raised.value.code == "egress_unavailable"
        assert raised.value.kind().value == "network"
        assert raised.value.proxy == "raccoon-managed-ssh"
        assert "test-secret" not in str(raised.value) and "host.invalid" not in str(raised.value)
    assert not tunnels
    svc.save({"mode": "off"})
    assert svc.override_proxy() is None
    assert svc.effective_proxy() == "http://environment.invalid"
    assert client._effective_proxy() == "http://environment.invalid"


@pytest.mark.parametrize("change", [
    {"ssh_password": "new-secret"}, {"ssh_fingerprint": "SHA256:" + "B" * 43},
    {"password": "unused-secret"},
])
def test_complete_same_config_noop_and_secret_changes(change):
    changes = []
    svc, tunnels = service(on_change=lambda: changes.append(True), probe_fn=lambda *_: {"ok": True})
    svc.save(SSH)
    svc.test({"mode": "off"})
    last = svc.status()["runtime"]["last_test"]
    generation = svc._generation
    svc.save({"ssh_password": "", "has_ssh_password": True})
    svc.save(svc.store.config.model_dump())
    assert len(svc.store.writes) == len(changes) == len(tunnels) == 1
    assert tunnels[0].starts == 1 and tunnels[0].closes == 0
    assert svc._generation == generation
    assert svc.status()["runtime"]["last_test"] is last
    svc.save(change)
    assert len(tunnels) == len(svc.store.writes) == len(changes) == 2
    assert tunnels[0].closes == 1
    svc.stop()


def test_failed_save_and_persistence_keep_old_listener_without_restart():
    svc, tunnels = service()
    svc.save(SSH)
    old, old_route = tunnels[0], svc._route

    def failed_factory(*args):
        tunnel = Tunnel(*args)
        tunnel.failure = RaccoonProxyError("SSH authentication failed")
        tunnels.append(tunnel)
        return tunnel

    svc._tunnel_factory = failed_factory
    with pytest.raises(RaccoonProxyError):
        svc.save({"ssh_host": "changed.invalid"})
    assert tunnels[-1].closes == 1
    assert svc._route is old_route and svc._tunnel is old
    assert old.starts == 1 and old.closes == 0
    svc.store.fail = True
    with pytest.raises(OSError):
        svc.save(HTTP)
    assert svc._route is old_route and svc._config.ssh_host == "host.invalid"
    svc.store.fail = False
    svc.save(HTTP)
    assert old.closes == 1
    assert svc.override_proxy() == "http://proxy.invalid:1080"
    svc.stop()
    with pytest.raises(RaccoonProxyError, match="关闭"):
        svc.save({})
    with pytest.raises(EgressUnavailable):
        svc.override_proxy()


@pytest.mark.parametrize("shutdown", [False, True])
def test_old_generation_start_cannot_publish_after_save_or_shutdown(shutdown):
    svc, tunnels = service(RaccoonProxyConfig(**SSH))
    entered, release = threading.Event(), threading.Event()

    def factory(*args):
        tunnel = Tunnel(*args)
        tunnel.entered, tunnel.release = entered, release
        tunnels.append(tunnel)
        return tunnel

    svc._tunnel_factory = factory
    with ThreadPoolExecutor() as pool:
        work = pool.submit(svc.start)
        assert entered.wait(5)
        svc.maintain()  # At most one maintenance operation.
        if shutdown:
            svc.stop()
        else:
            svc.save(HTTP)
        release.set()
        work.result(5)
    assert tunnels[0].closes == 1 and svc._tunnel is None
    assert not svc.status()["runtime"]["tunnel_alive"]
    if shutdown:
        with pytest.raises(EgressUnavailable):
            svc.override_proxy()
        svc.start()
        assert len(tunnels) == 1
    else:
        assert svc.override_proxy() == "http://proxy.invalid:1080"


def test_shutdown_rejects_late_save_candidate():
    svc, tunnels = service()
    entered, release = threading.Event(), threading.Event()

    def factory(*args):
        tunnel = Tunnel(*args)
        tunnel.entered, tunnel.release = entered, release
        tunnels.append(tunnel)
        return tunnel

    svc._tunnel_factory = factory
    with ThreadPoolExecutor() as pool:
        work = pool.submit(svc.save, SSH)
        assert entered.wait(5)
        svc.stop()
        release.set()
        with pytest.raises(RaccoonProxyError, match="关闭"):
            work.result(5)
    assert tunnels[0].closes == 1 and not svc.store.writes


def test_backoff_sanitization_recovery_and_pool_url_stability(monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])
    svc, tunnels = service(RaccoonProxyConfig(**SSH))
    first = Tunnel()
    first.failure = OSError("secret-containing http://user:password@host.invalid")
    svc._tunnel_factory = lambda *_: first
    svc.start()
    assert first.closes == 1
    assert svc.status()["runtime"]["last_error"] == "SSH 连接失败：OSError"
    assert svc._retry_at == 11.0
    svc.maintain()
    assert first.starts == 1
    clock[0] = 11.0
    first.failure = None
    svc.maintain()
    assert svc._backoff == mod.MAINTENANCE_INTERVAL
    client = RaccoonClient(proxy_resolver=svc.override_proxy)
    before = client._stream
    svc.maintain()
    assert first.repairs == 1 and client._stream is before
    first.failure = RaccoonProxyError("SSH authentication failed")
    for _ in range(8):
        clock[0] += 100
        svc.maintain()
    assert svc._backoff == mod.MAINTENANCE_MAX_BACKOFF
    assert len(client._pools) == 1 and not tunnels
    svc.stop()


@pytest.mark.parametrize("switch", [False, True])
def test_late_repair_does_not_overwrite_new_route_or_revive_closed_service(switch):
    svc, tunnels = service()
    svc.save(SSH)
    old = tunnels[0]
    old.entered, old.release = threading.Event(), threading.Event()
    with ThreadPoolExecutor() as pool:
        work = pool.submit(svc.maintain)
        assert old.entered.wait(5)
        if switch:
            svc.save(HTTP)
        else:
            svc.stop()
        old.release.set()
        work.result(5)
    assert svc._tunnel is None
    assert old.closes >= 1
    if switch:
        assert svc.override_proxy() == "http://proxy.invalid:1080"
    else:
        with pytest.raises(EgressUnavailable):
            svc.override_proxy()


def test_generation_changed_by_failed_save_retains_original_tunnel():
    svc, tunnels = service()
    svc.save(SSH)
    old = tunnels[0]
    old.entered, old.release = threading.Event(), threading.Event()
    svc.store.fail = True
    with ThreadPoolExecutor() as pool:
        work = pool.submit(svc.maintain)
        assert old.entered.wait(5)
        with pytest.raises(OSError):
            svc.save(HTTP)
        old.release.set()
        work.result(5)
    assert old.closes == 0 and svc._tunnel is old
    old.entered = None
    svc.stop()


def test_tunnel_closed_and_connect_finishing_after_close_do_not_revive():
    tunnel = SshSocksTunnel("host.invalid", 22, "root", "secret")
    tunnel.close()
    with pytest.raises(RaccoonProxyError, match="关闭"):
        tunnel.repair()
    assert tunnel._ssh is None
    tunnel = SshSocksTunnel("host.invalid", 22, "root", "secret")
    closed = []
    client = SimpleNamespace(close=lambda: closed.append(True))

    def finish_after_close():
        tunnel._closed.set()
        return client

    tunnel._connect_ssh_unlocked = finish_after_close
    with pytest.raises(RaccoonProxyError, match="关闭"):
        tunnel.start()
    assert closed == [True] and tunnel._ssh is None and tunnel.proxy_url is None


def test_constructor_failure_is_sanitized_and_retried_without_route():
    svc, _ = service(RaccoonProxyConfig(**SSH))

    def fail_factory(*_):
        raise OSError("sensitive constructor detail")

    svc._tunnel_factory = fail_factory
    svc.maintain()
    assert svc.status()["runtime"]["last_error"] == "SSH 连接失败：OSError"
    with pytest.raises(EgressUnavailable):
        svc.override_proxy()
    svc.stop()


def test_noop_preserves_last_error_without_implicitly_repairing():
    svc, tunnels = service()
    svc.save(SSH)
    tunnels[0].failure = RaccoonProxyError("SSH authentication failed")
    svc.maintain()
    before = svc.status()
    svc.save({})
    assert svc.status() == before
    assert len(svc.store.writes) == 1 and tunnels[0].repairs == 1
    svc.stop()


def test_real_transport_repair_keeps_listener_and_local_pool_url():
    tunnel = SshSocksTunnel("host.invalid", 22, "root", "secret")
    tunnel.local_port = 45123
    listener = object()
    tunnel._server = listener
    url = tunnel.proxy_url
    closed = []
    old = SimpleNamespace(
        get_transport=lambda: SimpleNamespace(is_active=lambda: False),
        close=lambda: closed.append("old"),
    )
    transport = SimpleNamespace(is_active=lambda: True)
    client = SimpleNamespace(get_transport=lambda: transport)
    tunnel._ssh = old
    tunnel._connect_ssh_unlocked = lambda: client
    tunnel.repair()
    assert closed == ["old"] and tunnel._ssh is client
    assert tunnel._server is listener and tunnel.proxy_url == url
    tunnel.repair()
    assert closed == ["old"]
