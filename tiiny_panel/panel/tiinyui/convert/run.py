"""A model on its way to your Tiiny, in steps the page can show: the converter, the download, the conversion, sending.

One at a time. How far each one got is kept on disk (jobs/ID.json), so a stop, a full disk or a restarted panel costs
only the step it happened in: "Continue" skips what's done already. The converter runs with low priority and without any of
this computer's settings or keys; when memory or disk space runs out, it is stopped before the computer suffers."""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .. import VERSION
from ..common import BadRequest, DeviceError, atomic_write, disk_full, new_id
from ..jobs import Cancelled
from . import catalog, fetch, hub, package, send
from .kit import MARK, Kit, Rate, all_of, clean_env, end, gb, parts, short_way, size_of

HERE = Path(__file__).resolve().parent
STEPS = (("kit", "Set up the converter"), ("download", "Download the model"), ("convert", "Convert it"), ("send", "Send it to your Tiiny"))
LOW_MEMORY = 450_000_000       # bytes: with less than this left for a few seconds, the converter is stopped
LOW_DISK = 700_000_000
LOOK_TIME = 180                # seconds for a look at a model's words and its template; it takes a few
HALF = ".half"                 # the end of the name of a finished file while it's copied to its place
CONVERTER = ["-m", "tiiny_export.cli"]
SPEEDS = {"down": 8e6, "up-usb": 30e6, "up-home": 6e6, "up-away": 2e6, "craft": 1.0}   # first guesses: bytes a second (see send.link), and this computer compared with the one the times were measured on
TYPES = {"chat": ("Text Generation", ["main"], "Text"), "sees": ("Image-Text-to-Text", ["main"], "Text,Image"), "speech": ("ASR", ["asr"], "Audio")}


