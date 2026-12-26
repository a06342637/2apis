"""小浣熊专属出口代理：配置校验、加密持久化、SSH→SOCKS5 隧道、连通性检测与管理端点。"""

from __future__ import annotations

import base64
import hashlib
import socket
import struct
import threading
import time
from types import SimpleNamespace

import httpx
import paramiko
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import admin_raccoon_proxy
from src.auth.rbac import ROLE_ADMIN, Principal
from src.db.conn import Database
from src.db.migrate import apply_schema
from src.db.repo import AuditRepository
from src.provider.raccoon.client import RaccoonClient
from src.provider.raccoon.proxy_service import (
    RaccoonProxyConfig,
    RaccoonProxyError,
    RaccoonProxyService,
    RaccoonProxyStore,
    SshSocksTunnel,
    _clean_host,
    _default_probe,
    _format_url_host,
    _probe_egress_ip,
    _read_socks5_target,
    _recv_exact,
    _relay_bidirectional,
    _SshHostKeyPolicy,
    merge_config,
    public_config,
)
from src.webapp.handlers import register_exception_handlers

APP_SECRET = "raccoon-proxy-unit-test-app-secret-0123456789"


def test_config_validation_url_building_and_merge():
    # Clean host & IPv6 formatting
    assert _clean_host(" [2001:db8::1] ") == "2001:db8::1"
    assert _format_url_host("2001:db8::1") == "[2001:db8::1]"
    assert _format_url_host("127.0.0.1") == "127.0.0.1"
    assert _format_url_host("proxy.example.com") == "proxy.example.com"
    with pytest.raises(ValueError, match="空白"):
        _clean_host("bad host")
    with pytest.raises(ValueError, match="协议"):
        _clean_host("http://1.2.3.4")

    # Off mode
    off = RaccoonProxyConfig()
    assert off.build_direct_proxy_url() is None
    assert "直连" in off.summary()
    assert "PROVIDER_PROXIES" in off.summary(env_proxy="http://1.2.3.4:7890")

    # HTTP & SOCKS5 modes (with/without auth, IPv6)
    http_cfg = RaccoonProxyConfig(
        mode="http", scheme="http", host="1.2.3.4", port=7890, username="u", password="x@1",
    )
    assert http_cfg.build_direct_proxy_url() == "http://u:x%401@1.2.3.4:7890"
    assert http_cfg.summary() == "http://u@1.2.3.4:7890"

    http_user_only = RaccoonProxyConfig(
        mode="http", scheme="https", host="proxy.local", port=443, username="u",
    )
    assert http_user_only.build_direct_proxy_url() == "https://u@proxy.local:443"

    s5_cfg = RaccoonProxyConfig(mode="socks5", scheme="socks5h", host="::1", port=1080)
    assert s5_cfg.build_direct_proxy_url() == "socks5h://[::1]:1080"
    assert s5_cfg.summary() == "socks5h://[::1]:1080"

    # SSH mode
    ssh_cfg = RaccoonProxyConfig(
        mode="ssh", ssh_host="10.0.0.1", ssh_port=2222, ssh_username="root", ssh_password="pw",
    )
    assert ssh_cfg.build_direct_proxy_url() is None
    assert ssh_cfg.summary() == "ssh://root@10.0.0.1:2222"
    assert ssh_cfg.summary(local_port=40001) == "ssh://root@10.0.0.1:2222 → 127.0.0.1:40001"

    # Invalid mode combinations
    for bad in (
        {"mode": "http", "scheme": "socks5h", "host": "1.2.3.4"},
        {"mode": "http", "scheme": "http", "host": ""},
        {"mode": "socks5", "scheme": "http", "host": "1.2.3.4"},
        {"mode": "socks5", "scheme": "socks5h", "host": ""},
        {"mode": "ssh", "ssh_host": "", "ssh_username": "root", "ssh_password": "pw"},
        {"mode": "ssh", "ssh_host": "1.2.3.4", "ssh_username": "", "ssh_password": "pw"},
        {"mode": "ssh", "ssh_host": "1.2.3.4", "ssh_username": "root", "ssh_password": ""},
    ):
        with pytest.raises(ValueError):
            RaccoonProxyConfig(**bad)

    # public_config & merge_config password preservation / clearing
    pub = public_config(http_cfg)
    assert "password" not in pub and pub["has_password"] is True
    assert "ssh_password" not in pub and pub["has_ssh_password"] is False

    kept = merge_config(http_cfg, {"host": "5.6.7.8", "password": "", "has_password": True})
    assert kept.host == "5.6.7.8" and kept.password == "x@1"
    cleared = merge_config(http_cfg, {"password": "", "clear_password": True})
    assert cleared.password == ""

    ssh_kept = merge_config(ssh_cfg, {"ssh_port": 22, "ssh_password": ""})
    assert ssh_kept.ssh_port == 22 and ssh_kept.ssh_password == "pw"
    ssh_cleared = merge_config(ssh_cfg, {"mode": "off", "clear_ssh_password": True})
    assert ssh_cleared.ssh_password == ""

    with pytest.raises(RaccoonProxyError):
        merge_config(off, "not-a-dict")  # type: ignore[arg-type]


