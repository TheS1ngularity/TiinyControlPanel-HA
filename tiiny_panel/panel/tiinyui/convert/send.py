"""A model file (*.tiinymodel.tar.zst) on its way to your Tiiny. TiinyOS takes them since service 0.1.62:
  POST   …/import/uploads {filename, size}        -> {upload_id, chunk_size, total_chunks}
  PUT    …/import/uploads/ID/chunks/N              a piece (any order, a few at once; pieces that arrived stay there)
  POST   …/import/uploads/ID/complete {sha256}
  POST   …/import/local/inspect {upload_id}        what it is, and what's wrong with it; changes nothing
  POST   …/import/local {upload_id}                adds it: a stream of events
  DELETE …/import/uploads/ID                       takes it back
Under /api/v1/… the Tiiny's web server refuses large pieces; its own pages use /services/model/…, and so does this."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import socket
import struct
import threading
import time
import urllib.parse
import weakref
from concurrent.futures import ThreadPoolExecutor

from .. import device
from ..common import BadRequest, DeviceError, error_message

BASE = "/services/model/api/v1/models/import"
SINCE = "0.1.62"
AT_ONCE = 4
PAUSES = (2, 4, 8, 15, 30)
DAMAGED = "DAMAGED"    # the code of a file whose checksum is another one
ID = re.compile(r"[\w.\-]{1,200}", re.A)


class Refused(BadRequest):
    """The Tiiny doesn't take this file."""
    answer, code = 0, ""   # the number and the code word of its answer


class Full(Refused):
    """The Tiiny has as many files under way as it takes."""


class Spoiled(BadRequest):
    """The file isn't what it was any more, on this computer."""


class Line:
    """The connections to the Tiiny for one file. cut() ends them all at once: a Tiiny that has gone silent would otherwise keep
    everybody waiting for minutes, and it doesn't free an upload's place while a piece of it still arrives."""

    def __init__(self, resolve):
        self.resolve, self.lock, self.socks, self.over = resolve, threading.Lock(), weakref.WeakSet(), False

    def __call__(self) -> dict:
        """Where the Tiiny is, for a request that can be cut."""
        return dict(self.resolve(), opened=self._opened)

    def _opened(self, sock):
        with self.lock:
            if self.over:
                raise OSError("it was stopped")
            self.socks.add(sock)

    def cut(self):
        with self.lock:
            self.over, socks = True, list(self.socks)
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:   # it's closed already
                pass


def patiently(line: Line, ask, check=lambda: None, late=None):
    """Ask the Tiiny something that can take it minutes. Stop (check) ends the wait at once, and with it the line's connections.
    `late` gets an answer that comes when nobody waits for it any more."""
    lock, over, got = threading.Lock(), threading.Event(), {}

    def work():
        try:
            mine = {"answer": ask()}
        except BaseException as e:   # noqa: BLE001: whoever waits gets it
            mine = {"error": e}
        with lock:
            got.update(mine)
            missed = got.get("gone")
        over.set()
        if missed and late and "answer" in mine:
            late(mine["answer"])
    threading.Thread(target=work, daemon=True).start()   # a daemon: the panel can end meanwhile
    try:
        while not over.wait(0.4):
            check()
    except BaseException:
        with lock:
            got["gone"], came = True, "answer" in got
        if late and came:   # just now
            threading.Thread(target=late, args=(got["answer"],), daemon=True).start()
        line.cut()
        raise
    if "error" in got:
        raise got["error"]
    return got["answer"]


def _call(info, method, path, body=None, timeout=60):
    status, data, text = device.call(info, "core", method, BASE + path, body=body, timeout=timeout)
    if status in (404, 405, 501) and not isinstance(data, dict):   # its web server doesn't know the address
        raise Refused(f"Your Tiiny can't take model files yet. That came with TiinyOS service {SINCE}: update your Tiiny under System, then try again.")
    if status == 409 and "LOCAL_UPLOAD_TOO_MANY" in str(data):
        raise Full("Your Tiiny takes two model files at a time, and two are on their way or were left halfway, perhaps by another app or computer. "
                   "Wait until one is through, then try again. One that was left halfway goes by itself after a day.")
    if not 200 <= status < 300:
        e = (Refused if status < 500 else DeviceError)(error_message(data, text, status))
        why = data.get("error") if isinstance(data, dict) else None
        e.answer, e.code = status, str(why.get("code") or "") if isinstance(why, dict) else ""
        raise e
    return data if isinstance(data, dict) else {}


