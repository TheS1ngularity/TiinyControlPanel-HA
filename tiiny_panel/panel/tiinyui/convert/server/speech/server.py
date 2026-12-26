"""A small speech recognition server for one Whisper model that Tiiny's converter (tiiny-export) made. It runs inside the Tiiny,
in the model's own container, on port 8080. The Tiiny turns its /v1/audio/transcriptions into the /v1/recognize below.
No PyTorch: numpy, the tokenizer, FFmpeg for compressed sound, and Tiiny's open runtime.

  GET  /health, /v1/health   200 when the model is ready, 503 while it loads
  GET  /v1/models
  POST /v1/recognize         a recording (as a form with `file`, or as it is), and optionally language, task, encoding, sample_rate, channels
  GET  /v1/listen            the same over a live connection: the words come when the recording ends"""
import collections, json, math, os, re, select, signal, socket, sys, threading, time, traceback, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from listen import Listener, Refused   # noqa: E402
from live import Live, Over, WHOLE   # noqa: E402
import sound   # noqa: E402

VERSION = "0.1.1"
LARGEST = 512 * 1024 * 1024   # bytes of a request
say = lambda *a: print(time.strftime("%H:%M:%S"), *a, flush=True)   # noqa: E731


class Model:
    """The model, and whose turn it is: one recording at a time, in the order they came."""

    def __init__(self, folder):
        self.folder, self.name = folder, os.environ.get("MODEL_NAME") or ""
        self.engine = self.listener = self.error = None
        self.turn, self.waiting, self.busy = threading.Condition(), collections.deque(), False

    def load(self):
        try:
            began = time.time()
            root = self.folder
            if not os.path.exists(os.path.join(root, "config.json")):   # one folder further down, perhaps
                inside = [e.path for e in os.scandir(root) if os.path.exists(os.path.join(e.path, "config.json"))]
                root = inside[0] if inside else root
            import numpy as np
            from tokenizers import Tokenizer
            from engine import Engine
            engine = Engine(root)
            say(f"on the NPU after {time.time() - began:.1f} s, {engine.weights.total_device_bytes / 1e6:.0f} MB of weights")
            say("inputs of the writing half that share memory:", {k: f"{len(engine.writer.map.shared_input_map[k])} in {len(v)}" for k, v in engine.writer.first.items()})
            about = {}
            if os.path.exists(os.path.join(root, "server.json")):
                with open(os.path.join(root, "server.json"), encoding="utf-8") as f:
                    about = json.load(f)
            tokenizer = Tokenizer.from_file(os.path.join(root, engine.config.get("tokenizer_dir") or ".", "tokenizer.json"))
            listener = Listener(engine, sound.Picture(engine.config), tokenizer, about)
            # the first run is the slow one: here, not in somebody's first recording
            listener.engine.hear(listener.picture(np.zeros(16000, np.float32)))
            engine.read([listener.start], 0)
            engine.write(listener.start, 1)
            import av   # noqa: F401  (loading FFmpeg takes a moment too)
            self.name = self.name or engine.config.get("model_name") or "model"
            self.listener, self.engine = listener, engine
            say(f"{self.name} is ready after {time.time() - began:.1f} s; listens for {', '.join(listener.expected[:6])}{' …' if len(listener.expected) > 6 else ''}")
        except BaseException as e:
            traceback.print_exc()
            self.error = f"{type(e).__name__}: {e}"
            say("the model can't be used:", self.error)
            time.sleep(3)   # so that whoever asks for /health can still read why
            os._exit(1)

    def take(self, gone):
        ticket = object()
        with self.turn:
            self.waiting.append(ticket)
            while self.busy or self.waiting[0] is not ticket:
                self.turn.wait(1)
                if gone():
                    self.waiting.remove(ticket)
                    self.turn.notify_all()
                    return False
            self.waiting.popleft()
            self.busy = True
            return True

    def give(self):
        with self.turn:
            self.busy = False
            self.turn.notify_all()


def form(kind, body):
    """The fields and the file of a form: ({name: text}, (file name, its kind, bytes) or None)."""
    m = re.search(r'boundary="?([^";,]+)"?', kind)
    if not m:
        raise Refused("The form has no boundary.")
    mark, fields, file = b"--" + m[1].strip().encode(), {}, None
    at = body.find(mark)
    while at >= 0:
        at += len(mark)
        top = body.find(b"\r\n\r\n", at, at + 16384)
        if body[at:at + 2] == b"--" or top < 0:
            break
        end = body.find(b"\r\n" + mark, top + 2)
        if end < 0:
            raise Refused("The form is cut off.")
        head, data = body[at:top].decode("utf-8", "replace"), body[top + 4:end]
        name, given = re.search(r'[; ]name="?([^";\r]*)"?', head), re.search(r'filename="?([^";\r]*)"?', head)
        if given:
            k = re.search(r"content-type:\s*([^\r\n]+)", head, re.I)
            file = file or (given[1], k[1].strip() if k else "", data)
        elif name:
            fields[name[1]] = data.decode("utf-8", "replace").strip()
        at = body.find(mark, end)
    return fields, file