def test_encrypted_store_save_load_and_corrupt_fallback(tmp_path):
    store = RaccoonProxyStore(tmp_path, APP_SECRET)
    assert store.load().mode == "off"

    cfg = RaccoonProxyConfig(
        mode="ssh", ssh_host="10.0.0.2", ssh_port=22, ssh_username="root", ssh_password="secret",
    )
    store.save(cfg)
    raw_disk = store.path.read_bytes()
    assert b"secret" not in raw_disk
    loaded = store.load()
    assert loaded.mode == "ssh" and loaded.ssh_password == "secret"

    # Corrupt ciphertext falls back to off
    store.path.write_bytes(b"corrupted-ciphertext")
    assert store.load().mode == "off"


def test_ssh_host_key_policy_tofu_and_pinning():
    fake_key = SimpleNamespace(asbytes=lambda: b"fake-host-key-bytes")
    digest = base64.b64encode(hashlib.sha256(b"fake-host-key-bytes").digest()).decode().rstrip("=")
    expected = f"SHA256:{digest}"

    tofu = _SshHostKeyPolicy()
    tofu.missing_host_key(None, "host", fake_key)
    assert tofu.seen_fingerprint == expected

    pinned = _SshHostKeyPolicy(expected)
    pinned.missing_host_key(None, "host", fake_key)
    assert pinned.seen_fingerprint == expected

    wrong = _SshHostKeyPolicy("SHA256:" + "A" * 43)
    with pytest.raises(RaccoonProxyError, match="指纹不匹配"):
        wrong.missing_host_key(None, "host", fake_key)


def test_socks5_parser_and_bidirectional_relay():
    # EOF on _recv_exact
    a, b = socket.socketpair()
    b.close()
    with pytest.raises(EOFError):
        _recv_exact(a, 2)
    a.close()

    def run_parse(payload: bytes):
        s1, s2 = socket.socketpair()
        try:
            s2.sendall(payload)
            return _read_socks5_target(s1), s2.recv(64)
        finally:
            s1.close()
            s2.close()

    # IPv4
    target, reply = run_parse(
        b"\x05\x01\x00" + b"\x05\x01\x00\x01" + socket.inet_aton("1.2.3.4") + struct.pack("!H", 443)
    )
    assert target == ("1.2.3.4", 443) and reply == b"\x05\x00"

    # Domain
    host = b"xiaohuanxiong.com"
    target, _ = run_parse(
        b"\x05\x01\x00" + b"\x05\x01\x00\x03" + bytes([len(host)]) + host + struct.pack("!H", 443)
    )
    assert target == ("xiaohuanxiong.com", 443)

    # IPv6
    ip6 = socket.inet_pton(socket.AF_INET6, "2001:db8::1")
    target, _ = run_parse(
        b"\x05\x01\x00" + b"\x05\x01\x00\x04" + ip6 + struct.pack("!H", 8443)
    )
    assert target == ("2001:db8::1", 8443)

    # Invalid version / command / atyp
    for bad in (
        b"\x04\x01\x00",
        b"\x05\x01\x00\x05\x02\x00\x01\x7f\x00\x00\x01\x00\x50",
        b"\x05\x01\x00\x05\x01\x00\x09\x00\x50",
    ):
        s1, s2 = socket.socketpair()
        s2.sendall(bad)
        with pytest.raises(ValueError):
            _read_socks5_target(s1)
        s1.close()
        s2.close()

    # Bidirectional relay (both directions + idle tick + EOF)
    c1, c2 = socket.socketpair()
    r1, r2 = socket.socketpair()
    closed = threading.Event()
    t = threading.Thread(
        target=_relay_bidirectional, args=(c1, r1, closed), kwargs={"poll_timeout": 0.02}
    )
    t.start()
    time.sleep(0.05)  # hits poll_timeout empty readable branch
    c2.sendall(b"ping")
    assert r2.recv(16) == b"ping"
    r2.sendall(b"pong")
    assert c2.recv(16) == b"pong"
    r2.close()  # channel EOF
    t.join(timeout=2.0)
    assert not t.is_alive()
    c1.close()
    c2.close()
    r1.close()

    # Client EOF branch & closed_event exit branch
    c1, c2 = socket.socketpair()
    r1, r2 = socket.socketpair()
    t2 = threading.Thread(
        target=_relay_bidirectional, args=(c1, r1, closed), kwargs={"poll_timeout": 0.02}
    )
    t2.start()
    c2.close()
    t2.join(timeout=2.0)
    assert not t2.is_alive()
    c1.close()
    r1.close()
    r2.close()

    closed2 = threading.Event()
    closed2.set()
    c1, c2 = socket.socketpair()
    r1, r2 = socket.socketpair()
    _relay_bidirectional(c1, r1, closed2, poll_timeout=0.02)
    for sock in (c1, c2, r1, r2):
        sock.close()