def complete(info, up: dict, sha256: str):
    """Every piece is there. The Tiiny puts them together and says which checksum that has. It doesn't mind when that isn't the
    one it was told (seen 2026-12-23), so it's compared here."""
    until = time.monotonic() + 300
    while True:
        try:
            got = _call(info, "POST", f"/uploads/{up['id']}/complete", {"sha256": sha256}, timeout=600).get("sha256")
            break
        except Refused as e:
            if e.code != "LOCAL_UPLOAD_IN_USE" or time.monotonic() > until:   # else it's still at it, since somebody pressed Stop just then
                raise
            time.sleep(2)
    if got and str(got).lower() != sha256:
        e = Refused("The file got damaged on its way to your Tiiny.")
        e.answer, e.code = 422, DAMAGED
        raise e


def link(info) -> str:
    """Which way a file goes to the Tiiny: "usb" (the cable), "home" (the home network) or "away" (Tailscale). Over the cable
    it's often ten times as fast, so times are guessed and remembered for each way."""
    if info.get("via") == "tailscale":
        return "away"
    try:
        import fcntl
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((info["address"], 9))     # sends nothing: only asks this computer which way it would go
            mine = s.getsockname()[0]
            for _, name in socket.if_nameindex():
                try:
                    if socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", name[:15].encode()))[20:24]) == mine:
                        return "usb" if "/usb" in os.path.realpath(f"/sys/class/net/{name}/device") else "home"
                except OSError:
                    continue
    except (OSError, ImportError, AttributeError, KeyError, ValueError):
        pass
    return "home"


def room(info, size: int) -> str:
    """Why a file of this size doesn't fit on the Tiiny; "" when it does, or when the Tiiny can't be asked."""
    disk = device.disk_usage(info)
    free = disk["total_bytes"] - disk["used_bytes"] if disk else None
    if free is not None and free < size * 2.3:   # the file, and what is in it, for a moment both
        return f"There isn't enough room on your Tiiny: this needs {size * 2.3 / 1e9:.1f} GB for a moment, and {free / 1e9:.1f} GB are free. Remove a model you don't use, then try again."
    return ""


def takes(info) -> str:
    """Why this Tiiny can't take model files; "" when it can, or can't be asked right now."""
    try:
        _call(info, "GET", "/uploads", timeout=15)
    except Refused as e:
        return str(e)
    except DeviceError:
        pass
    return ""


