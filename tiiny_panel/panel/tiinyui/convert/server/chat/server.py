"""A small chat server for one language model that Tiiny's converter (tiiny-export) made. It runs inside the Tiiny, in the
model's own container, and speaks the OpenAI style on port 8080. No PyTorch: numpy, the tokenizer, and Tiiny's open runtime.
Models that see pictures come with pictures.py beside this file.

  GET  /health, /v1/health       200 when the model is ready, 503 while it loads
  GET  /v1/models
  POST /v1/chat/completions      streamed or not; thinking comes back as reasoning_content, wishes for a tool as tool_calls
  POST /v1/completions"""
import collections, json, os, re, select, signal, socket, sys, threading, time, traceback, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import calls   # noqa: E402
from choose import Chooser, sure   # noqa: E402
from words import Refused, Voice, Words   # noqa: E402

VERSION = "0.4.3"
LARGEST = 64 * 1024 * 1024   # bytes of a request
HALF = re.compile(rb"\\u[dD][89a-fA-F]")   # what an emoji looks like in JSON, whole or not
say = lambda *a: print(time.strftime("%H:%M:%S"), *a, flush=True)   # noqa: E731


class Model:
    """The model, and whose turn it is: one answer at a time, in the order they were asked for."""

    def __init__(self, folder):
        self.folder, self.name = folder, os.environ.get("MODEL_NAME") or ""
        self.engine = self.words = self.eyes = self.error = self.known = None
        self.turn, self.waiting, self.busy = threading.Condition(), collections.deque(), False

    def load(self):
        try:
            began = time.time()
            root = self.folder
            if not os.path.exists(os.path.join(root, "config.json")):   # one folder further down, perhaps
                inside = [e.path for e in os.scandir(root) if os.path.exists(os.path.join(e.path, "config.json"))]
                root = inside[0] if inside else root
            from engine import Engine
            engine = Engine(root)
            say(f"on the NPU after {time.time() - began:.1f} s, {engine.weights.total_device_bytes / 1e6:.0f} MB of weights")
            words = Words(os.path.join(root, engine.config.get("tokenizer_dir") or "."))
            about = json.load(open(os.path.join(root, "server.json"), encoding="utf-8")) if os.path.exists(os.path.join(root, "server.json")) else {}
            self.known = about.get("vocab")   # words after this one only fill up the list: never choose them
            engine.context = min(engine.context, about.get("context") or engine.context)   # no further than it was trained for
            engine.read(words.tokens("Hello"))   # the first run is the slow one: here, not in somebody's first question
            engine.write(engine.held[-1])
            engine.clear()
            if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "pictures.py")):
                import pictures
                self.eyes = pictures.eyes(root, engine.config, engine.weights, words)
                if self.eyes:
                    self.eyes.see(self.eyes.open(pictures.BLANK))
            self.name = self.name or engine.config.get("model_name") or "model"
            self.words, self.engine = words, engine
            say(f"{self.name} is ready after {time.time() - began:.1f} s; context {engine.context} tokens")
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


def number(body, key, default, low, high, kind=float):
    v = body.get(key)
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not low <= v <= high:
        raise Refused(f"{key} must be a number from {low} to {high}.")
    return kind(v)


def shown(part):
    """The picture in this part of a message, however the asking app writes it; None if it's no picture."""
    if part.get("type") in ("image_url", "input_image", "image"):
        return part.get("image_url") or part.get("source") or part.get("image") or ""
    return None