def test_ssh_socks_tunnel_end_to_end_reconnect_and_errors():
    fake_key = SimpleNamespace(asbytes=lambda: b"ssh-tunnel-key")
    connect_calls = 0
    transport_active = [True]
    open_none = [False]
    channel_remotes: list[socket.socket] = []

    class FakeTransport:
        def is_active(self):
            return transport_active[0]

        def set_keepalive(self, _sec):
            pass

        def open_channel(self, _kind, dest, _src, timeout=None):
            if open_none[0]:
                return None
            assert dest == ("xiaohuanxiong.com", 443)
            s_local, s_remote = socket.socketpair()
            channel_remotes.append(s_remote)
            return s_local

    class FakeSSHClient:
        def __init__(self, *, mode="ok"):
            self._mode = mode
            self._policy = None

        def set_missing_host_key_policy(self, policy):
            self._policy = policy

        def connect(self, *_a, **_kw):
            nonlocal connect_calls
            connect_calls += 1
            if self._mode == "auth_err":
                raise paramiko.AuthenticationException("bad pass")
            if self._mode == "conn_err":
                raise OSError("refused")
            if self._mode == "fp_err":
                self._policy.missing_host_key(self, "h", fake_key)
                return
            self._policy.missing_host_key(self, "h", fake_key)

        def get_transport(self):
            if self._mode == "no_transport":
                return None
            return FakeTransport()

        def close(self):
            pass

    # Error branches during connect
    for mode, match in (
        ("auth_err", "认证失败"),
        ("conn_err", "连接失败"),
        ("no_transport", "未就绪"),
    ):
        tun = SshSocksTunnel(
            "1.2.3.4", 22, "root", "pw",
            client_factory=lambda m=mode: FakeSSHClient(mode=m),
        )
        with pytest.raises(RaccoonProxyError, match=match):
            tun.start()
        assert not tun.is_alive()

    tun_fp = SshSocksTunnel(
        "1.2.3.4", 22, "root", "pw", fingerprint="SHA256:" + "B" * 43,
        client_factory=lambda: FakeSSHClient(mode="fp_err"),
    )
    with pytest.raises(RaccoonProxyError, match="指纹不匹配"):
        tun_fp.start()

    # Happy path + real local SOCKS5 traffic + reconnect when transport drops + channel=None failure
    tunnel = SshSocksTunnel("1.2.3.4", 22, "root", "pw", client_factory=lambda: FakeSSHClient())
    tunnel.start()
    try:
        assert tunnel.is_alive()
        assert tunnel.proxy_url == f"socks5h://127.0.0.1:{tunnel.local_port}"
        assert tunnel.host_fingerprint.startswith("SHA256:")

        # 1. Successful SOCKS5 CONNECT + relay
        with socket.create_connection(("127.0.0.1", tunnel.local_port), timeout=3) as client:
            client.sendall(b"\x05\x01\x00")
            assert _recv_exact(client, 2) == b"\x05\x00"
            host = b"xiaohuanxiong.com"
            client.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host + struct.pack("!H", 443))
            assert _recv_exact(client, 10)[:2] == b"\x05\x00"
            client.sendall(b"hello-ssh")
            remote = channel_remotes.pop(0)
            assert remote.recv(32) == b"hello-ssh"
            remote.sendall(b"reply-ssh")
            assert client.recv(32) == b"reply-ssh"
            remote.close()

        # 2. Simulate dropped SSH transport -> automatic reconnect on next SOCKS5 request
        transport_active[0] = False
        assert not tunnel.is_alive()
        before_reconnect = connect_calls

        def _reactivate_client():
            transport_active[0] = True
            return FakeSSHClient()

        tunnel._client_factory = _reactivate_client
        with socket.create_connection(("127.0.0.1", tunnel.local_port), timeout=3) as client:
            client.sendall(b"\x05\x01\x00")
            assert _recv_exact(client, 2) == b"\x05\x00"
            host = b"xiaohuanxiong.com"
            client.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host + struct.pack("!H", 443))
            assert _recv_exact(client, 10)[:2] == b"\x05\x00"
            channel_remotes.pop(0).close()
        assert connect_calls == before_reconnect + 1

        # 2b. Reconnect when _ssh is None (covers old is None branch) + relay exception branch
        tunnel._ssh = None
        with socket.create_connection(("127.0.0.1", tunnel.local_port), timeout=3) as client:
            client.sendall(b"\x05\x01\x00")
            assert _recv_exact(client, 2) == b"\x05\x00"
            host = b"xiaohuanxiong.com"
            client.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host + struct.pack("!H", 443))
            assert _recv_exact(client, 10)[:2] == b"\x05\x00"
            remote = channel_remotes.pop(0)
            remote.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            remote.close()

        # Wait briefly so accept_loop hits TimeoutError (0.1s)
        time.sleep(0.15)

        # 3. open_channel returning None -> SOCKS5 error reply
        open_none[0] = True
        with socket.create_connection(("127.0.0.1", tunnel.local_port), timeout=3) as client:
            client.sendall(b"\x05\x01\x00")
            assert _recv_exact(client, 2) == b"\x05\x00"
            host = b"xiaohuanxiong.com"
            client.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host + struct.pack("!H", 443))
            assert _recv_exact(client, 10)[:2] == b"\x05\x05"

        # 4. Closing server socket directly exercises OSError break in _accept_loop
        tunnel._server.close()
        time.sleep(0.15)
    finally:
        tunnel.close()
        tunnel.close()  # idempotent second close covers None branches
        assert not tunnel.is_alive()
        assert tunnel.proxy_url is None

    # 5. Normal close while accept_loop polls covers while-not-closed exit branch
    tunnel2 = SshSocksTunnel("1.2.3.4", 22, "root", "pw", client_factory=lambda: FakeSSHClient())
    tunnel2.start()
    tunnel2._closed.set()
    time.sleep(0.15)
    tunnel2.close()

    # 6. Deterministic exception after channel open (covers channel is not None in except)
    class BrokenChannel:
        def fileno(self):
            raise OSError("broken channel")

        def close(self):
            pass

    tunnel3 = SshSocksTunnel("1.2.3.4", 22, "root", "pw", client_factory=lambda: FakeSSHClient())
    tunnel3._open_channel = lambda *_a: BrokenChannel()  # type: ignore[method-assign]
    s1, s2 = socket.socketpair()
    host = b"xiaohuanxiong.com"
    s2.sendall(
        b"\x05\x01\x00" + b"\x05\x01\x00\x03" + bytes([len(host)]) + host + struct.pack("!H", 443)
    )
    tunnel3._handle_client(s1, ("127.0.0.1", 12345))
    s2.close()