def whole(fields, key, low, high):
    v = fields.get(key)
    if v in (None, ""):
        return None
    if not str(v).isdigit() or not low <= int(v) <= high:
        raise Refused(f"{key} must be a whole number from {low} to {high}.")
    return int(v)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "tiiny-hear/" + VERSION
    timeout = 120
    model = None

    def log_message(self, *a):
        pass

    def answer(self, code, obj, **headers):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        self.wfile.write(b)

    def refuse(self, code, text, kind="invalid_request"):
        self.answer(code, {"error": {"message": text, "type": kind, "code": kind}})

    def gone(self):
        """Did whoever asked hang up?"""
        try:
            p = select.poll()
            p.register(self.connection, select.POLLIN)
            return bool(p.poll(0)) and self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def do_GET(self):
        path, _, query = self.path.partition("?")
        path, m = path.rstrip("/"), self.model
        if path in ("/health", "/healthz", "/v1/health"):
            if m.error:
                return self.answer(500, {"status": "error", "error": m.error})
            return self.answer(200, {"status": "ok"}) if m.engine else self.answer(503, {"status": "loading"})
        if path == "/v1/models":
            return self.answer(200, {"object": "list", "data": [{"id": m.name, "object": "model", "owned_by": "tiiny-export"}] if m.engine else []})
        if path == "/v1/listen":
            if "websocket" not in (self.headers.get("Upgrade") or "").lower() or not self.headers.get("Sec-WebSocket-Key"):
                return self.refuse(426, "This address is for a live connection (a WebSocket).")
            if not m.engine:
                return self.refuse(503, "The model is still loading.", "unavailable")
            return self.live(dict(urllib.parse.parse_qsl(query)))
        self.refuse(404, f"There is no {path or '/'} here.", "not_found")

    def body(self):
        """The whole request, sent with its length or in pieces."""
        n = self.headers.get("Content-Length")
        if (n or "").isdigit():
            if int(n) > LARGEST:
                raise Refused("The recording is too large.")
            b = self.rfile.read(int(n))
            if len(b) < int(n):
                raise ConnectionResetError
            return b
        if "chunked" not in (self.headers.get("Transfer-Encoding") or "").lower():
            raise Refused("The request has no length.")
        out, size = [], 0
        while True:
            line = self.rfile.readline(64).split(b";")[0].strip()
            try:
                n = int(line, 16)
            except ValueError:
                raise ConnectionResetError
            if not n:
                while self.rfile.readline(1024).strip():
                    pass
                return b"".join(out)
            size += n
            if size > LARGEST:
                raise Refused("The recording is too large.")
            out.append(self.rfile.read(n))
            self.rfile.readline(8)

    def do_POST(self):
        path, _, query = self.path.partition("?")
        path = path.rstrip("/")
        try:
            try:
                body = self.body()
            except Refused as e:
                self.close_connection = True   # the rest of it is still on its way
                return self.refuse(413 if "large" in str(e) else 411, str(e), "request_too_large" if "large" in str(e) else "invalid_request")
            if path != "/v1/recognize":
                return self.refuse(404, f"There is no {path} here.", "not_found")
            if not self.model.engine:
                return self.refuse(503, "The model is still loading.", "unavailable")
            kind, fields, file = self.headers.get("Content-Type") or "", dict(urllib.parse.parse_qsl(query)), None
            if kind.lower().startswith("multipart/form-data"):
                more, file = form(kind, body)
                fields.update(more)
            elif body:
                file = "", kind, body
            if not file or not file[2]:
                return self.refuse(400, "There is no recording in the request (send it as `file`).")
            r = self.recognize(file, fields)
            if r is None:
                self.close_connection = True
                return
            self.answer(200, r, x_token_usage=json.dumps(r["usage"]))
        except (Refused, sound.Unreadable) as e:
            self.refuse(400, str(e))
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True
        except Exception as e:
            self.failed(e)

    def failed(self, e):
        traceback.print_exc()
        lost = type(e).__name__ in ("DeviceLostError", "DeviceTimeoutError")
        try:
            self.refuse(500, f"The model stopped: {type(e).__name__}: {e}", "server_error")
        except OSError:
            pass
        self.close_connection = True
        if lost:   # nothing works after that: a fresh start is the only way back
            say("the NPU is lost to this program; ending it")
            os._exit(1)

    def recognize(self, file, fields):
        """One recording: the answer the Tiiny understands, or None when nobody waits for it any more."""
        listener, asked = self.model.listener, time.perf_counter()
        language = listener.language(fields.get("language"))
        task = (fields.get("task") or "transcribe").lower()
        if task not in listener.tasks:
            raise Refused(f"task can be {' or '.join(listener.tasks)}.")
        x = sound.read(file[2], file[0], file[1], fields.get("encoding"), whole(fields, "sample_rate", 4000, 384000), whole(fields, "channels", 1, 32))
        read = time.perf_counter()
        if not self.model.take(self.gone):
            return None
        try:
            begun = time.perf_counter()
            r = listener.transcribe(x, language, task, self.gone)
        finally:
            self.model.give()
        took = time.perf_counter() - begun
        if r is None:
            say("whoever asked hung up")
            return None
        n, seconds = r["usage"]["completion_tokens"], len(x) / sound.RATE
        spent, words = self.model.engine.spent, max(1, n)
        say(f"{seconds:.1f} s of sound in {took:.2f} s ({r['language'] or '-'}, {n} tokens, {n / took if took else 0:.0f} a second); "
            f"ear {spent['ear']:.2f} s, each token {1000 * spent['npu'] / words:.1f} ms on the NPU + {1000 * spent['put'] / words:.1f} in + {1000 * spent['take'] / words:.1f} out; file read in {read - asked:.2f} s, waited {begun - read:.2f} s; language {listener.guess}; least sure of {len(listener.notes)} (sure, silence, tokens, seconds): {sorted(listener.notes)[:4]}")
        sure = [s["sure"] for s in r["segments"]]
        return {"type": "result", "status": "completed", "is_final": True, "model": self.model.name, "language": r["language"], "duration": round(seconds, 3),
                "channel": {"alternatives": [{"transcript": r["text"], "confidence": round(math.exp(sum(sure) / len(sure)), 4) if sure else 0.0, "words": []}]},
                "segments": r["segments"], "usage": r["usage"], "timings": {"seconds": round(took, 3), "waited": round(begun - read, 3)}}

    def live(self, fields):
        self.close_connection = True
        line, whole_sound = Live(self), bytearray()
        rate = int(fields["sample_rate"]) if (fields.get("sample_rate") or "").isdigit() else sound.RATE
        line.send({"type": "speech.metadata", "model": self.model.name, "encoding": "linear16", "sample_rate": rate, "channels": 1})
        try:
            while True:
                m = line.message()
                if isinstance(m, bytes):
                    whole_sound += m
                    if len(whole_sound) > WHOLE:
                        raise Refused("The recording is too long.")
                    continue
                try:
                    kind = str(json.loads(m).get("type") or "").lower()
                except (ValueError, AttributeError):
                    continue
                if kind not in ("closestream", "finalize", "finish", "stop", "end"):
                    continue
                if whole_sound:
                    r = self.recognize(("sound.pcm", "", bytes(whole_sound)), {"encoding": "linear16", **fields})
                    whole_sound.clear()
                    if r is None:
                        return
                    line.send({**r, "speech_final": True})
                if kind != "finalize":
                    return line.close()
        except (Refused, sound.Unreadable) as e:
            line.send({"type": "error", "error": {"message": str(e), "code": "invalid_request"}})
            line.close(1008)
        except (Over, OSError):
            pass
        except Exception as e:
            traceback.print_exc()
            line.close(1011)
            if type(e).__name__ in ("DeviceLostError", "DeviceTimeoutError"):
                os._exit(1)


class Server(ThreadingHTTPServer):
    daemon_threads, allow_reuse_address, request_queue_size = True, True, 64

    def server_bind(self):   # without asking the network for this computer's name
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        socket.socket.bind(self.socket, self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = "model", self.server_address[1]


def main():
    model = Handler.model = Model(os.environ.get("MODEL_DIR") or "/model")
    server = Server(("0.0.0.0", int(os.environ.get("PORT") or 8080)), Handler)
    over = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: over.set())
    say(f"tiiny-hear {VERSION} listens on port {server.server_port}; loading {model.folder}")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=model.load, daemon=True).start()
    while not over.wait(3600):
        pass
    say("asked to stop")
    with model.turn:   # let the running recording finish if it is nearly done, then give the NPU's memory back
        model.turn.wait_for(lambda: not model.busy, 3)
    if model.engine and not model.busy:
        model.engine.close()
    os._exit(0)


if __name__ == "__main__":
    main()
