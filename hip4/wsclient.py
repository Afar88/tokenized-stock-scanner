"""Minimal stdlib WebSocket client (RFC 6455, client side, text frames, no extensions).

Enough for Hyperliquid's public feed (wss://api.hyperliquid.xyz/ws): TLS, the HTTP/1.1 upgrade, masked client
frames, fragmented server messages, ping/pong and close. No compression is negotiated, so the server sends plain
frames. Not a general-purpose library: one connection, one reader thread, sends serialized by a lock.
"""
from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
import threading
from urllib.parse import urlparse

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WSClosed(Exception):
    """The connection is closed (by the server, the network or us)."""


class WebSocket:
    def __init__(self, url: str, timeout: float = 15.0):
        self.url = url
        self.timeout = timeout
        self.sock = None
        self._send_lock = threading.Lock()
        self._buf = b""
        self.closed = True

    # ------------------------------------------------------------ connect
    def connect(self):
        u = urlparse(self.url)
        secure = u.scheme == "wss"
        host, port = u.hostname, u.port or (443 if secure else 80)
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        raw = socket.create_connection((host, port), timeout=self.timeout)
        if secure:
            ctx = ssl.create_default_context()
            raw = ctx.wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: hip4-paper-daemon\r\n\r\n")
        raw.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = raw.recv(4096)
            if not chunk:
                raw.close()
                raise WSClosed("connection closed during the handshake")
            head += chunk
            if len(head) > 65536:
                raw.close()
                raise WSClosed("handshake response too long")
        head, rest = head.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0] + " ":
            raw.close()
            raise WSClosed(f"handshake refused: {lines[0][:80]}")
        hdr = {ln.split(":", 1)[0].strip().lower(): ln.split(":", 1)[1].strip() for ln in lines[1:] if ":" in ln}
        # SHA-1 is what RFC 6455 prescribes for this handshake check; it protects nothing
        want = base64.b64encode(hashlib.sha1((key + GUID).encode(), usedforsecurity=False).digest()).decode()
        if hdr.get("sec-websocket-accept") != want:
            raw.close()
            raise WSClosed("bad Sec-WebSocket-Accept")
        self.sock, self._buf, self.closed = raw, rest, False
        return self

    # ------------------------------------------------------------ frames
    @staticmethod
    def frame(opcode: int, payload: bytes, mask: bytes | None = None) -> bytes:
        """One FIN frame from the client (always masked, as RFC 6455 requires)."""
        mask = mask if mask is not None else os.urandom(4)
        n = len(payload)
        if n < 126:
            head = struct.pack("!BB", 0x80 | opcode, 0x80 | n)
        elif n < 65536:
            head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n)
        else:
            head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, n)
        return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))

    def _send(self, opcode: int, payload: bytes):
        if self.closed or self.sock is None:
            raise WSClosed("not connected")
        data = self.frame(opcode, payload)
        with self._send_lock:
            try:
                self.sock.sendall(data)
            except OSError as e:
                self.closed = True
                raise WSClosed(str(e)) from e

    def send(self, text: str):
        self._send(0x1, text.encode())

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            try:
                chunk = self.sock.recv(max(65536, n - len(self._buf)))
            except socket.timeout:
                raise
            except OSError as e:
                self.closed = True
                raise WSClosed(str(e)) from e
            if not chunk:
                self.closed = True
                raise WSClosed("connection closed by peer")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read_frame(self):
        b1, b2 = self._read(2)
        self.sock.settimeout(self.timeout)     # a frame has started: never time out half-way through it
        fin, opcode = bool(b1 & 0x80), b1 & 0x0F
        masked, n = bool(b2 & 0x80), b2 & 0x7F
        if n == 126:
            n = struct.unpack("!H", self._read(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", self._read(8))[0]
        mask = self._read(4) if masked else None
        payload = self._read(n) if n else b""
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def recv(self, timeout: float | None = None) -> str:
        """Next text (or binary, decoded) message. Answers pings; raises socket.timeout on idle, WSClosed on close."""
        if self.closed or self.sock is None:
            raise WSClosed("not connected")
        self.sock.settimeout(timeout)
        parts, first_op = [], None
        while True:
            fin, op, payload = self._read_frame()
            if op == 0x9:                      # ping -> pong
                self._send(0xA, payload)
                continue
            if op == 0xA:                      # pong
                continue
            if op == 0x8:                      # close: echo and stop
                try:
                    self._send(0x8, payload[:2])
                except WSClosed:
                    pass
                self.close()
                raise WSClosed("closed by server")
            if op in (0x1, 0x2):
                first_op, parts = op, [payload]
            elif op == 0x0:
                parts.append(payload)
            if fin and first_op is not None:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        if self.sock is not None and not self.closed:
            try:
                self._send(0x8, struct.pack("!H", 1000))
            except WSClosed:
                pass
        self.closed = True
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
