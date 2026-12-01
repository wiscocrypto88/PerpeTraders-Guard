"""Tiny WebSocket client (standard library only) for MyFundedPerps' public market-data stream.

Supports what that stream needs: TLS, an Authorization header, permessage-deflate (incoming
compressed messages; our outgoing messages are small and sent uncompressed, which the spec
allows), protocol pings, and fragmented messages. Not a general-purpose client.
"""
import base64
import json
import os
import socket
import ssl
import struct
import threading
import time
import urllib.parse
import zlib

MARKET_WS = "wss://api-stream.myfundedperpetuals.com/v1/market-data"


class WSError(Exception):
    pass


class WebSocket:
    def __init__(self, url, headers=None, timeout=15):
        u = urllib.parse.urlparse(url)
        host, port = u.hostname, u.port or (443 if u.scheme == "wss" else 80)
        raw = socket.create_connection((host, port), timeout=timeout)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host) if u.scheme == "wss" else raw
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [f"GET {u.path or '/'}{'?' + u.query if u.query else ''} HTTP/1.1", f"Host: {host}",
                 "Upgrade: websocket", "Connection: Upgrade", f"Sec-WebSocket-Key: {key}",
                 "Sec-WebSocket-Version: 13", "Sec-WebSocket-Extensions: permessage-deflate; client_max_window_bits",
                 "User-Agent: perpetraders-guard"]
        lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WSError("connection closed during handshake")
            resp += chunk
        head, self.buf = resp.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n")[0].decode(errors="replace")
        if " 101 " not in status + " ":
            raise WSError(f"upgrade refused: {status}")
        self.headers = {}
        for line in head.split(b"\r\n")[1:]:
            k, _, v = line.decode(errors="replace").partition(":")
            self.headers[k.strip().lower()] = v.strip()
        ext = self.headers.get("sec-websocket-extensions", "")
        self.deflate = "permessage-deflate" in ext
        self.reset_ctx = "server_no_context_takeover" in ext
        self.inflater = zlib.decompressobj(-15)
        self.send_lock = threading.Lock()
        self.sock.settimeout(None)

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise WSError("connection closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send_frame(self, opcode, payload):
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self.send_lock:
            self.sock.sendall(head + mask + body)

    def send_json(self, obj):
        self._send_frame(0x1, json.dumps(obj).encode())

    def recv(self):
        """Next complete text/binary message as str (answers pings itself)."""
        parts, compressed, opcode = [], False, None
        while True:
            b1, b2 = self._read(2)
            fin, rsv1, op = b1 & 0x80, b1 & 0x40, b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if op == 0x9:
                self._send_frame(0xA, data)
                continue
            if op == 0xA:
                continue
            if op == 0x8:
                raise WSError("server closed the connection")
            if op in (0x1, 0x2):
                opcode, compressed = op, bool(rsv1)
            parts.append(data)
            if fin:
                break
        msg = b"".join(parts)
        if compressed and self.deflate:
            msg = self.inflater.decompress(msg + b"\x00\x00\xff\xff")
            if self.reset_ctx:
                self.inflater = zlib.decompressobj(-15)
        return msg.decode("utf-8", errors="replace")

    def close(self):
        try:
            self._send_frame(0x8, b"\x03\xe8")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


class MarketFeed:
    """One long-lived connection: live marketStats for every market + one-shot candle history.

    Reconnects with backoff. All public methods are safe to call from other threads."""

    def __init__(self, key, url=MARKET_WS, log=print):
        self.key, self.url, self.log = key, url, log
        self.stats = {}            # (provider, coin) -> merged marketStats
        self.lock = threading.Lock()
        self.ws = None
        self.next_id = 100
        self.waiting = {}          # request id -> [event, result, error]
        self.wanted = []           # [(provider, [coins])] to (re)subscribe
        self.connected = False
        self.last_error = None
        self.stop = threading.Event()

    def start(self, markets):
        by_provider = {}
        for m in markets:
            if m.get("provider") and m.get("coin"):
                by_provider.setdefault(m["provider"], []).append(m["coin"])
        self.wanted = list(by_provider.items())
        threading.Thread(target=self._run, daemon=True).start()

    def _id(self):
        with self.lock:
            self.next_id += 1
            return self.next_id

    def _run(self):
        delay = 1
        while not self.stop.is_set():
            try:
                self.ws = WebSocket(self.url, {"Authorization": f"Bearer {self.key}"})
                self.connected, self.last_error, delay = True, None, 1
                for provider, coins in self.wanted:
                    for i in range(0, len(coins), 32):        # the stream allows 1-32 symbols per subscription
                        self.ws.send_json({"op": "sub", "id": self._id(), "channel": "marketStats",
                                           "payload": {"symbols": coins[i:i + 32], "providers": [provider]}})
                threading.Thread(target=self._heartbeat, args=(self.ws,), daemon=True).start()
                while not self.stop.is_set():
                    self._handle(json.loads(self.ws.recv()))
            except Exception as ex:
                self.last_error = str(ex)
            self.connected = False
            for w in list(self.waiting.values()):
                w[2] = "market feed disconnected"
                w[0].set()
            if self.ws:
                self.ws.close()
            self.stop.wait(delay + delay * 0.2 * (os.urandom(1)[0] / 255))
            delay = min(60, delay * 2)

    def _heartbeat(self, ws):
        while self.ws is ws and self.connected and not self.stop.is_set():
            time.sleep(25)
            try:
                ws.send_json({"op": "req", "id": self._id(), "method": "ping"})
            except Exception:
                return

    def _handle(self, f):
        op = f.get("op")
        if op == "events":
            with self.lock:
                for e in f.get("events") or []:
                    if e.get("type", "marketStats") == "marketStats" or "markPx" in e or "change24hPct" in e:
                        k = (e.get("provider"), e.get("symbol"))
                        cur = self.stats.setdefault(k, {})
                        cur.update({kk: vv for kk, vv in e.items() if kk not in ("provider", "symbol")})
        elif op in ("res", "err"):
            w = self.waiting.get(f.get("id"))
            if w:
                w[1], w[2] = f.get("result"), (f.get("error") if op == "err" else None)
                w[0].set()
        elif op == "sub_err":
            self.last_error = str((f.get("error") or {}).get("reason") or f.get("error"))
        elif op == "draining":
            raise WSError("server draining")

    def request(self, method, payload, timeout=20):
        if not self.connected or not self.ws:
            raise WSError(self.last_error or "market feed not connected yet")
        rid = self._id()
        w = [threading.Event(), None, None]
        self.waiting[rid] = w
        try:
            self.ws.send_json({"op": "req", "id": rid, "method": method, "payload": payload})
            if not w[0].wait(timeout):
                raise WSError("market feed request timed out")
            if w[2]:
                raise WSError(w[2].get("message") if isinstance(w[2], dict) else str(w[2]))
            return w[1]
        finally:
            self.waiting.pop(rid, None)

    def candles(self, provider, coin, interval, start_ms, end_ms, limit=1000):
        res = self.request("candles.history", {"provider": provider, "symbol": coin, "interval": interval,
                                               "startTime": int(start_ms), "endTime": int(end_ms), "limit": limit})
        return res or []

    def snapshot(self):
        with self.lock:
            return {k: dict(v) for k, v in self.stats.items()}
