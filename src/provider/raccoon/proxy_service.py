"""小浣熊专属出口代理：支持直连、HTTP/HTTPS、SOCKS5 与 SSH 隧道（root + IP + 密码）。

设计要点：
- 凭据（代理密码、SSH 密码）以 `APP_SECRET` 派生的 Fernet 加密后原子落盘至
  `DATA_DIR/raccoon_proxy.enc`（0600 权限），对外仅暴露 `has_password` / `has_ssh_password`。
- SSH 模式在进程内通过 `paramiko` 建立 `direct-tcpip` 动态转发，仅监听回环
  `127.0.0.1:<随机端口>` 提供标准 SOCKS5（`socks5h://` 远端 DNS 解析，确保走国内节点解析
  与出口），不依赖外部 `ssh` / `sshpass` 二进制，兼容 `read_only` + `cap_drop: ALL` 容器。
- 支持一键检测连通性：实际请求小浣熊站点并检查是否通过火山引擎 WAF（HTTP 403 /
  `x-tt-system-error`），同时附带延迟、出口 IP 与 SSH 主机公钥指纹。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import select
import socket
import struct
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx
import paramiko
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ...db.crypto import CredentialCipher, CredentialDecryptError
from ...remote_backup.config import write_private
from ..proxy import EgressUnavailable

logger = logging.getLogger(__name__)

DEFAULT_PROBE_PATH = "/api/web/office/v3/setting_info"
EGRESS_IP_URL = "https://ipinfo.io/json"
TUNNEL_CONNECT_TIMEOUT = 15.0
PROBE_TIMEOUT = 15.0
EGRESS_IP_TIMEOUT = 4.0
SOCKS_RELAY_IDLE_SECONDS = 30.0
MAINTENANCE_INTERVAL = 1.0
MAINTENANCE_MAX_BACKOFF = 30.0
_PROBE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class RaccoonProxyError(ValueError):
    """对外可安全展示的小浣熊代理配置或连接错误（不含密码或敏感详情）。"""


def _clean_host(value: str) -> str:
    host = value.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in host):
        raise ValueError("主机地址不能包含空白或控制字符")
    if any(ch in host for ch in ("/", "@", "?", "#")):
        raise ValueError("主机地址只需填写 IP 或域名，不要包含协议、路径或凭据")
    return host


def _format_url_host(host: str) -> str:
    try:
        ip = ipaddress.ip_address(host)
        return f"[{host}]" if ip.version == 6 else host
    except ValueError:
        return host


class RaccoonProxyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "http", "socks5", "ssh"] = "off"
    scheme: Literal["http", "https", "socks5", "socks5h"] = "socks5h"
    host: str = Field("", max_length=253)
    port: int = Field(1080, ge=1, le=65535)
    username: str = Field("", max_length=256)
    password: str = Field("", max_length=1024, repr=False)
    ssh_host: str = Field("", max_length=253)
    ssh_port: int = Field(22, ge=1, le=65535)
    ssh_username: str = Field("root", max_length=128)
    ssh_password: str = Field("", max_length=1024, repr=False)
    ssh_fingerprint: str = Field("", pattern=r"^(?:SHA256:[A-Za-z0-9+/]{43})?$")

    @field_validator("host", "ssh_host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        return _clean_host(value)

    @field_validator("username", "ssh_username", "ssh_fingerprint")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _validate_by_mode(self) -> RaccoonProxyConfig:
        if self.mode == "http":
            if self.scheme not in ("http", "https"):
                raise ValueError("HTTP 代理协议仅支持 http 或 https")
            if not self.host:
                raise ValueError("启用 HTTP 代理必须填写代理主机地址")
        elif self.mode == "socks5":
            if self.scheme not in ("socks5", "socks5h"):
                raise ValueError("SOCKS5 代理协议仅支持 socks5 或 socks5h")
            if not self.host:
                raise ValueError("启用 SOCKS5 代理必须填写代理主机地址")
        elif self.mode == "ssh":
            if not self.ssh_host:
                raise ValueError("启用 SSH 代理必须填写服务器 IP 或域名")
            if not self.ssh_username:
                raise ValueError("启用 SSH 代理必须填写 SSH 用户名（如 root）")
            if not self.ssh_password:
                raise ValueError("启用 SSH 代理必须填写 SSH 登录密码")
        return self

    def build_direct_proxy_url(self) -> str | None:
        if self.mode not in ("http", "socks5"):
            return None
        auth = ""
        if self.username or self.password:
            user_enc = quote(self.username, safe="")
            pass_enc = quote(self.password, safe="")
            auth = f"{user_enc}:{pass_enc}@" if self.password else f"{user_enc}@"
        return f"{self.scheme}://{auth}{_format_url_host(self.host)}:{self.port}"

    def summary(self, *, env_proxy: str | None = None, local_port: int | None = None) -> str:
        if self.mode == "off":
            return "跟随 .env PROVIDER_PROXIES" if env_proxy else "直连（未配置专属代理）"
        if self.mode in ("http", "socks5"):
            prefix = f"{self.username}@" if self.username else ""
            return f"{self.scheme}://{prefix}{_format_url_host(self.host)}:{self.port}"
        base = f"ssh://{self.ssh_username}@{_format_url_host(self.ssh_host)}:{self.ssh_port}"
        return f"{base} → 127.0.0.1:{local_port}" if local_port else base


def public_config(config: RaccoonProxyConfig) -> dict[str, Any]:
    data = config.model_dump()
    data["has_password"] = bool(data.pop("password"))
    data["has_ssh_password"] = bool(data.pop("ssh_password"))
    return data


def merge_config(existing: RaccoonProxyConfig, payload: dict[str, Any]) -> RaccoonProxyConfig:
    if not isinstance(payload, dict):
        raise RaccoonProxyError("请求体必须是 JSON 对象")
    merged = existing.model_dump()
    clean = dict(payload)
    clear_password = bool(clean.pop("clear_password", False))
    clear_ssh_password = bool(clean.pop("clear_ssh_password", False))
    clean.pop("has_password", None)
    clean.pop("has_ssh_password", None)
    for key, value in clean.items():
        if key == "password" and value == "" and not clear_password:
            continue
        if key == "ssh_password" and value == "" and not clear_ssh_password:
            continue
        merged[key] = value
    if clear_password:
        merged["password"] = ""
    if clear_ssh_password:
        merged["ssh_password"] = ""
    return RaccoonProxyConfig.model_validate(merged)


class RaccoonProxyStore:
    """加密原子持久化 `DATA_DIR/raccoon_proxy.enc`。"""

    def __init__(self, data_dir: str | Path, app_secret: str) -> None:
        self.path = Path(data_dir) / "raccoon_proxy.enc"
        self._cipher = CredentialCipher(app_secret)

    def load(self) -> RaccoonProxyConfig:
        if not self.path.exists():
            return RaccoonProxyConfig()
        try:
            plaintext = self._cipher.decrypt(self.path.read_bytes())
            return RaccoonProxyConfig.model_validate(json.loads(plaintext.decode("utf-8")))
        except (OSError, ValueError, CredentialDecryptError) as error:
            logger.warning("读取小浣熊代理配置失败，回落直连：%s", type(error).__name__)
            return RaccoonProxyConfig()

    def save(self, config: RaccoonProxyConfig) -> None:
        raw = json.dumps(config.model_dump(), ensure_ascii=False).encode("utf-8")
        write_private(self.path, self._cipher.encrypt(raw))


class _SshHostKeyPolicy(paramiko.MissingHostKeyPolicy):
    """支持可选 SHA256 指纹锁定；未锁定时采用首次信任并记录指纹供前端回显。"""

    def __init__(self, expected_fingerprint: str = "") -> None:
        self.expected_fingerprint = expected_fingerprint
        self.seen_fingerprint = ""

    def missing_host_key(self, client: Any, hostname: str, key: Any) -> None:
        digest = base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")
        fingerprint = f"SHA256:{digest}"
        self.seen_fingerprint = fingerprint
        if self.expected_fingerprint and not hmac.compare_digest(
            fingerprint, self.expected_fingerprint
        ):
            raise RaccoonProxyError("SSH 主机公钥指纹不匹配，连接已拒绝")


def _recv_exact(conn: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = conn.recv(count - len(buf))
        if not chunk:
            raise EOFError("unexpected EOF")
        buf.extend(chunk)
    return bytes(buf)


def _read_socks5_target(conn: socket.socket) -> tuple[str, int]:
    """执行 SOCKS5 无认证握手并解析 CONNECT 目标 `(host, port)`。"""
    header = _recv_exact(conn, 2)
    if header[0] != 5:
        raise ValueError("unsupported socks version")
    _recv_exact(conn, header[1])
    conn.sendall(b"\x05\x00")
    req = _recv_exact(conn, 4)
    ver, cmd, _, atyp = req
    if ver != 5 or cmd != 1:
        conn.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
        raise ValueError("unsupported socks5 command")
    if atyp == 1:
        dest_host = socket.inet_ntoa(_recv_exact(conn, 4))
    elif atyp == 3:
        length = _recv_exact(conn, 1)[0]
        dest_host = _recv_exact(conn, length).decode("utf-8")
    elif atyp == 4:
        dest_host = socket.inet_ntop(socket.AF_INET6, _recv_exact(conn, 16))
    else:
        conn.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
        raise ValueError("unsupported socks5 address type")
    dest_port = struct.unpack("!H", _recv_exact(conn, 2))[0]
    return dest_host, dest_port


def _relay_bidirectional(
    conn: socket.socket,
    channel: Any,
    closed_event: threading.Event,
    *,
    poll_timeout: float = 1.0,
) -> None:
    """在本地 SOCKS5 套接字与 SSH direct-tcpip 通道之间双向转发字节流。"""
    while not closed_event.is_set():
        readable, _, _ = select.select([conn, channel], [], [], poll_timeout)
        if not readable:
            continue
        if conn in readable:
            data = conn.recv(16384)
            if not data:
                break
            channel.sendall(data)
        if channel in readable:
            data = channel.recv(16384)
            if not data:
                break
            conn.sendall(data)


class SshSocksTunnel:
    """进程内 SSH 动态转发隧道：监听 `127.0.0.1:<随机端口>` 提供本地 SOCKS5 入口。"""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        fingerprint: str = "",
        *,
        client_factory: Callable[[], Any] = paramiko.SSHClient,
        connect_timeout: float = TUNNEL_CONNECT_TIMEOUT,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.fingerprint = fingerprint
        self._client_factory = client_factory
        self.connect_timeout = connect_timeout
        self._ssh_lock = threading.Lock()
        self._ssh: Any = None
        self._server: socket.socket | None = None
        self._closed = threading.Event()
        self._accept_thread: threading.Thread | None = None
        self.local_port: int | None = None
        self.host_fingerprint: str = ""

    @property
    def proxy_url(self) -> str | None:
        return f"socks5h://127.0.0.1:{self.local_port}" if self.local_port else None

    def is_alive(self) -> bool:
        if self._closed.is_set() or self.local_port is None:
            return False
        with self._ssh_lock:
            transport = self._ssh.get_transport() if self._ssh is not None else None
            return bool(transport is not None and transport.is_active())

    def _connect_ssh_unlocked(self) -> Any:
        client = self._client_factory()
        policy = _SshHostKeyPolicy(self.fingerprint)
        client.set_missing_host_key_policy(policy)
        try:
            client.connect(
                self.host,
                port=self.port,
                username=self.username,
                password=self.password,
                allow_agent=False,
                look_for_keys=False,
                timeout=self.connect_timeout,
                banner_timeout=self.connect_timeout,
                auth_timeout=self.connect_timeout,
                channel_timeout=self.connect_timeout,
            )
        except RaccoonProxyError:
            with suppress(Exception):
                client.close()
            raise
        except paramiko.AuthenticationException as error:
            with suppress(Exception):
                client.close()
            raise RaccoonProxyError("SSH 认证失败，请检查用户名与密码") from error
        except Exception as error:
            with suppress(Exception):
                client.close()
            raise RaccoonProxyError(f"SSH 连接失败：{type(error).__name__}") from error
        transport = client.get_transport()
        if transport is None or not transport.is_active():
            with suppress(Exception):
                client.close()
            raise RaccoonProxyError("SSH 传输通道未就绪")
        transport.set_keepalive(30)
        self.host_fingerprint = policy.seen_fingerprint or self.fingerprint
        return client

    def _repair_ssh_unlocked(self) -> Any:
        if self._closed.is_set():
            raise RaccoonProxyError("SSH 隧道已关闭")
        transport = self._ssh.get_transport() if self._ssh is not None else None
        if transport is None or not transport.is_active():
            old, self._ssh = self._ssh, None
            if old is not None:
                with suppress(Exception):
                    old.close()
            client = self._connect_ssh_unlocked()
            if self._closed.is_set():
                client.close()
                raise RaccoonProxyError("SSH 隧道已关闭")
            self._ssh = client
            transport = client.get_transport()
        return transport

    def repair(self) -> None:
        """仅修复 SSH transport，保留本地 listener 与连接池使用的 URL。"""
        with self._ssh_lock:
            self._repair_ssh_unlocked()

    def start(self) -> None:
        with self._ssh_lock:
            self._repair_ssh_unlocked()
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(("127.0.0.1", 0))
            server.listen(64)
            server.settimeout(0.1)
            self._server = server
            self.local_port = int(server.getsockname()[1])
            self._accept_thread = threading.Thread(
                target=self._accept_loop, name=f"raccoon-ssh-{self.local_port}", daemon=True
            )
            self._accept_thread.start()

    def _open_channel(self, dest_host: str, dest_port: int, peer_addr: tuple[str, int]) -> Any:
        with self._ssh_lock:
            transport = self._repair_ssh_unlocked()
            channel = transport.open_channel(
                "direct-tcpip",
                (dest_host, dest_port),
                peer_addr,
                timeout=self.connect_timeout,
            )
            if channel is None:
                raise OSError("failed to open ssh direct-tcpip channel")
            return channel

    def _accept_loop(self) -> None:
        server = self._server
        assert server is not None
        while not self._closed.is_set():
            try:
                conn, peer_addr = server.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            worker = threading.Thread(
                target=self._handle_client, args=(conn, peer_addr), daemon=True
            )
            worker.start()

    def _handle_client(self, conn: socket.socket, peer_addr: tuple[str, int]) -> None:
        channel = None
        try:
            conn.settimeout(self.connect_timeout)
            dest_host, dest_port = _read_socks5_target(conn)
            channel = self._open_channel(dest_host, dest_port, peer_addr)
            conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            conn.settimeout(None)
            _relay_bidirectional(conn, channel, self._closed)
        except Exception:
            if channel is None:
                with suppress(OSError):
                    conn.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
        finally:
            if channel is not None:
                with suppress(Exception):
                    channel.close()
            with suppress(OSError):
                conn.close()

    def close(self) -> None:
        self._closed.set()
        server, self._server = self._server, None
        if server is not None:
            with suppress(OSError):
                server.close()
        with self._ssh_lock:
            ssh, self._ssh = self._ssh, None
        if ssh is not None:
            with suppress(Exception):
                ssh.close()
        thread, self._accept_thread = self._accept_thread, None
        if thread is not None:
            thread.join(timeout=2.0)
        self.local_port = None


def _probe_egress_ip(proxy_url: str | None) -> str:
    """尽力查询当前代理出口公网 IP 及国家/城市（失败返回空串，不影响主检测）。"""
    try:
        with httpx.Client(
            proxy=proxy_url,
            timeout=EGRESS_IP_TIMEOUT,
            trust_env=False,
        ) as client:
            resp = client.get(EGRESS_IP_URL, headers={"User-Agent": _PROBE_UA})
            if resp.status_code == 200:
                data = resp.json()
                ip = str(data.get("ip") or "").strip()
                loc = " ".join(
                    part for part in (data.get("country"), data.get("region"), data.get("city"))
                    if isinstance(part, str) and part.strip()
                )
                return f"{ip} ({loc})" if ip and loc else ip
    except Exception:
        return ""
    return ""


def _default_probe(
    proxy_url: str | None,
    raccoon_host: str,
) -> dict[str, Any]:
    """经指定代理真实探测小浣熊站点，判断是否通过火山引擎 WAF。"""
    target = f"{raccoon_host.rstrip('/')}{DEFAULT_PROBE_PATH}"
    started = time.monotonic()
    try:
        with httpx.Client(
            proxy=proxy_url,
            timeout=PROBE_TIMEOUT,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            resp = client.get(
                target,
                headers={"User-Agent": _PROBE_UA, "Accept": "application/json, */*"},
            )
    except Exception as error:
        elapsed = int((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "waf_blocked": False,
            "status_code": None,
            "latency_ms": elapsed,
            "egress_ip": "",
            "message": f"代理连通失败：{type(error).__name__}",
        }
    elapsed = int((time.monotonic() - started) * 1000)
    tt_err = resp.headers.get("x-tt-system-error", "")
    egress_ip = _probe_egress_ip(proxy_url)
    if resp.status_code == 403 and (tt_err or not resp.content.strip()):
        detail = f"x-tt-system-error={tt_err}" if tt_err else "空响应体"
        return {
            "ok": False,
            "waf_blocked": True,
            "status_code": 403,
            "latency_ms": elapsed,
            "egress_ip": egress_ip,
            "message": (
                f"代理已连通，但出口仍被小浣熊火山引擎 WAF 拦截（HTTP 403 / {detail}），"
                "请更换中国大陆出口代理"
            ),
        }
    if resp.status_code >= 500:
        return {
            "ok": False,
            "waf_blocked": False,
            "status_code": resp.status_code,
            "latency_ms": elapsed,
            "egress_ip": egress_ip,
            "message": f"代理已连通，但小浣熊上游返回 HTTP {resp.status_code}",
        }
    return {
        "ok": True,
        "waf_blocked": False,
        "status_code": resp.status_code,
        "latency_ms": elapsed,
        "egress_ip": egress_ip,
        "message": f"连通正常，已通过小浣熊 WAF 检测（HTTP {resp.status_code}，{elapsed}ms）",
    }


@dataclass(frozen=True, slots=True)
class _ProxyRoute:
    mode: str
    url: str | None
    local_port: int | None = None
    alive: bool = False


class RaccoonProxyService:
    """管理写入与 SSH 维护在线程中执行；聊天只读不可变出口快照。"""

    def __init__(
        self,
        store: RaccoonProxyStore,
        *,
        env_proxy: str | None = None,
        raccoon_host: str = "https://xiaohuanxiong.com",
        tunnel_factory: Callable[..., SshSocksTunnel] = SshSocksTunnel,
        probe_fn: Callable[[str | None, str], dict[str, Any]] = _default_probe,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self.store = store
        self.env_proxy = env_proxy or None
        self.raccoon_host = raccoon_host.rstrip("/")
        self._tunnel_factory = tunnel_factory
        self._probe_fn = probe_fn
        self._on_change = on_change
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        self._maintenance_lock = threading.Lock()
        self._config = self.store.load()
        self._tunnel: SshSocksTunnel | None = None
        self._route = _ProxyRoute(self._config.mode, self._config.build_direct_proxy_url())
        self._generation = 0
        self._closing = False
        self._retry_at = 0.0
        self._backoff = MAINTENANCE_INTERVAL
        self._last_error = ""
        self._last_test: dict[str, Any] | None = None

    def _new_tunnel(self, config: RaccoonProxyConfig) -> SshSocksTunnel:
        return self._tunnel_factory(
            config.ssh_host, config.ssh_port, config.ssh_username,
            config.ssh_password, config.ssh_fingerprint,
        )

    def start(self) -> None:
        self.maintain()

    def begin_close(self) -> None:
        """先关发布闸门；取消 to_thread 的 await 并不能停止其工作线程。"""
        with self._lock:
            self._closing = True
            self._generation += 1
            self._route = _ProxyRoute(self._config.mode, None)

    def stop(self) -> None:
        self.begin_close()
        with self._lock:
            tunnel, self._tunnel = self._tunnel, None
        if tunnel is not None:
            tunnel.close()

    def maintain(self) -> None:
        """单项有界 SSH 维护，不探测上游/IP，不持状态锁进行慢网络操作。"""
        if not self._maintenance_lock.acquire(blocking=False):
            return
        try:
            with self._lock:
                if self._closing or self._config.mode != "ssh" or time.monotonic() < self._retry_at:
                    return
                generation, config, tunnel = self._generation, self._config, self._tunnel
            candidate = None
            error_message = ""
            try:
                candidate = tunnel if tunnel is not None else self._new_tunnel(config)
                if tunnel is None:
                    candidate.start()
                else:
                    candidate.repair()
            except Exception as error:
                error_message = (
                    str(error) if isinstance(error, RaccoonProxyError)
                    else f"SSH 连接失败：{type(error).__name__}"
                )
            with self._lock:
                current = generation == self._generation and not self._closing
                if current:
                    self._last_error = error_message
                    if error_message:
                        self._retry_at = time.monotonic() + self._backoff
                        self._backoff = min(self._backoff * 2, MAINTENANCE_MAX_BACKOFF)
                    else:
                        self._tunnel = candidate
                        self._retry_at = 0.0
                        self._backoff = MAINTENANCE_INTERVAL
                    published = self._tunnel
                    self._route = _ProxyRoute(
                        "ssh", published.proxy_url if published is not None else None,
                        published.local_port if published is not None else None,
                        not error_message,
                    )
                retained = candidate is self._tunnel
            if candidate is not None and not retained:
                candidate.close()
            if current and error_message:
                logger.warning("小浣熊 SSH 出口维护失败：%s", error_message)
        finally:
            self._maintenance_lock.release()

    def effective_proxy(self) -> str | None:
        route = self._route
        if route.mode == "off":
            return self.env_proxy
        return self._route_url(route)

    @staticmethod
    def _route_url(route: _ProxyRoute) -> str:
        if route.url is None:
            raise EgressUnavailable("raccoon-managed-" + route.mode, retry_after=1)
        return route.url

    def override_proxy(self) -> str | None:
        """无锁读一次快照；显式出口缺失时失败，唯有 off 可回落环境/凭证池。"""
        route = self._route
        return None if route.mode == "off" else self._route_url(route)

    def status(self) -> dict[str, Any]:
        with self._lock:
            cfg, route = self._config, self._route
            active = (
                cfg.mode in ("http", "socks5")
                or (cfg.mode == "ssh" and route.alive)
                or (cfg.mode == "off" and bool(self.env_proxy))
            )
            return {
                "config": public_config(cfg),
                "runtime": {
                    "active": active,
                    "mode": cfg.mode,
                    "summary": cfg.summary(env_proxy=self.env_proxy, local_port=route.local_port),
                    "env_proxy_configured": bool(self.env_proxy),
                    "local_port": route.local_port,
                    "tunnel_alive": route.alive,
                    "last_error": self._last_error,
                    "last_test": self._last_test,
                },
            }

    def save(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._save_lock:
            with self._lock:
                if self._closing:
                    raise RaccoonProxyError("代理服务已关闭")
                updated = merge_config(self._config, payload)
                unchanged = updated == self._config
                if not unchanged:
                    self._generation += 1
                    generation = self._generation
            if unchanged:
                return self.status()
            candidate = None
            try:
                if updated.mode == "ssh":
                    candidate = self._new_tunnel(updated)
                    candidate.start()
                with self._lock:
                    if self._closing or generation != self._generation:
                        raise RaccoonProxyError("代理配置已失效或服务已关闭")
                    # 先落盘再发布；失败保留旧配置、旧 listener 与路由，不重连旧隧道。
                    self.store.save(updated)
                    old, self._tunnel = self._tunnel, candidate
                    self._config = updated
                    self._route = _ProxyRoute(
                        updated.mode,
                        candidate.proxy_url if candidate is not None
                        else updated.build_direct_proxy_url(),
                        candidate.local_port if candidate is not None else None,
                        candidate is not None,
                    )
                    self._last_error = ""
                    self._retry_at = 0.0
                    self._backoff = MAINTENANCE_INTERVAL
            except Exception:
                if candidate is not None:
                    candidate.close()
                raise
            if old is not None:
                old.close()
        if self._on_change is not None:
            self._on_change()
        return self.status()

    def test(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            candidate = merge_config(self._config, payload) if payload is not None else self._config
        temp_tunnel: SshSocksTunnel | None = None
        host_fingerprint = ""
        try:
            if candidate.mode == "off":
                proxy_url = self.env_proxy
            elif candidate.mode in ("http", "socks5"):
                proxy_url = candidate.build_direct_proxy_url()
            else:
                temp_tunnel = self._tunnel_factory(
                    candidate.ssh_host,
                    candidate.ssh_port,
                    candidate.ssh_username,
                    candidate.ssh_password,
                    candidate.ssh_fingerprint,
                )
                temp_tunnel.start()
                host_fingerprint = temp_tunnel.host_fingerprint
                proxy_url = temp_tunnel.proxy_url
            result = dict(self._probe_fn(proxy_url, self.raccoon_host))
            result["mode"] = candidate.mode
            result["host_fingerprint"] = host_fingerprint
            result["tested_at"] = int(time.time())
        except RaccoonProxyError as error:
            result = {
                "ok": False,
                "waf_blocked": False,
                "status_code": None,
                "latency_ms": 0,
                "egress_ip": "",
                "mode": candidate.mode,
                "host_fingerprint": host_fingerprint,
                "tested_at": int(time.time()),
                "message": str(error),
            }
        finally:
            if temp_tunnel is not None:
                temp_tunnel.close()
        with self._lock:
            self._last_test = result
        return result
