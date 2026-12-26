"""The live connection (a WebSocket at /v1/listen). The Tiiny opens it once when a speech model starts, to see that it is there.
Whoever sends sound over it gets the words when the recording ends."""
import base64, hashlib, json, struct

LARGEST = 1 << 20   # bytes of one message
WHOLE = 512 << 20   # bytes of one recording


class Over(Exception):
    pass


class Live:
    def __init__(self, handler):
        self.h = handler
        key = handler.headers.get("Sec-WebSocket-Key") or ""
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        handler.send_response_only(101)
        for k, v in (("Upgrade", "websocket"), ("Connection", "Upgrade"), ("Sec-WebSocket-Accept", accept)):
            handler.send_header(k, v)
        handler.end_headers()

    def send(self, data, op=1):
        b = json.dumps(data, ensure_ascii=False).encode() if isinstance(data, dict) else data
        n = len(b)
        self.h.wfile.write(bytes([0x80 | op]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack(">H", n) if n < 65536 else bytes([127]) + struct.pack(">Q", n)) + b)
        self.h.wfile.flush()

    def _take(self, n):
        b = self.h.rfile.read(n)
        if len(b) < n:
            raise Over
        return b

    def message(self):
        """The next message: text as str, sound as bytes. Raises Over when the other side is done."""
        whole, kind = b"", None
        while True:
            a, b = self._take(2)
            n = b & 127
            n = struct.unpack(">H", self._take(2))[0] if n == 126 else struct.unpack(">Q", self._take(8))[0] if n == 127 else n
            if n > LARGEST or len(whole) + n > LARGEST or not b & 128:
                self.close(1009 if b & 128 else 1002)
                raise Over
            mask, data = self._take(4), self._take(n)
            if n:
                data = (int.from_bytes(data, "little") ^ int.from_bytes((mask * (n // 4 + 1))[:n], "little")).to_bytes(n, "little")
            op = a & 15
            if op == 8:
                self.close()
                raise Over
            if op == 9:
                self.send(data, 10)
            elif op in (0, 1, 2):
                kind, whole = kind or op, whole + data
                if a & 128:
                    return whole.decode("utf-8", "replace") if kind == 1 else whole

    def close(self, code=1000):
        try:
            self.send(struct.pack(">H", code), 8)
        except OSError:
            pass