def plain(messages, eyes=None):
    """The messages the way a chat template wants them, their text as one string each; and their pictures, in order."""
    if not isinstance(messages, list) or not messages:
        raise Refused("messages must be a list with at least one message.")
    out, shots = [], []
    clean = eyes.plain if eyes else lambda text: text
    for m in messages:
        if not isinstance(m, dict) or not isinstance(m.get("role"), str):
            raise Refused("Each message needs a role and content.")
        m, c = dict(m), m.get("content")
        if m["role"] == "developer":   # OpenAI's newer name for it, which many templates don't know
            m["role"] = "system"
        if isinstance(c, list):
            parts = []   # texts that follow each other become one
            for p in c:
                picture = shown(p) if isinstance(p, dict) else None
                if picture is not None and eyes:
                    shots.append(picture)
                    parts.append({"type": "image"})
                elif picture is not None or not isinstance(p, dict) or p.get("type") not in ("text", "input_text"):
                    raise Refused("This model reads text and sees pictures. It can't take anything else." if eyes else "This model reads text only.")
                elif parts and parts[-1]["type"] == "text":
                    parts[-1]["text"] += "\n" + clean(str(p.get("text") or ""))
                else:
                    parts.append({"type": "text", "text": clean(str(p.get("text") or ""))})
            m["content"] = parts if any(p["type"] == "image" for p in parts) else "".join(p["text"] for p in parts)
        elif c is None:
            m["content"] = ""
        elif isinstance(c, str):
            m["content"] = clean(c)
        else:
            raise Refused("content must be text.")
        asked = m.get("tool_calls") or []
        if not isinstance(asked, list) or any(not isinstance(a, dict) or not isinstance(a.get("function"), dict) for a in asked):
            raise Refused("tool_calls must be a list of calls, each with its function.")
        for f in (a["function"] for a in asked):   # templates want the arguments as an object
            if isinstance(f.get("arguments"), str):
                try:
                    f["arguments"] = json.loads(f["arguments"].strip() or "{}")
                except (ValueError, RecursionError):
                    pass
        if m["role"] == "system" and len(out) == 1 and out[0]["role"] == "system":   # most templates know one of them, at the beginning
            out[0]["content"] = "\n\n".join(filter(None, (out[0]["content"], m["content"])))
            continue
        out.append(m)
    return out, shots