def test_probe_egress_ip_and_default_probe(monkeypatch):
    class FakeResp:
        def __init__(self, status_code, content=b"{}", headers=None, json_data=None):
            self.status_code = status_code
            self.content = content
            self.headers = headers or {}
            self._json = json_data or {}

        def json(self):
            return self._json

    responses: list[FakeResp | Exception] = []

    class FakeClient:
        def __init__(self, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, _url, **_kw):
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    monkeypatch.setattr(httpx, "Client", FakeClient)

    # _probe_egress_ip: 200 with loc, 200 non-200, exception
    responses[:] = [FakeResp(200, json_data={"ip": "1.2.3.4", "country": "CN", "city": "Shanghai"})]
    assert _probe_egress_ip(None) == "1.2.3.4 (CN Shanghai)"
    responses[:] = [FakeResp(500)]
    assert _probe_egress_ip(None) == ""
    responses[:] = [RuntimeError("net")]
    assert _probe_egress_ip(None) == ""

    # _default_probe: network error
    responses[:] = [httpx.ConnectError("boom")]
    res = _default_probe("http://1.2.3.4:7890", "https://xiaohuanxiong.com")
    assert res["ok"] is False and res["status_code"] is None

    # _default_probe: 403 WAF with header
    responses[:] = [
        FakeResp(403, b"", {"x-tt-system-error": "3"}),
        FakeResp(200, json_data={"ip": "147.224.11.209", "country": "US"}),
    ]
    res = _default_probe(None, "https://xiaohuanxiong.com")
    assert res["ok"] is False and res["waf_blocked"] is True
    assert "147.224.11.209" in res["egress_ip"]

    # _default_probe: 403 empty body without x-tt-system-error
    responses[:] = [FakeResp(403, b"", {}), FakeResp(500)]
    res = _default_probe(None, "https://xiaohuanxiong.com")
    assert res["waf_blocked"] is True and "空响应体" in res["message"]

    # _default_probe: 502 upstream error
    responses[:] = [FakeResp(502, b"bad gw"), FakeResp(500)]
    res = _default_probe(None, "https://xiaohuanxiong.com")
    assert res["ok"] is False and res["status_code"] == 502

    # _default_probe: 200 OK passes WAF
    responses[:] = [
        FakeResp(200, b'{"code":0}'),
        FakeResp(200, json_data={"ip": "121.40.1.1", "country": "CN"}),
    ]
    res = _default_probe("socks5h://127.0.0.1:1080", "https://xiaohuanxiong.com")
    assert res["ok"] is True and res["waf_blocked"] is False and res["status_code"] == 200