def memory() -> dict:
    """Bytes of memory this computer has, and has left: {"total", "free"}. In a container, what the container may use."""
    total = free = 0
    try:
        seen = dict(re.findall(r"^(MemTotal|MemAvailable):\s+(\d+) kB", Path("/proc/meminfo").read_text(), re.M))
        total, free = int(seen.get("MemTotal", 0)) * 1024, int(seen.get("MemAvailable", 0)) * 1024
    except (OSError, ValueError):
        pass
    for most, used, stat in (("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.stat"),
                             ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes", "/sys/fs/cgroup/memory/memory.stat")):
        try:
            limit, now = int(Path(most).read_text()), int(Path(used).read_text())
            idle = int((re.search(r"^(?:total_)?inactive_file (\d+)", Path(stat).read_text(), re.M) or [0, 0])[1])
        except (OSError, ValueError):   # "max", or no such file: no limit
            continue
        if 0 < limit < (total or 1 << 62):
            total, free = limit, min(free, max(0, limit - now + idle))
        break
    return {"total": total, "free": free}


def used_by(mark: str) -> int:
    """Bytes of memory a program and all it started take. What they share counts once; files they read (the model itself)
    don't count, since the system gives that memory back by itself."""
    total = 0
    for p in all_of(mark):
        try:
            rows = dict(re.findall(r"^(Pss_Anon|Pss_Shmem|Pss):\s+(\d+)", Path(f"/proc/{p}/smaps_rollup").read_text(), re.M))
            total += (int(rows["Pss_Anon"]) + int(rows.get("Pss_Shmem") or 0) if "Pss_Anon" in rows else int(rows["Pss"])) * 1024
        except (OSError, KeyError, ValueError):
            pass
    return total


class Shelf:
    """What is kept on disk about conversions."""

    def __init__(self, base: Path):
        self.base = base
        for d in ("jobs", "files"):
            (base / d).mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()

    def save(self, run: dict):
        run["updated"] = time.time()
        atomic_write(self.base / "jobs" / (run["id"] + ".json"), json.dumps(run, ensure_ascii=False, indent=1))

    def get(self, rid) -> dict:
        try:
            if re.fullmatch(r"c[0-9a-f]{12}", rid or ""):
                return json.loads((self.base / "jobs" / (rid + ".json")).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        raise BadRequest("There is no such conversion any more.")

    def all(self) -> list:
        out = []
        for p in (self.base / "jobs").glob("c*.json"):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return sorted((r for r in out if isinstance(r, dict) and r.get("id")), key=lambda r: -(r.get("created") or 0))

    def coming(self, add=None, drop=None) -> list:
        """The uploads begun for files from elsewhere. Kept on disk: one that was left behind can be taken back after a restart, too."""
        p = self.base / "uploads.json"
        with self.lock:
            try:
                d = {str(k): t for k, t in json.loads(p.read_text(encoding="utf-8")).items() if time.time() - t < 2 * 86400}
            except (OSError, ValueError, AttributeError, TypeError):
                d = {}
            if add or drop:
                d.pop(drop, None)
                atomic_write(p, json.dumps({**d, **({add: time.time()} if add else {})}))
            return list(d)

    def log(self, run: dict, line: str):
        """One line for the log; the panel's own folder isn't spelled out in it, so it can be shown to others."""
        try:
            with self.lock, open(self.base / "jobs" / (run["id"] + ".log"), "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {line.replace(str(self.base), '…')}\n")
        except OSError:   # a full disk is said where it matters
            pass

    def speeds(self) -> dict:
        try:
            d = json.loads((self.base / "speeds.json").read_text(encoding="utf-8"))
            return {**{k: d[k] if isinstance(d.get(k), (int, float)) and d[k] > 0 else v for k, v in SPEEDS.items()}, "known": {k: k in d for k in SPEEDS}}
        except (OSError, ValueError, TypeError):
            return {**SPEEDS, "known": {k: False for k in SPEEDS}}

    def learn(self, **what):
        d = self.speeds()
        known = {k: d[k] for k in SPEEDS if d["known"][k]}
        known.update({k: v for k, v in what.items() if v and v > 0})
        atomic_write(self.base / "speeds.json", json.dumps(known))

    def model_dir(self, run: dict) -> Path:
        return Path(run["folder"]) if run.get("folder") else self.base / "models" / f"{run['repo'].replace('/', '--')}@{run['sha'][:12]}"

    def leftovers(self, run: dict) -> int:
        """Bytes on this computer that a conversion which isn't finished still holds."""
        held = [self.base / "work" / run["id"]] + ([] if run.get("folder") else [self.model_dir(run)])
        return sum(size_of(d) for d in held if d.exists())

    def clear(self, run: dict, download=True):
        """Take away what a conversion left: its work, and the model as it was downloaded (unless another one needs it)."""
        shutil.rmtree(self.base / "work" / run["id"], ignore_errors=True)
        if download and not run.get("folder"):
            d = self.model_dir(run)
            others = [r for r in self.all() if r["id"] != run["id"] and r["state"] != "done" and not r.get("folder") and self.model_dir(r) == d]
            if not others and d.parent == self.base / "models":
                shutil.rmtree(d, ignore_errors=True)

    def finish(self, run: dict):
        """It's done, and that's written down before anything is cleared up: were the panel ended meanwhile, it would do all the
        work again. The next start clears up the rest then."""
        run["tidy"] = True
        self.note(run)
        self.clear(run, download=not run.get("keep"))
        if run["send"] and not run.get("save") and run.get("file"):
            self.drop_file(run)
        del run["tidy"]
        self.note(run)

    def note(self, run: dict):
        """save(), where it's no matter when it doesn't fit on the disk any more: the page finds out by itself (__init__.py, _broke_off)."""
        try:
            self.save(run)
        except OSError:
            pass

    def drop_file(self, run: dict):
        """Delete the finished file a conversion made."""
        for x in ("", ".json"):
            try:
                os.unlink(run["file"]["path"] + x)
            except OSError:
                pass
        run["file"] = None

    def forget(self, run: dict):
        self.clear(run)
        for end_ in (".json", ".log"):
            try:
                (self.base / "jobs" / (run["id"] + end_)).unlink()
            except OSError:
                pass


def there(file: dict) -> bool:
    """Is a finished file still on this computer, all of it?"""
    try:
        return os.path.getsize(file["path"]) == file["bytes"]
    except OSError:
        return False


def settle(made: Path, dest: Path):
    """Put a finished file in its place in one step: it's there as a whole or not at all, also when that place is on another disk."""
    try:
        os.replace(made, dest)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        half = Path(str(dest) + HALF)
        try:
            with open(made, "rb") as a, open(half, "wb") as b:
                shutil.copyfileobj(a, b, 1 << 22)
                b.flush()
                os.fsync(b.fileno())
            os.replace(half, dest)
        except BaseException:
            half.unlink(missing_ok=True)
            raise
        os.unlink(made)


class Steps:
    """What the page shows: each step's state, how far it is, and how long all of it still takes."""

    def __init__(self, job, run: dict, guess: dict, save=lambda: None):
        self.job, self.run, self.save = job, run, save
        self.guess = dict(guess)     # seconds each step will take, as far as anyone knows
        self.rows = [{"key": k, "title": t, "state": "todo", "share": 0.0, "text": ""} for k, t in STEPS if k in guess]
        self.began, self.told = time.time(), 0
        self.fixed = False           # what it's doing right now can't be stopped
        self.took = {}

    def row(self, key):
        return next(r for r in self.rows if r["key"] == key)

    def start(self, key, text=""):
        self.at = key
        self.took[key] = time.time()
        self.row(key).update(state="now", text=text, share=0.0)
        self.run["step"] = key
        self.save()      # should the panel be stopped now, it knows where it was
        self.show(force=True)

    def tell(self, share=None, text=None, left=None):
        """How far this step is; `left`: seconds until it's done, when that's known."""
        r = self.row(self.at)
        if share is not None:
            r["share"] = max(r["share"], min(1.0, share))
        if text is not None:
            r["text"] = text
        r["left"] = left
        self.show()

    def done(self, key, text=""):
        self.row(key).update(state="done", share=1.0, text=text, left=0)
        self.took[key] = time.time() - self.took.get(key, time.time())
        self.run.setdefault("took", {})[key] = round(self.took[key])
        self.show(force=True)

    def show(self, force=False):
        if not force and time.time() - self.told < 0.7:
            return
        self.told = time.time()
        left = sum(self.guess.get(r["key"], 0) if r["state"] == "todo" else 0 if r["state"] == "done" else
                   (r["left"] if r.get("left") is not None else self.guess.get(r["key"], 0) * (1 - r["share"])) for r in self.rows)
        whole = sum(self.guess.values()) or 1
        share = sum(self.guess.get(r["key"], 0) * r["share"] for r in self.rows) / whole
        now = next((r for r in self.rows if r["state"] == "now"), None)
        self.job.set_live({"run": self.run["id"], "steps": [dict(r) for r in self.rows], "left": round(left), "stop": not self.fixed})
        self.job.update(message=(now["title"] + (": " + now["text"] if now["text"] else "")) if now else "", progress=share)


class Stopped(Exception):
    """The converter was stopped because something ran out."""


class Runner:
    def __init__(self, kit: Kit, resolve, token, spare=lambda: ()):
        self.kit, self.resolve, self.token = kit, resolve, token   # resolve(): where the Tiiny is; token(): for locked models on Hugging Face
        self.spare = spare   # uploads that can be given up when the Tiiny has no place for another one
        self.closing = False   # the panel is about to end
        self.shelf = Shelf(kit.base)

    # ---- before it starts
    def link(self) -> str:
        return send.link(self.resolve())

    def guess(self, j: dict, bits: int, folder=False, link="") -> dict:
        """Seconds each step will take. The first time these are guesses; afterwards the speeds are this computer's own."""
        s = self.shelf.speeds()
        p = parts()
        out = {}
        if not self.kit.ready():
            out["kit"] = sum(x["size"] for x in p.get(self.kit.arch, []) if x.get("size")) / s["down"] + 90
        if not folder:
            out["download"] = j["download"] / s["down"] + 2
        if j.get("type"):        # a finished file has none: it's only sent
            out["convert"] = catalog.seconds(j, bits, jobs_at_once(memory()["free"], j, bits)) / s["craft"] / min(1.0, max(0.2, (os.cpu_count() or 4) / 16)) ** (0 if s["known"]["craft"] else 0.8)
        out["send"] = j["package"][bits] / s["up-" + (link or self.link())] + 15
        return {k: round(v) for k, v in out.items()}

    def room(self, j: dict, bits: int, run: dict = None) -> dict:
        """What it takes on this computer, and what there is."""
        n, have = catalog.needs(j, bits), memory()
        free = shutil.disk_usage(self.shelf.base).free
        there = self.shelf.leftovers(run) if run else 0
        kit = 0 if self.kit.ready() else self.kit.takes()
        return {"disk": n["disk"] + kit, "disk_free": free + there, "disk_ok": free + there > n["disk"] + kit + LOW_DISK,
                "memory": n["memory"], "memory_total": have["total"], "memory_free": have["free"],
                "memory_ok": have["free"] > n["memory"] + LOW_MEMORY, "memory_ever": have["total"] * 0.92 > n["memory"] + LOW_MEMORY}

    # ---- the whole way
    def work(self, job, run: dict):
        """Everything from here to a model on the Tiiny; what's done already is skipped."""
        shelf = self.shelf
        j = run["judged"]
        j["package"] = {int(k): v for k, v in j["package"].items()}
        j["npu"] = {int(k): v for k, v in j["npu"].items()}
        guess = self.guess(j, run["bits"], bool(run.get("folder")))
        if not run["send"]:
            guess.pop("send")
        if run.get("only_send"):   # a finished file: nothing else to do, and nothing else to show
            guess = {"send": guess["send"]}
        steps = Steps(job, run, guess, lambda: shelf.save(run))
        run.update(state="running", error="", reason="", job=job.id)
        shelf.save(run)
        log = lambda line: (shelf.log(run, line), job.update(log=line.replace(str(shelf.base), "…")[:400]))   # noqa: E731
        log(f"{run['title']}: {run.get('repo') or 'a folder on this computer'}{' at ' + run['sha'][:12] if run.get('sha') else ''}, {run['bits']} bits, as {run['model_id']} (panel {VERSION})")
        try:
            for p in (shelf.base / "files").glob("*.tiinymodel.tar.zst" + HALF):   # what a kill left while a finished file was copied
                p.unlink()
            done = run.get("file") and there(run["file"])
            if run.get("only_send") and not done:
                raise BadRequest("The file was deleted or changed on this computer, so it can't be sent any more.")
            if run.get("file") and not done:   # only a part of it
                shelf.drop_file(run)
            if "kit" in guess and not done:
                steps.start("kit")
                self.kit.install(job, lambda what, share, more=None: steps.tell(share, what + (f": {gb(more['done'])} of {gb(more['total'])}" if more else ""), (more or {}).get("left")))
                steps.done("kit")
                shelf.save(run)
            if not done:
                self.download(job, run, steps, log)
                self.convert(job, run, steps, log)
            else:
                for r in steps.rows:
                    if r["key"] != "send":
                        steps.done(r["key"])
            if run["send"]:
                self.send(job, run, steps, log)
            run.update(state="done", step="", finished=time.time())
            shelf.finish(run)
            log("done")
            return {"run": run["id"], "model": run.get("added") or "", "file": bool(run.get("file"))}
        except Cancelled:
            run.update(state="stopped", reason="restart" if self.closing else "")
            self.shelf.note(run)
            log("stopped")
            raise
        except BaseException as e:
            full = disk_full(e)
            reason = "memory" if "out of memory" in str(e) else "disk" if full or isinstance(e, Stopped) else "locked" if getattr(e, "kind", "") in ("locked", "token") else \
                "tiiny" if isinstance(e, DeviceError) else ""
            text = "This computer's disk is full. Make some room, then press Continue." if full else str(e) if isinstance(e, (BadRequest, DeviceError, Stopped, fetch.FetchError)) else \
                f"Something went wrong in the panel ({type(e).__name__}: {e})."
            run.update(state="failed", error=text[:600], reason=reason)
            self.shelf.note(run)
            log("ended with: " + text)
            for r in steps.rows:
                if r["state"] == "now":
                    r["state"] = "failed"
            steps.show(force=True)
            if isinstance(e, (BadRequest, DeviceError)):
                raise
            raise BadRequest(text) from e

    # ---- step by step
    def download(self, job, run, steps, log):
        store = self.shelf.base / "server"
        need = [{"url": x["url"], "path": str(store / x["at"]), "size": x["size"], "sha256": x["sha256"], "docker": x["docker"]} for x in package.fetch_list(parts(), run["judged"]["kind"])]
        need = [x for x in need if not os.path.exists(x["path"])]
        where = self.shelf.model_dir(run)
        if run.get("folder"):
            steps.start("convert", "Getting ready")
            self._server_parts(job, need, log, steps)
            return
        steps.start("download")
        began, rate = time.time(), Rate()
        if not (where / "complete.json").exists():
            token = self.token() if run.get("gated") else ""
            files = [{"url": hub.url(run["repo"], run["sha"], f["name"]), "path": str(where / f["name"]), "size": f["size"], "sha256": f["sha256"], "git": None if f["sha256"] else f["git"]} for f in run["files"]]
            size = sum(f["size"] or 0 for f in run["files"])
            log(f"downloading {len(files)} files, {gb(size)}, from huggingface.co")
            first = [None]

            def tell(done, total):
                first[0] = done if first[0] is None else first[0]
                r = rate(done, total)
                steps.tell(done / total if total else 1, f"{gb(done)} of {gb(total)}" + pace(r["speed"]), r["left"])
            try:
                fetch.fetch(files, token=token, check=job.check, tell=tell)
            except fetch.FetchError as e:
                raise hub.said(e, bool(token)) if e.status in (401, 403, 404) else BadRequest(str(e))
            took = time.time() - began
            if size - (first[0] or 0) > 30e6 and took > 3:
                self.shelf.learn(down=(size - (first[0] or 0)) / took)
            atomic_write(where / "complete.json", json.dumps({"repo": run["repo"], "sha": run["sha"], "when": time.time()}))
            log(f"downloaded in {took:.0f} s, checksums right")
        self._server_parts(job, need, log, steps)
        steps.done("download")
        self.shelf.save(run)

    def _server_parts(self, job, need, log, steps):
        """The public parts of the program that runs the model on the Tiiny."""
        if not need:
            return
        size = sum(x["size"] for x in need)
        log(f"getting {len(need)} parts of the program for the Tiiny, {gb(size)}")
        tell = lambda before: lambda done, total: steps.tell(None, f"Getting the program that runs it on your Tiiny: {gb(before + done)} of {gb(size)}")   # noqa: E731
        first = [x for x in need if x["docker"]]
        try:
            token = package.docker_token(fetch.open_url) if first else ""
            fetch.fetch(first, token=token, check=job.check, tell=tell(0))
            fetch.fetch([x for x in need if not x["docker"]], check=job.check, tell=tell(sum(x["size"] for x in first)))
        except fetch.FetchError as e:
            raise BadRequest(f"A part of the program for your Tiiny couldn't be downloaded: {e}")

    def convert(self, job, run, steps, log):
        base, j = self.shelf.base, run["judged"]
        work = base / "work" / run["id"]
        out = work / "out"
        steps.start("convert", "Looking at the model")
        work.mkdir(parents=True, exist_ok=True)
        model, py = self.shelf.model_dir(run), str(self.kit.python)
        about = self._about(job, run, model, log)
        if not (work / "converted").exists():
            if j.get("fill"):
                filled = work / "filled" / model.name
                if not (filled / "config.json").exists():
                    self._inside(job, run, [py, "-I", "-B", str(HERE / "package.py"), "fill", str(model), str(filled), str(j["fill"])], log)
                model = filled
            if j["kind"] == "chat":
                model = self._evened(job, run, model, work / "even" / model.name, log)
            room = self.room(j, run["bits"], run)
            at_once = jobs_at_once(room["memory_free"], j, run["bits"])
            log(f"converting: {j['type']}, {run['bits']} bits, {at_once} at once; {gb(room['memory_free'])} of memory free")
            began, watch = time.time(), Follow(steps, steps.guess["convert"] * 0.93)

            def go(at_once):
                shutil.rmtree(out, ignore_errors=True)
                return self._inside(job, run, [py, "-I", "-B", *CONVERTER, "--model-type", j["type"], "--model-dir", str(model), "--work-dir", str(work / "work"), "--output-dir", str(out),
                                               "--output-name", "model", "--max-concurrent", str(at_once), "--weight-bits", str(run["bits"]), "--ui", "plain"], log, watch.line, watch.tick)
            try:
                peak = go(at_once)
            except (Stopped, BadRequest) as e:
                if at_once == 1 or not re.search(r"out of memory", str(e)):
                    raise
                log(f"memory was short with {at_once} parts at once ({e}); going on with one at a time, what is translated already stays")
                watch.fresh = False      # this one doesn't say how fast the computer is
                peak = go(1)
            took = time.time() - began
            if not (out / "model" / "config.json").exists():
                raise BadRequest("The converter ended without a finished model. The log may say why.")
            run["peak"], run["craft"] = peak, round(took)
            if watch.fresh:
                self.shelf.learn(craft=catalog.seconds(j, run["bits"], at_once) / took)
            log(f"converted in {took:.0f} s; at most {gb(peak)} of memory, {gb(size_of(work))} of work files")
            (work / "converted").write_text("yes")
            shutil.rmtree(work / "work", ignore_errors=True)
        steps.tell(0.94, "Packing it into one file")
        size = sum(f.stat().st_size for f in (out / "model").rglob("*") if f.is_file() and not f.name.endswith(".onnx"))
        about["manifest"]["load_time"] = max(60, int(size / 60e6) + 30)
        picture = base / "server" / (package.tag(j["kind"], parts()).replace("/", "-").replace(":", "-") + ".tar.zst")
        if not picture.exists():
            self._inside(job, run, [py, "-I", "-B", str(HERE / "package.py"), "image", str(HERE / "parts.json"), str(base / "server"), j["kind"], str(picture)], log)
        self._clear_old(base / "server")
        about["beside"] = sorted(str(p) for p in self.shelf.model_dir(run).iterdir() if p.is_file() and re.fullmatch(r"(LICEN[CS]E|NOTICE|USE_POLICY)[\w.\-]*", p.name, re.I) and p.stat().st_size < 1_000_000)
        (work / "about.json").write_text(json.dumps(about, ensure_ascii=False), encoding="utf-8")
        name = f"{run['model_id'].split('/')[-1]}-{run['bits']}bit.tiinymodel.tar.zst"
        dest = base / "files" / name
        n = 2
        while dest.exists():
            dest = base / "files" / name.replace(".tiinymodel", f"-{n}.tiinymodel")
            n += 1
        said, packed = [], work / "packed"   # in here until it's whole: whatever happens, nothing half-made lies among the finished files
        self._inside(job, run, [py, "-I", "-B", str(HERE / "package.py"), "pack", str(out / "model"), str(picture), str(packed), str(work / "about.json")], log,
                     lambda line: said.append(line), None, lambda share: steps.tell(0.94 + 0.06 * share))
        result = json.loads(next(x for x in reversed(said) if x.startswith("{")))
        run["file"] = {"path": str(dest), "name": dest.name, **result}
        atomic_write(Path(str(dest) + ".json"), json.dumps({"manifest": about["manifest"], "kind": j["kind"], "when": time.time(), **result}, ensure_ascii=False, indent=1))
        self.shelf.save(run)
        settle(packed, dest)
        log(f"packed: {dest.name}, {gb(result['bytes'])}")
        shutil.rmtree(work, ignore_errors=True)
        steps.done("convert", gb(result["bytes"]))
        self.shelf.save(run)

    @staticmethod
    def _clear_old(store: Path):
        """The program for the Tiiny changes with the panel now and then: what only an older one used is taken away."""
        used = {package.tag(k, parts()).replace("/", "-").replace(":", "-") + ".tar.zst" for k in package.NEEDS} | {x["at"] for k in package.NEEDS for x in package.fetch_list(parts(), k)}
        for p in store.iterdir():
            try:
                if p.is_file() and p.name not in used and time.time() - p.stat().st_mtime > 86400:
                    p.unlink()
            except OSError:
                pass

    def _evened(self, job, run, model: Path, out: Path, log) -> Path:
        """The same model, laid out so that the chip loses less of it (package.py, "even"). It's an extra: a model it doesn't
        work with is converted as it is."""
        try:
            if not (out / "config.json").exists():
                self._inside(job, run, [str(self.kit.python), "-I", "-B", str(HERE / "package.py"), "even", str(model), str(out)], log)
            return out
        except BadRequest as e:
            log("not evened out, converted as it is: " + str(e).replace("The converter stopped: ", ""))
            return model

    def _about(self, job, run, source: Path, log) -> dict:
        """What the Tiiny gets to know about the model, and what its program does."""
        j, bits = run["judged"], run["bits"]
        kind, abilities, reads = TYPES[j["kind"]]
        npu = j["npu"][bits]
        m = {"schema_version": 1, "model_id": run["model_id"], "type": kind, "capabilities": abilities, "display_name": run["title"], "description": run["description"],
             "input": reads, "output": "Text", "params": catalog.short(j["params"]), "npu_usage": npu["pct"], "npu_mb": npu["mb"],
             "npu_tiers": (["24G"] if npu["mb"] < 23_000 else []) + ["48G"], "load_time": 60, "container_port": 8080, "version": int(run["version"]),
             "source": {k: v for k, v in {"huggingface": run.get("repo"), "revision": run.get("sha"), "license": run.get("license"), "converter": "tiiny-export " + parts()["converter"]["version"],
                                          "server": package.tag(j["kind"], parts()), "made_with": "Tiiny Control Panel " + VERSION, "weight_bits": bits}.items() if v}}
        server = {"title": run["title"]}
        if j["kind"] in ("chat", "sees"):
            m["source"]["context"] = catalog.CONTEXT
            said = []
            self._inside(job, run, [str(self.kit.python), "-I", "-B", str(HERE / "package.py"), "look", str(source)], log, lambda line: said.append(line), most=LOOK_TIME)
            look = json.loads(next((x for x in reversed(said) if x.startswith("{")), "{}"))
            if look.get("error"):
                log("the chat template: " + look["error"])
                raise BadRequest(f"This model's words or its chat template are written in a way the panel doesn't know yet ({look['error'][:160]}).")
            if not look.get("template"):
                raise BadRequest("This model has no chat template, so it can't hold a conversation (it's probably a “base” model). Look for its version for chatting, often called “instruct” or “it”.")
            m["thinking"], m["source"]["tools"] = look["thinking"], bool(look.get("tools"))
            can = [word for word, yes in (("Reasoning", look["thinking"].get("supported")), ("Tool Use", look.get("tools"))) if yes]   # Tiiny's own words for it
            if can:
                m["supported"] = can
            server.update(vocab=j.get("vocab"), context=j.get("context"))
        else:
            server.update(j.get("server") or {})
        return {"manifest": m, "server": server}

    def send(self, job, run, steps, log):
        f = run["file"]
        steps.start("send")
        rate, began, size = Rate(), time.time(), f["bytes"]
        first = [None]

        def tell(done, total):
            first[0] = done if first[0] is None else first[0]
            r = rate(done, total)
            steps.tell(0.93 * done / total, f"{gb(done)} of {gb(total)}" + pace(r["speed"]), None if r["left"] is None else r["left"] + 15)

        def keep(up):
            run["upload"] = up
            self.shelf.save(run)
        late = "Your Tiiny is adding it already, so it can't be stopped any more"
        line = send.Line(self.resolve)
        try:
            if run.get("adding") and not run.get("added"):   # we lost sight of it just then: is it there by now?
                steps.tell(0.93, "Looking whether it's on your Tiiny already")
                if send.turned_up(self.resolve, run["model_id"], 2, job.check, patient=False):
                    run["added"] = run["model_id"]
                run["adding"] = False
            if not run.get("added"):
                log(f"sending {f['name']}, {gb(size)}")
                up = send.upload(line, f["path"], size, f["name"], f["sha256"], run.get("upload"), spare=self.spare(), keep=keep, check=job.check, tell=tell)
                took = time.time() - began
                if size - (first[0] or 0) > 30e6 and took > 2:
                    self.shelf.learn(**{"up-" + self.link(): (size - (first[0] or 0)) / took})
                log(f"sent in {took:.0f} s")
                said = send.patiently(line, lambda: send.look(line(), up), job.check)
                for w in said["warnings"]:
                    log("the Tiiny notes: " + w)
                if said["errors"]:
                    if send.take_back(self.resolve(), up, 10):
                        keep(None)
                    raise BadRequest("Your Tiiny doesn't take this model: " + " ".join(said["errors"]))
                job.check()
                run["adding"] = steps.fixed = True
                steps.show(force=True)
                self.shelf.save(run)
                run["added"] = send.add(self.resolve, up, run["model_id"], tell=lambda share, what: steps.tell(0.93 + 0.07 * share, late if job.cancel_event.is_set() else "Your Tiiny is adding it")) or run["model_id"]
        except DeviceError as e:
            raise DeviceError(f"{e} The finished model is kept on this computer: press Continue when your Tiiny answers again.")
        except send.Spoiled as e:
            if run.get("only_send"):
                raise BadRequest(f"{e} It can't be sent like that: delete it, and convert the model again.")
            self.shelf.drop_file(run)
            raise BadRequest(f"{e} Press Continue to make it again.")
        except BadRequest:
            run["adding"] = False
            raise
        finally:
            if run.get("added"):
                run.update(upload=None, adding=False)
                self.shelf.note(run)
        if job.cancel_event.is_set():   # the model is on the Tiiny, so that's what is said
            job.cancel_event.clear()
            log("Stop came too late: the Tiiny was adding it already")
        log(f"on the Tiiny as {run['added']}")
        steps.done("send")

    # ---- the converter's programs
    def _inside(self, job, run, cmd, log, line=None, tick=None, share=None, most=0) -> int:
        """Run something with the converter's Python, at low priority, and watch over the computer meanwhile. Returns the
        most memory it took. `most`: seconds after which it's taken for something that never ends."""
        work = self.shelf.base / "work" / run["id"]
        (work / "tmp").mkdir(parents=True, exist_ok=True)
        with short_way(work / "tmp") as tmp:
            return self._watched(job, work, tmp, cmd, log, line, tick, share, most)

    def _watched(self, job, work, tmp, cmd, log, line, tick, share, most) -> int:
        mark, began = new_id("r"), time.monotonic()   # which stands still while the computer sleeps
        env = clean_env(self.kit.dir, TMPDIR=tmp, **{MARK: mark})
        # "mind" ends all of it when this panel goes away, however that happens: it holds the other end of stdin
        run_ = subprocess.Popen([cmd[0], "-I", "-B", str(HERE / "inside.py"), "mind", *cmd], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                                start_new_session=True, cwd=str(work))
        why, last, peak = [], [], [0]

        def watch():
            low = 0
            while run_.poll() is None:
                if job.cancel_event.wait(1.0):
                    return end(run_, mark)
                peak[0] = max(peak[0], used_by(mark))
                low = low + 1 if memory()["free"] < LOW_MEMORY else 0
                if low >= 3:
                    why.append(Stopped(f"This computer was about to run out of memory, so the converter was stopped ({gb(peak[0])} were in use by it). Close other programs, then press Continue."))
                elif shutil.disk_usage(work).free < LOW_DISK / 2:
                    why.append(Stopped("This computer's disk is nearly full, so the converter was stopped. Make some room, then press Continue."))
                elif most and time.monotonic() - began > most:
                    why.append(BadRequest("This model's words or its chat template can't be used: working them out never came to an end."))
                if why:
                    return end(run_, mark)
                if tick:
                    tick()
            time.sleep(1)
            if all_of(mark):      # a helper that outlives it would keep us waiting for its last words
                end(run_, mark)
        t = threading.Thread(target=watch, daemon=True)
        t.start()
        try:
            for raw in run_.stdout:
                text = raw.decode("utf-8", "replace").rstrip()
                m = re.fullmatch(r"@(\d\.\d+) ?(.*)", text)
                if m:
                    if share:
                        share(float(m[1]))
                elif text:
                    last = (last + [text])[-20:]
                    if not text.startswith("{"):
                        log(text)
                    if line:
                        line(text)
            run_.wait()
        finally:
            if run_.poll() is None:
                end(run_, mark)
            run_.stdout.close()
            run_.stdin.close()
            t.join(3)
        if job.cancel_event.is_set():
            raise Cancelled()
        if why:
            raise why[0]
        if run_.returncode:
            more = deeper(last, work)
            for text in more:
                log("  " + text)
            raise BadRequest(plainly(last + more, run_.returncode))
        return peak[0]


def deeper(last: list, work: Path) -> list:
    """The converter's helpers keep logs of their own. The end of the one it points to: that's where the reason is."""
    m = next((m for m in (re.search(r"\bsee (/\S+\.log)\b", x) for x in reversed(last)) if m), None)
    if not m or os.path.commonpath([os.path.realpath(m[1]), os.path.realpath(work)]) != os.path.realpath(work):
        return []
    try:
        with open(m[1], "rb") as f:
            f.seek(max(0, os.path.getsize(m[1]) - 20000))
            return [x.rstrip() for x in f.read().decode("utf-8", "replace").splitlines() if x.strip()][-60:]
    except OSError:
        return []


def pace(speed) -> str:
    return f" · {speed / 1e6:.0f} MB/s" if speed and speed >= 9.5e6 else f" · {speed / 1e6:.1f} MB/s" if speed else ""


def jobs_at_once(free: int, j: dict, bits: int) -> int:
    """How many things the converter may do at the same time: each takes memory."""
    n = catalog.needs(j, bits)
    return max(1, min(4, (os.cpu_count() or 2) // 2, 1 + int(max(0, free - n["memory"] - LOW_MEMORY) / n["more"])))


def plainly(last: list, code: int) -> str:
    """The end of a program that failed, for people."""
    text = "\n".join(last)
    if re.search(r"No space left on device|ENOSPC", text):
        return "This computer's disk is full. Make some room, then press Continue."
    if code in (-9, 137) or re.search(r"MemoryError|Cannot allocate memory|DefaultCPUAllocator|std::bad_alloc|exited with (-9|137)\b", text):
        return "The converter ran out of memory. Close other programs, then press Continue."
    why = next((x for x in reversed(last) if re.search(r"(Error|Exception|error|failed)\b.*:|^ERROR|FAILED", x)), last[-1] if last else f"it ended with {code}")
    return "The converter stopped: " + re.sub(r"^\[[\d:]+\]\s*", "", why)[:300]


class Follow:
    """How far the converter is, from its own lines and the time it usually takes."""

    def __init__(self, steps: Steps, expect: float):
        self.steps, self.expect, self.began = steps, max(20.0, expect), time.time()
        self.done, self.total, self.text, self.fresh = 0, 0, "Preparing", True

    def line(self, text):
        m = re.search(r"\[(?:compile|pack\s*)\] done .*\[(\d+)/(\d+)\]", text)
        if m:
            self.done, self.total = int(m[1]), int(m[2])
        c = re.search(r"(\d+)/(\d+) blocks cached", text)
        if c and int(c[1]) == int(c[2]) > 0:
            self.fresh = False      # it went on where it was stopped: its time says nothing about this computer
        if "Phase 2" in text or "[compile] start" in text:
            self.text = "Translating it for the Tiiny's chip"
        elif re.search(r"\[pack\s*\] start", text):
            self.text = "Packing its numbers"
        elif "Phase 3" in text:
            self.text = "Putting it together"

    def tick(self):
        gone = time.time() - self.began
        share = 1 - 2.718 ** (-2.3 * gone / self.expect) if gone > self.expect else 0.9 * gone / self.expect
        if self.total:
            share = max(share, 0.8 * self.done / self.total)
        left = max(5, self.expect - gone) if gone < self.expect else None
        self.steps.tell(0.93 * min(0.99, share), self.text, left)
