"""极简 Chrome DevTools Protocol 客户端（纯标准库，不引入 websocket 包）。

**为什么自己写**：要用真浏览器验证控制台，而 CDP 只走 WebSocket。
为了这个装 `websocket-client` / `playwright` 进来不划算 ——
本项目已经有「自研 RESP 客户端」的先例（`gateway/ratelimit/redis_client.py`），
理由一样：**只需要几条命令**，多一个依赖就多一个部署/升级面。

设计上刻意**单线程**：不用后台 reader 线程，而是由调用方在 `call()` 与
`pump()` 之间轮询。这样不存在「两个读者抢同一个 socket」的竞态 ——
多线程版第一版就是栽在这里。代价是需要主动 `pump()` 才会收到事件，
对「等页面加载 + 收集控制台报错」这个用法完全够。

支持：握手、文本帧收发（客户端发送加掩码）、分片拼接、ping/pong/close。
不支持：二进制帧、扩展协商、压缩（CDP 都用不到）。
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import time
from typing import Any, Callable

_OP_CONT = 0x0
_OP_TEXT = 0x1
_OP_CLOSE = 0x8
_OP_PING = 0x9
_OP_PONG = 0xA


class CdpError(RuntimeError):
    pass


class CdpClient:
    """连到一个 CDP WebSocket 端点。

        with CdpClient(ws_url) as cdp:
            cdp.call("Page.enable")
            cdp.call("Page.navigate", {"url": "http://127.0.0.1:5175/"})
            cdp.pump(2.0)                      # 等页面加载，同时收事件
            shot = cdp.call("Page.captureScreenshot")
    """

    def __init__(self, ws_url: str, *, timeout: float = 30.0) -> None:
        if not ws_url.startswith("ws://"):
            raise CdpError(f"只支持 ws:// 端点，收到 {ws_url!r}")
        rest = ws_url[len("ws://"):]
        host_port, _, path = rest.partition("/")
        host, _, port_text = host_port.partition(":")
        self._host = host
        self._port = int(port_text or 80)
        self._path = "/" + path
        self._timeout = timeout
        self._sock: socket.socket | None = None
        self._next_id = 0
        self._buffer = bytearray()
        self._fragment = bytearray()
        self._fragment_opcode = 0
        self._events: list[tuple[str, dict[str, Any]]] = []
        self._handlers: list[Callable[[str, dict[str, Any]], None]] = []
        self._pending_bytes = b""

    # ------------------------------------------------------------------ #
    # 连接
    # ------------------------------------------------------------------ #
    def connect(self) -> None:
        sock = socket.create_connection((self._host, self._port), timeout=self._timeout)
        sock.settimeout(self._timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall(
            (
                f"GET {self._path} HTTP/1.1\r\n"
                f"Host: {self._host}:{self._port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = sock.recv(4096)
            if not chunk:
                raise CdpError("握手过程中连接被关闭")
            raw += chunk
        head, _, leftover = raw.partition(b"\r\n\r\n")
        status_line = head.decode("latin-1").splitlines()[0] if head else "(空响应)"
        if "101" not in status_line:
            raise CdpError(f"WebSocket 握手失败：{status_line}")
        self._pending_bytes = leftover
        self._sock = sock

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._send_frame(_OP_CLOSE, b"")
            except Exception:  # noqa: BLE001
                pass
            try:
                self._sock.close()
            except Exception:  # noqa: BLE001
                pass
            self._sock = None

    def __enter__(self) -> CdpClient:
        self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # 帧层
    # ------------------------------------------------------------------ #
    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self._sock is not None, "未连接"
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack(">H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack(">Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_exact(self, count: int) -> bytes:
        assert self._sock is not None
        data = bytearray()
        if self._pending_bytes:
            take = min(count, len(self._pending_bytes))
            data.extend(self._pending_bytes[:take])
            self._pending_bytes = self._pending_bytes[take:]
        while len(data) < count:
            chunk = self._sock.recv(count - len(data))
            if not chunk:
                raise CdpError("连接已关闭")
            data.extend(chunk)
        return bytes(data)

    def _read_frame(self) -> tuple[bool, int, bytes]:
        b1, b2 = self._recv_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack(">H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._recv_exact(8))[0]
        mask = self._recv_exact(4) if masked else b""
        payload = self._recv_exact(length) if length else b""
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    # ------------------------------------------------------------------ #
    # 消息层
    # ------------------------------------------------------------------ #
    def _collect_message(self) -> dict[str, Any] | None:
        """读一条完整的 CDP 消息（必要时拼接分片）。返回 None 表示收到的是控制帧。"""
        fin, opcode, payload = self._read_frame()
        if opcode == _OP_CLOSE:
            raise CdpError("连接被服务端关闭")
        if opcode == _OP_PING:
            self._send_frame(_OP_PONG, payload)
            return None
        if opcode == _OP_PONG:
            return None
        if opcode == _OP_CONT:
            self._fragment.extend(payload)
        else:
            self._fragment = bytearray(payload)
            self._fragment_opcode = opcode
        if not fin:
            return None
        data = bytes(self._fragment)
        self._fragment = bytearray()
        if self._fragment_opcode != _OP_TEXT:
            return None
        try:
            return json.loads(data.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None

    def _dispatch(self, message: dict[str, Any]) -> None:
        method = str(message.get("method") or "")
        params = dict(message.get("params") or {})
        self._events.append((method, params))
        for handler in list(self._handlers):
            try:
                handler(method, params)
            except Exception:  # noqa: BLE001
                pass

    def on_event(self, handler: Callable[[str, dict[str, Any]], None]) -> None:
        self._handlers.append(handler)

    @property
    def events(self) -> list[tuple[str, dict[str, Any]]]:
        return self._events

    def pump(self, seconds: float) -> None:
        """在 `seconds` 时间内持续读并分发事件（等价于「等一会儿但别丢事件」）。"""
        deadline = time.time() + seconds
        assert self._sock is not None
        while time.time() < deadline:
            self._sock.settimeout(max(0.05, deadline - time.time()))
            try:
                message = self._collect_message()
            except socket.timeout:
                break
            if message is not None and "method" in message:
                self._dispatch(message)

    def call(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None):
        """发命令并等它的响应（期间到达的事件照常分发）。返回 `result`。"""
        self._next_id += 1
        message_id = self._next_id
        self._send_frame(
            _OP_TEXT,
            json.dumps({"id": message_id, "method": method, "params": params or {}}).encode(),
        )
        deadline = time.time() + (timeout or self._timeout)
        assert self._sock is not None
        while time.time() < deadline:
            self._sock.settimeout(max(0.05, deadline - time.time()))
            try:
                message = self._collect_message()
            except socket.timeout:
                continue
            if message is None:
                continue
            if message.get("id") == message_id:
                if "error" in message:
                    raise CdpError(f"{method} 失败：{message['error']}")
                return message.get("result")
            if "method" in message:
                self._dispatch(message)
        raise CdpError(f"{method} 超时（{timeout or self._timeout}s）")


def discover_page_target(port: int, *, timeout: float = 25.0) -> str:
    """从 `/json/list` 找一个 page 目标的 WebSocket 调试地址。"""
    import urllib.request

    deadline = time.time() + timeout
    last_error = ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=3) as resp:
                targets = json.loads(resp.read())
            for target in targets:
                if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                    return str(target["webSocketDebuggerUrl"])
            last_error = f"没有 page 目标，实际有 {[t.get('type') for t in targets]}"
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(0.4)
    raise CdpError(f"未找到可调试的页面目标（{last_error}）")


__all__ = ["CdpClient", "CdpError", "discover_page_target"]