def test_raccoon_proxy_service_lifecycle_and_lazy_clients_override(tmp_path):
    store = RaccoonProxyStore(tmp_path, APP_SECRET)
    changes = 0
    tunnel_fail = [False]
    tunnel_alive = [True]

    class FakeTunnel:
        def __init__(self, host, port, user, password, fp=""):
            self.host = host
            self.local_port: int | None = None
            self.host_fingerprint = fp or "SHA256:" + "C" * 43

        @property
        def proxy_url(self):
            return f"socks5h://127.0.0.1:{self.local_port}" if self.local_port else None

        def is_alive(self):
            return bool(self.local_port and tunnel_alive[0])

        def start(self):
            if tunnel_fail[0]:
                raise RaccoonProxyError("SSH 认证失败")
            self.local_port = 45123

        def repair(self):
            if tunnel_fail[0]:
                raise RaccoonProxyError("SSH 认证失败")
            tunnel_alive[0] = True

        def close(self):
            self.local_port = None

    def on_change():
        nonlocal changes
        changes += 1

    svc = RaccoonProxyService(
        store,
        env_proxy="http://env-proxy:7890",
        tunnel_factory=FakeTunnel,
        probe_fn=lambda url, _h: {
            "ok": True, "waf_blocked": False, "status_code": 200,
            "latency_ms": 12, "egress_ip": url or "direct", "message": "ok",
        },
        on_change=on_change,
    )
    svc.start()
    assert svc.effective_proxy() == "http://env-proxy:7890"
    assert svc.override_proxy() is None

    # LazyClients integration: off -> falls back to env proxy; enabled -> overrides!
    rc = RaccoonClient(proxy="http://env-proxy:7890", proxy_resolver=svc.override_proxy)
    assert rc._effective_proxy() == "http://env-proxy:7890"

    # Save HTTP proxy
    st = svc.save({"mode": "http", "scheme": "http", "host": "1.2.3.4", "port": 8080})
    assert st["runtime"]["active"] is True
    assert svc.effective_proxy() == "http://1.2.3.4:8080"
    assert rc._effective_proxy() == "http://1.2.3.4:8080"
    assert changes == 1

    # Save SSH proxy -> starts tunnel
    st = svc.save({
        "mode": "ssh", "ssh_host": "10.0.0.1", "ssh_port": 22,
        "ssh_username": "root", "ssh_password": "pw",
    })
    assert st["runtime"]["tunnel_alive"] is True and st["runtime"]["local_port"] == 45123
    assert svc.effective_proxy() == "socks5h://127.0.0.1:45123"
    assert svc.override_proxy() == "socks5h://127.0.0.1:45123"

    # Getter does not reconnect when the transport drops; maintenance owns repair.
    tunnel_alive[0] = False
    assert svc.effective_proxy() == "socks5h://127.0.0.1:45123"
    svc.maintain()
    assert tunnel_alive[0] is True
    assert svc.override_proxy() == "socks5h://127.0.0.1:45123"

    # Save SSH failing rolls back cleanly to previous config
    tunnel_fail[0] = True
    with pytest.raises(RaccoonProxyError, match="认证失败"):
        svc.save({"mode": "ssh", "ssh_host": "9.9.9.9", "ssh_password": "bad"})
    assert svc.status()["config"]["ssh_host"] == "10.0.0.1"

    # Failed repair keeps the existing local listener: never silently falls back.
    svc.start()
    assert "认证失败" in svc.status()["runtime"]["last_error"]
    assert svc.effective_proxy() == "socks5h://127.0.0.1:45123"
    assert svc.override_proxy() == "socks5h://127.0.0.1:45123"

    # Test connectivity: off, http, ssh success, ssh error
    tunnel_fail[0] = False
    assert svc.test({"mode": "off"})["egress_ip"] == "http://env-proxy:7890"
    assert svc.test({"mode": "socks5", "scheme": "socks5h", "host": "2.2.2.2", "port": 1080})["ok"]
    ssh_test = svc.test()
    assert ssh_test["ok"] is True and ssh_test["host_fingerprint"].startswith("SHA256:")

    tunnel_fail[0] = True
    err_test = svc.test()
    assert err_test["ok"] is False and "认证失败" in err_test["message"]

    svc.stop()