def template_words(body):
    """How the request wants the model to think, in the words the chat template knows."""
    more = dict(body["chat_template_kwargs"]) if isinstance(body.get("chat_template_kwargs"), dict) else {}
    for k in ("self", "messages", "tools", "add_generation_prompt"):
        more.pop(k, None)
    if isinstance(body.get("enable_thinking"), bool):
        more.setdefault("enable_thinking", body["enable_thinking"])
    if isinstance(body.get("thinking"), dict) and body["thinking"].get("type") in ("enabled", "disabled"):
        more.setdefault("enable_thinking", body["thinking"]["type"] == "enabled")
    if body.get("reasoning_effort") == "none":
        more.setdefault("enable_thinking", False)
    return more


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "tiiny-llm/" + VERSION
    timeout = 120
    model = None

    def log_message(self, *a):
        pass

    def answer(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def refuse(self, code, text, kind="invalid_request_error"):
        self.answer(code, {"error": {"message": text, "type": kind, "code": code}})

    def gone(self):
        """Did whoever asked hang up?"""
        try:
            p = select.poll()
            p.register(self.connection, select.POLLIN)
            return bool(p.poll(0)) and self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def do_GET(self):
        path, m = self.path.split("?")[0].rstrip("/"), self.model
        if path in ("/health", "/v1/health"):
            if m.error:
                return self.answer(500, {"status": "error", "error": m.error})
            return self.answer(200, {"status": "ok"}) if m.engine else self.answer(503, {"status": "loading"})
        if path == "/v1/models":
            data = [{"id": m.name, "object": "model", "owned_by": "tiiny-export", "context_window": m.engine.context}] if m.engine else []
            return self.answer(200, {"object": "list", "data": data})
        self.refuse(404, f"There is no {path or '/'} here.", "not_found")

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")
        n = self.headers.get("Content-Length")
        if not (n or "").isdigit() or int(n) > LARGEST:
            self.close_connection = True
            return self.refuse(411 if not n else 413, "The request has no length, or is too large.")
        raw = self.rfile.read(int(n))
        if path not in ("/v1/chat/completions", "/v1/completions"):
            return self.refuse(404, f"There is no {path} here.", "not_found")
        if not self.model.engine:
            return self.refuse(503, "The model is still loading.", "unavailable")
        self.streaming = False
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError
            if HALF.search(raw):   # half an emoji can't be read: some apps cut their texts in the middle of one
                body = json.loads(json.dumps(body, ensure_ascii=False).encode("utf-8", "replace"))
        except (ValueError, RecursionError):
            return self.refuse(400, "The request isn't JSON.")
        try:
            self.complete(body, chat=path.endswith("chat/completions"))
        except Refused as e:
            self.refuse(400, str(e))
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True
        except Exception as e:
            traceback.print_exc()
            lost = type(e).__name__ in ("DeviceLostError", "DeviceTimeoutError")
            text = f"The model stopped: {type(e).__name__}: {e}"
            try:
                self.event({"error": {"message": text, "type": "server_error", "code": 500}}) if self.streaming else self.refuse(500, text, "server_error")
            except OSError:
                pass
            self.close_connection = True
            if lost:   # nothing works after that: a fresh start is the only way back
                say("the NPU is lost to this program; ending it")
                os._exit(1)

    def event(self, obj):
        b = b"data: " + (obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode()) + b"\n\n"
        self.wfile.write(b"%x\r\n%s\r\n" % (len(b), b))

    def complete(self, body, chat):
        w, e, d, eyes, shots, tools = self.model.words, self.model.engine, self.model.words.defaults, self.model.eyes, [], None
        if chat:
            messages, pictures = plain(body.get("messages"), eyes)
            if eyes and len(pictures) > eyes.MANY:
                raise Refused(f"These are {len(pictures)} pictures. This model takes {eyes.MANY} at most, with those of earlier questions.")
            shots = [eyes.open(x) for x in pictures]
            tools = calls.offered(body, w.begins)
            ids = w.prompt(messages, tools, **template_words(body))
            if shots:
                ids = eyes.place(ids, shots)
        else:
            if not isinstance(body.get("prompt"), str) or not body["prompt"]:
                raise Refused("prompt must be text.")
            ids = w.tokens(body["prompt"])
        if not 0 < len(ids) < e.context:
            raise Refused(f"The request is {len(ids)} tokens long; this model takes at most {e.context - 1}.")
        limit = body.get("max_completion_tokens", body.get("max_tokens"))
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int)):
            raise Refused("max_tokens must be a whole number.")
        room = e.context - len(ids)
        limit = room if limit is None or limit < 0 else min(limit, room)
        stops = body.get("stop") or []
        stops = [stops] if isinstance(stops, str) else stops
        if not isinstance(stops, list) or len(stops) > 16 or any(not isinstance(s, str) for s in stops):
            raise Refused("stop must be text, or a list of at most 16 texts.")
        sampled = d.get("do_sample", True)
        seed = body.get("seed")
        choose = Chooser(number(body, "temperature", d.get("temperature", 0.7) if sampled else 0.0, 0, 5), number(body, "top_k", d.get("top_k", 40), -1, 1e6, int),
                         number(body, "top_p", d.get("top_p", 0.95), 0, 1) or 1e-6, number(body, "min_p", 0.0, 0, 1), number(body, "repetition_penalty", d.get("repetition_penalty", 1.0), 0.01, 10),
                         number(body, "presence_penalty", 0.0, -10, 10), number(body, "frequency_penalty", 0.0, -10, 10), seed if isinstance(seed, int) and seed >= 0 else None)
        choose.saw(ids if choose.repetition != 1.0 else [])
        tops = (number(body, "top_logprobs", 0, 0, 20, int) if body.get("logprobs") is True else None) if chat else None   # how sure it was of each word: on request
        voice = Voice(w, chat and w.thinking(ids), stops, tools)
        name, made_at = body.get("model") if isinstance(body.get("model"), str) else self.model.name, int(time.time())
        rid = ("chatcmpl-" if chat else "cmpl-") + uuid.uuid4().hex[:24]
        kind = ("chat.completion" if chat else "text_completion") + (".chunk" if chat and body.get("stream") else "")
        frame = lambda choices, **more: {"id": rid, "object": kind, "created": made_at, "model": name, "choices": choices, **more}   # noqa: E731
        stream = bool(body.get("stream"))
        parts = {"content": [], "reasoning_content": []}
        notes, told, heard = [], 0, time.time()   # (how sure it was of each token), how many of these were sent, and when anything was

        def fresh():
            nonlocal told
            new, told = notes[told:], len(notes)
            return {"logprobs": {"content": new}} if tops is not None else {}

        def send(pieces):
            nonlocal heard
            for part, text in pieces:
                parts[part].append(text)
                if stream:
                    heard = time.time()
                    self.event(frame([{"index": 0, "delta": {part: text}, "finish_reason": None, **fresh()}] if chat else [{"index": 0, "text": text, "finish_reason": None}]))

        asked = time.perf_counter()
        if not self.model.take(self.gone):
            self.close_connection = True
            return
        try:
            begun = time.perf_counter()
            if stream:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.streaming = True
                if chat:
                    self.event(frame([{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]))
            made, why = 0, "length"
            for shot in shots:
                eyes.see(shot)
            looked = time.perf_counter()
            scores = e.read(ids, self.gone, body.get("cache_prompt") is False, shots) if limit else None
            read = time.perf_counter()
            while scores is not None:
                token = choose(scores[:self.model.known])
                if token in w.ends and voice.thinking:   # it ended inside its thought, and there would be no answer: close the thought, and it gives one
                    token = w.answer
                if tops is not None:
                    p, best = sure(scores[:self.model.known], token, tops)
                    notes.append({**w.named(token, p), "top_logprobs": [w.named(*b) for b in best]})
                if token in w.ends:
                    why = "stop"
                    break
                made += 1
                choose.saw([token])
                send(voice.add(token))
                if stream and chat and time.time() - heard > 5:   # a long call for a tool is only sent when it's complete: a sign of life
                    heard = time.time()
                    self.event(frame([{"index": 0, "delta": {}, "finish_reason": None}]))
                if voice.stopped:
                    why = "stop"
                    break
                if made >= limit:
                    break
                if self.gone():
                    why = "gone"
                    break
                scores = e.write(token)
            wrote, reused = time.perf_counter(), e.reused if limit else 0
        finally:
            self.model.give()
        if why == "gone" or (limit and not made and why != "stop"):
            say(f"whoever asked hung up after {made} tokens")
            self.close_connection = True
            return
        send(voice.end())
        asks = [{"id": uuid.uuid4().hex[:9], "type": "function", "function": {"name": n, "arguments": json.dumps(a, ensure_ascii=False)}} for n, a in voice.calls]
        asks = asks[:1] if body.get("parallel_tool_calls") is False else asks
        why = "tool_calls" if asks else why
        new, t1, t2 = len(ids) - reused, read - begun, wrote - read
        usage = {"prompt_tokens": len(ids), "completion_tokens": made, "total_tokens": len(ids) + made, "prompt_tokens_details": {"cached_tokens": reused}}
        timings = {"cache_n": reused, "prompt_n": new, "prompt_ms": round(t1 * 1e3, 1), "prompt_per_second": round(new / t1, 1) if t1 else 0,
                   "predicted_n": made, "predicted_ms": round(t2 * 1e3, 1), "predicted_per_second": round((made - 1) / t2, 1) if made > 1 and t2 else 0}
        say(f"read {new} (+{reused} kept) in {t1:.2f} s, wrote {made} in {t2:.2f} s ({timings['predicted_per_second']} a second), waited {begun - asked:.2f} s, {why}"
            + (f"; {len(shots)} pictures took {looked - begun:.2f} s of the reading" if shots else ""))
        if stream:
            if asks:
                self.event(frame([{"index": 0, "delta": {"tool_calls": [{"index": i, **a} for i, a in enumerate(asks)]}, "finish_reason": None}]))
            self.event(frame([{"index": 0, "delta": {}, "finish_reason": why, **fresh()}] if chat else [{"index": 0, "text": "", "finish_reason": why}]))
            self.event(frame([], usage=usage, timings=timings))
            self.event(b"[DONE]")
            self.wfile.write(b"0\r\n\r\n")
            return
        text = {k: "".join(v) for k, v in parts.items()}
        message = {"role": "assistant", "content": text["content"], **({"reasoning_content": text["reasoning_content"]} if text["reasoning_content"] else {}), **({"tool_calls": asks} if asks else {})}
        self.answer(200, frame([{"index": 0, "message": message, "finish_reason": why, **fresh()}] if chat else [{"index": 0, "text": text["content"], "finish_reason": why}], usage=usage, timings=timings))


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
    say(f"tiiny-llm {VERSION} listens on port {server.server_port}; loading {model.folder}")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=model.load, daemon=True).start()
    while not over.wait(3600):
        pass
    say("asked to stop")
    with model.turn:   # let the running token finish, then give the NPU's memory back
        model.turn.wait_for(lambda: not model.busy, 3)
    if model.engine and not model.busy:
        if model.eyes:
            model.eyes.close()
        model.engine.close()
    os._exit(0)


if __name__ == "__main__":
    main()