def begin(info, name: str, size: int, spare=(), check=lambda: None) -> dict:
    """Tell the Tiiny that a file is coming: {"id", "piece", "count"}. It takes one of two places there for a day, so somebody has to
    know about it: see kept(). `spare`: each step of it gives up one of the panel's own uploads, the least useful first; that's
    done while there's no place for this one."""
    why = room(info, size)
    if why:
        raise Refused(why)
    spare = iter(spare)
    while True:
        check()
        try:
            d = _call(info, "POST", "/uploads", {"filename": name, "size": size})
            break
        except Full:
            check()
            if next(spare, None) is None:
                raise
    if not ID.fullmatch(str(d.get("upload_id") or "")) or not isinstance(d.get("chunk_size"), int) or d["chunk_size"] < 1:
        raise DeviceError("Your Tiiny's answer to a new upload couldn't be read.")
    return {"id": d["upload_id"], "piece": d["chunk_size"], "count": -(-size // d["chunk_size"])}


def kept(info, up: dict, keep) -> dict:
    """Write down that there is this upload; when that fails (a full disk), give its place on the Tiiny back."""
    try:
        keep(up)
    except BaseException:
        take_back(info, up, 5)
        raise
    return up


def arrived(info, up: dict):
    """The numbers of the pieces that are there already; None when the Tiiny doesn't know this upload any more."""
    try:
        d = _call(info, "GET", "/uploads/" + up["id"])
    except Refused:
        return None
    got = next((d[k] for k in ("received", "received_chunks", "uploaded_chunks") if isinstance(d.get(k), list)), [])
    return {n for n in got if isinstance(n, int)}


def put(info, up: dict, n: int, data, size: int):
    """One piece. `data`: bytes, or something that gives them bit by bit."""
    conn, resp = device.device_open(info, "core", "PUT", f"{BASE}/uploads/{up['id']}/chunks/{n}", body=data, timeout=180,
                                    headers={"Content-Type": "application/octet-stream", "Content-Length": str(size)})
    try:
        raw = resp.read(1 << 20)
    except (OSError, http.client.HTTPException) as e:
        raise DeviceError(f"The connection to your Tiiny dropped: {e}")
    finally:
        conn.close()
    if not 200 <= resp.status < 300:
        text = raw.decode("utf-8", "replace")
        try:
            d = json.loads(text)
        except ValueError:
            d = None
        kind = DeviceError if resp.status >= 500 or resp.status in (408, 429) else Refused
        raise kind(error_message(d, text, resp.status))


def upload(line: Line, path, size: int, name: str, sha256: str, up: dict = None, *, spare=(), keep=lambda up: None, check=lambda: None, tell=lambda done, total: None) -> dict:
    """Send a file, a few pieces at once. A piece that got lost is sent again; an upload that was cut off goes on. `keep` gets the
    upload as soon as there is one, and None when it's worth nothing any more."""
    have = patiently(line, lambda: arrived(line(), up), check) if up else None
    if have is None:   # this question isn't cut off by Stop: its answer has to be known, to give the place back
        up = patiently(line, lambda: begin(line.resolve(), name, size, spare, check), check, late=lambda up: take_back(line.resolve(), up, 20))
        kept(line(), up, keep)
        have = set()
    piece, lock, stop = up["piece"], threading.Lock(), threading.Event()
    sizes = {n: min(piece, size - n * piece) for n in range(up["count"])}
    done = {n: sizes[n] for n in have if n in sizes}

    def one(n):
        for tries in range(len(PAUSES) + 1):
            if stop.is_set():
                return

            def pieces():
                left = sizes[n]
                with open(path, "rb") as f:
                    f.seek(n * piece)
                    while left:
                        if stop.is_set():
                            raise OSError("stopped")
                        b = f.read(min(1 << 18, left))
                        if not b:
                            raise OSError("the file got shorter")
                        left -= len(b)
                        yield b
                        with lock:
                            done[n] = done.get(n, 0) + len(b)
            with lock:
                done[n] = 0
            try:
                put(line(), up, n, pieces(), sizes[n])
                return
            except DeviceError:
                if tries == len(PAUSES) or stop.is_set():
                    raise
                stop.wait(PAUSES[tries])

    pool = ThreadPoolExecutor(AT_ONCE)
    todo = [pool.submit(one, n) for n in sizes if n not in have]
    try:
        while True:
            check()
            with lock:
                tell(sum(done.values()), size)
            bad = next((t for t in todo if t.done() and t.exception()), None)
            if bad:
                raise bad.exception()
            if all(t.done() for t in todo):
                break
            time.sleep(0.4)
    except BaseException as e:
        stop.set()
        for t in todo:
            t.cancel()
        line.cut()
        if isinstance(e, Refused) and take_back(line.resolve(), up, 10):   # it doesn't take the rest of this one: next time from the beginning
            keep(None)
        raise
    finally:
        pool.shutdown(wait=False)   # one that is still connecting ends by itself in a moment, without sending anything
    try:
        patiently(line, lambda: complete(line(), up, sha256), check)
    except Refused as e:
        if e.code == DAMAGED or e.answer in (400, 409, 422) and len(arrived(line(), up) or ()) >= up["count"]:   # all of it is there, and still
            if take_back(line(), up, 10):                                                                        # it's wrong: the same
                keep(None)
        if e.code == DAMAGED and checksum(path, check) != sha256:
            raise Spoiled("The finished file got damaged on this computer's disk.")
        raise BadRequest(f"{e} Press Continue to send it again.")
    return up


def checksum(path, check=lambda: None) -> str:
    """The sha256 of a file; "" when it can't be read any more."""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for b in iter(lambda: f.read(1 << 22), b""):
                check()
                h.update(b)
    except OSError:
        return ""
    return h.hexdigest()


def look(info, up: dict) -> dict:
    """What the Tiiny says about a file that arrived. Nothing is added by this."""
    d = _call(info, "POST", "/local/inspect", {"upload_id": up["id"]}, timeout=180)
    part = lambda k: d[k] if isinstance(d.get(k), dict) else {}   # noqa: E731
    words = lambda x: [str((i.get("message") or i.get("code") or i) if isinstance(i, dict) else i)[:300] for i in (x if isinstance(x, list) else [])]   # noqa: E731
    errors = words(d.get("errors"))
    if d.get("missing"):
        errors.append("It doesn't say everything the Tiiny needs to know: " + ", ".join(words(d["missing"])) + " missing.")
    if part("disk").get("ok") is False and part("disk").get("required_bytes"):   # it says 0 for a file it can't read
        errors.append(f"There isn't enough room on your Tiiny: this needs {part('disk')['required_bytes'] / 1e9:.1f} GB for a moment.")
    return {"errors": errors, "warnings": words(d.get("warnings")), "about": part("manifest"), "image": part("image")}


def take_back(info, up: dict, wait_for: float = 0) -> bool:
    """Give an upload's place on the Tiiny free again; is it gone? The Tiiny refuses while a piece of it still arrives, so it's
    asked again for up to `wait_for` seconds. (What is never taken back goes by itself after a day.)"""
    until = time.monotonic() + wait_for
    while True:
        try:
            _call(info, "DELETE", "/uploads/" + up["id"], timeout=20)
            return True
        except Refused as e:
            if e.answer in (404, 410):
                return True
        except (BadRequest, DeviceError):
            pass
        if time.monotonic() > until:
            return False
        time.sleep(0.5)


def add(resolve, up: dict, model: str = "", *, tell=lambda share, what: None) -> str:
    """Add the model that arrived (`model`: its id, as far as it's known); its id on the Tiiny. This runs on when the panel
    stops listening."""
    conn, resp = device.device_open(resolve(), "core", "POST", BASE + "/local", body=json.dumps({"upload_id": up["id"]}).encode(), timeout=600,
                                    headers={"Content-Type": "application/json", "Accept": "text/event-stream"})
    try:
        if resp.status != 200:
            text = resp.read(1 << 20).decode("utf-8", "replace")
            try:
                d = json.loads(text)
            except ValueError:
                d = None
            raise Refused(error_message(d, text, resp.status))
        for row in resp:
            row = row.decode("utf-8", "replace").strip()
            if not row.startswith("data:"):
                continue
            try:
                d = json.loads(row[5:])
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            model = str(d.get("model_id") or model)
            status, bad = str(d.get("status") or ""), d.get("error")
            if bad or status in ("failed", "error", "cancelled"):
                raise Refused("Your Tiiny couldn't add the model: " + (error_message(d, "", 500) if bad else str(d.get("message") or status)))
            if isinstance(d.get("progress"), (int, float)):
                tell(min(1.0, d["progress"] / 100), str(d.get("stage") or ""))
            if d.get("event") == "done" or status == "downloaded":
                return model
    except (OSError, http.client.HTTPException):
        pass   # the connection dropped: the Tiiny goes on by itself, see below
    finally:
        conn.close()
    if turned_up(resolve, model):   # the stream ended early
        return model
    raise DeviceError("Your Tiiny stopped answering while it added the model. Look at the list of models in a minute; if it isn't there, try again.")


def turned_up(resolve, model: str, looks: int = 100, check=lambda: None, patient=True) -> bool:
    """The Tiiny was adding a model when we lost sight of it: is it in the list by now? It may take a while; a model that isn't
    even listed is waited for `looks` times. A Tiiny that doesn't answer is waited for, too, unless `patient` is False: then
    that is said, since nobody knows whether the model is there."""
    until = time.monotonic() + 300
    while time.monotonic() < until:
        time.sleep(3)
        check()
        try:
            m = next((m for m in device.list_models(resolve()) if m["id"] == model), None)
        except (DeviceError, BadRequest) as e:
            if not patient:
                raise DeviceError(str(e))
            continue
        if m and m.get("status") in ("downloaded", "running"):
            return True
        if m and re.search("fail|error", str(m.get("status")), re.I):
            return False
        looks -= not m
        if looks <= 0:
            return False
    return False