def test_admin_raccoon_proxy_router(tmp_path):
    db = Database(tmp_path / "audit.sqlite3", strict_permissions=False)
    apply_schema(db.connect())
    store = RaccoonProxyStore(tmp_path, APP_SECRET)
    svc = RaccoonProxyService(
        store,
        probe_fn=lambda _u, _h: {
            "ok": True, "waf_blocked": False, "status_code": 200,
            "latency_ms": 20, "egress_ip": "121.40.1.1", "message": "ok",
        },
    )
    audit_repo = AuditRepository(db)
    services = SimpleNamespace(
        settings=SimpleNamespace(trust_proxy=False, trusted_proxies=""),
        audit=audit_repo,
    )
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(admin_raccoon_proxy.create_router(svc, services))
    app.dependency_overrides[admin_raccoon_proxy.principal_from_request] = (
        lambda: Principal(username="admin", role=ROLE_ADMIN)
    )
    app.dependency_overrides[admin_raccoon_proxy.csrf_protected] = lambda: None

    client = TestClient(app)

    r_get = client.get("/api/raccoon/proxy")
    assert r_get.status_code == 200
    assert r_get.headers["cache-control"] == "no-store"
    assert r_get.json()["config"]["mode"] == "off"

    # Validation error -> 400 with clean Chinese message
    r_bad = client.put("/api/raccoon/proxy", json={"mode": "ssh", "ssh_host": ""})
    assert r_bad.status_code == 400

    # RaccoonProxyError -> 400
    r_bad2 = client.put(
        "/api/raccoon/proxy",
        json={"mode": "http", "scheme": "http", "host": "bad host"},
    )
    assert r_bad2.status_code == 400

    # Valid save -> 200 + audit recorded in real SQLite AuditRepository
    r_put = client.put("/api/raccoon/proxy", json={
        "mode": "socks5", "scheme": "socks5h", "host": "1.2.3.4", "port": 1080,
    })
    assert r_put.status_code == 200
    assert r_put.json()["runtime"]["active"] is True
    rows = db.connect().execute("SELECT target, detail FROM audit_events").fetchall()
    assert len(rows) == 1 and rows[0][0] == "raccoon_proxy"
    assert '"mode": "socks5"' in (rows[0][1] or "")

    # Test saved & draft
    r_test = client.post("/api/raccoon/proxy/test", json={})
    assert r_test.status_code == 200 and r_test.json()["ok"] is True

    # Test with RaccoonProxyError from service
    svc.test = lambda *_a, **_kw: (_ for _ in ()).throw(RaccoonProxyError("boom"))  # type: ignore[method-assign]
    r_test_err = client.post("/api/raccoon/proxy/test", json={"mode": "off"})
    assert r_test_err.status_code == 400 and "boom" in r_test_err.text
    db.close()
