"""Models from Hugging Face on your Tiiny: which way is the easiest for each one, and going that way.

  1. Tiiny's store has it ready-made (or it is on the Tiiny already).
  2. The Tiiny can convert it by itself; it is asked, so this is always up to date.
  3. This computer converts it with Tiiny's own converter, which the panel sets up on first use (kit.py), builds the
     program that runs it (package.py, server/), and sends both to the Tiiny as one file (send.py).
  4. None of these: why, and what works instead (catalog.py).

hub.py talks to Hugging Face, run.py does the work in steps, fetch.py downloads. A device with limited access can look
and use 1 and 2; everything else needs this computer or full access."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import device
from ..common import BadRequest, DeviceError, atomic_write, error_message, new_id
from ..jobs import Cancelled
from . import catalog, hub, send
from .kit import Kit, arch, cant, parts, size_of, take_away
from .run import Runner, memory

STORE_EVERY = 600        # seconds the store's list is good for
FOUND = 24              # so many search results that can be used are shown, and as many that can't
KEEP = 300               # models looked at a moment ago are remembered: starting right after a look asks nothing twice
PIECE = 32 * 1024 * 1024
ENDING = ".tiinymodel.tar.zst"
IDLE = 600       # seconds after which a file from elsewhere counts as left behind, when its place on the Tiiny is needed


def nice_name(repo: str) -> str:
    """"NbAiLab/nb-whisper-large" -> "nb-whisper-large": the part people know a model by."""
    return repo.split("/")[-1].replace("_", " ").strip() or repo


class Converter:
    def __init__(self, devconn, settings, jobs):
        self.devconn, self.settings, self.jobs = devconn, settings, jobs
        self.kit = Kit()
        self._runner = None
        self.lock = threading.Lock()
        self.seen = {}        # repo@rev -> (when, model, config, generation)
        self.store = (0, "", {})
        self.incoming = {}    # files somebody is sending through this panel to the Tiiny
        self.turn = threading.Lock()   # seeing that nothing runs, and starting, are one step: two tabs may press at the same moment

    @property
    def runner(self) -> Runner:
        with self.lock:
            if self._runner is None:
                self._runner = Runner(self.kit, self.devconn.resolve, self.token, self._spare)
                for r in self._runner.shelf.all():   # the panel was stopped while it worked
                    if r.get("state") == "running":
                        r.update(state="stopped", reason="restart")
                        self._runner.shelf.save(r)
                    elif r.get("tidy"):              # or while it cleared up
                        self._runner.shelf.finish(r)
            return self._runner

    def close(self, wait: float = 10):
        """The panel ends: what it's converting stops in good order, and goes on when somebody presses Continue. Without this,
        what is on its way would be sent to its end first."""
        j = self.jobs.running("convert")
        if j:
            if self._runner:
                self._runner.closing = True
            self.jobs.cancel(j.id)
            with j.cond:
                j.cond.wait_for(lambda: j.finished, wait)

    def token(self) -> str:
        return self.settings.get("hf_token") or ""

    # ---- looking at a model
    def _look(self, repo, rev="main", token=""):
        key = f"{repo}@{rev}@{bool(token)}"
        at, *got = self.seen.get(key, (0,))
        if time.time() - at < KEEP:
            return got
        m = hub.model(repo, rev, token)
        config = generation = None
        if not m["gated"] or token:
            config = hub.config(repo, m["sha"], token=token)
            if catalog.family_of(config.get("model_type") or "") == "whisper":
                generation = hub.config(repo, m["sha"], "generation_config.json", token=token)
        if len(self.seen) > 400:
            self.seen.clear()
        self.seen[key] = (time.time(), m, config, generation)
        return [m, config, generation]

    def _store(self, info) -> dict:
        """What Tiiny's store has: {id in small letters: {"id", "name", "status"}}."""
        at, who, got = self.store
        if time.time() - at < STORE_EVERY and who == info["usual"]:
            return got
        r = device.device_json(info, "core", "GET", "/api/v1/models/online_models", timeout=15)
        rows = r["json"] if isinstance(r.get("json"), list) else (r.get("json") or {}).get("data") if isinstance(r.get("json"), dict) else None
        if not r["ok"] or not isinstance(rows, list):
            return got if who == info["usual"] else {}
        got = {}
        for m in rows:
            mid = str((m.get("fullname") or m.get("model_id") or "") if isinstance(m, dict) else "")
            if mid:
                got[mid.lower()] = {"id": mid, "name": str(m.get("name") or mid), "type": str(m.get("type") or ""), "desc": str(m.get("desc") or "")[:300], "npu": m.get("npu_usage"), "params": str(m.get("params") or "")}
        self.store = (time.time(), info["usual"], got)
        return got

    def _have(self, info) -> dict:
        r = device.device_json(info, "core", "GET", "/api/v1/models/", timeout=15)
        rows = (r.get("json") or {}).get("data") if isinstance(r.get("json"), dict) else None
        return {str(m["id"]).lower(): str(m["id"]) for m in rows or [] if isinstance(m, dict) and m.get("id") and re.fullmatch("downloaded|running|loaded|ready", str(m.get("status") or "downloaded"))}

    def _ask_tiiny(self, info, repo) -> dict | None:
        """Can the Tiiny convert this one by itself? {"ok", "why", "needs": {"id", "name"} or None}; None when it can't be asked."""
        try:
            status, d, _ = device.call(info, "core", "POST", "/api/v1/models/import/inspect", body={"hf_url": f"{hub.PAGE}/{repo}"}, timeout=30)
        except DeviceError:
            return None
        s = d.get("import_support") if isinstance(d, dict) and isinstance(d.get("import_support"), dict) else None
        if not 200 <= status < 300 or s is None:
            return None
        base = s.get("required_base_model") if isinstance(s.get("required_base_model"), dict) else {}
        disk = d.get("disk_space") if isinstance(d.get("disk_space"), dict) else {}
        return {"ok": bool(s.get("supported")), "code": str(s.get("reason_code") or ""), "why": str(s.get("message") or "")[:400],
                "needs": {"id": str(base["model_id"]), "name": str(base.get("display_name") or base["model_id"])} if base.get("model_id") else None,
                "bytes": disk.get("required_bytes"), "room": disk.get("sufficient") is not False}

    def check(self, text: str, limited=False) -> dict:
        """What somebody typed: a card about one model, or a list."""
        what = hub.parse(text)
        if "search" in what:
            rows, also = self.search(what["search"], limited)
            return {"search": what["search"], "results": rows, "also": also}
        return {"card": self.card(what["repo"], what["rev"], limited)}

    def card(self, repo, rev="main", limited=False) -> dict:
        token = "" if limited else self.token()
        info = self.devconn.resolve()
        with ThreadPoolExecutor(4) as pool:
            reachable = bool(info["address"])
            asked, have, store, takes = (pool.submit(f) for f in (lambda: self._ask_tiiny(info, repo) if reachable else None, lambda: self._have(info) if reachable else {},
                                                                  lambda: self._store(info) if reachable else {}, lambda: send.takes(info) if reachable else ""))
            m = config = generation = problem = None
            try:
                m, config, generation = self._look(repo, rev, token)
            except hub.HubError as e:
                problem = e
            asked, have, store, takes = asked.result(), have.result(), store.result(), takes.result()
        in_store, there = store.get(repo.lower()), have.get(repo.lower())
        card = {"repo": repo, "title": nice_name(repo), "url": f"{hub.PAGE}/{repo}", "tiiny_asked": asked is not None, "store": in_store, "have": there, "tiiny": asked, "here": None}
        if problem:
            card.update(way="have" if there else "store" if in_store else "problem", problem=str(problem), kind=problem.kind)
            return card
        card.update(repo=m["repo"] or repo, title=nice_name(m["repo"] or repo), sha=m["sha"], gated=m["gated"], license=m["license"], params=catalog.short(m["params"]) if m["params"] else "",
                    downloads=m["downloads"], likes=m["likes"], updated=m["updated"], task=m["task"])
        if m["gated"] and not token:
            card["here"] = {"ok": False, "locked": True, "mark": catalog.quick(m), "why": "This model is locked: its makers want you to agree to their terms first."}
        else:
            card["here"] = self._here(m, config or {}, generation, have, limited)
            card["here"]["cant_send"] = takes
            if not card["here"]["ok"]:
                card["here"]["instead"] = self._instead(m, card["here"].get("instead"), {**store, **have}, token)
        works_here = card["here"]["ok"] and not card["here"].get("why")
        card["way"] = ("have" if there else "store" if in_store else "tiiny" if asked and asked["ok"] else "base" if asked and asked["needs"] and not works_here else
                       "here" if card["here"]["ok"] else "locked" if card["here"].get("locked") and card["here"]["mark"]["mark"] != "no" else "none")
        if card["way"] == "none" or (card["way"] == "here" and not works_here):
            card["similar"] = self._similar(m, store, have)
        return card

    def _instead(self, m, hint, ready, token) -> dict:
        """The same model in a form that can be converted: what it was made from, or its makers' version in full. Each is looked
        at before it's named, so that nobody is sent on to the next “no”."""
        tries = [(hint["repo"], hint["why"])] if hint else []
        if catalog.shrunk(m) or m["quantized"]:
            tries.append((m["repo"] + "-BF16", "the same model in full"))
        for repo, why in tries:
            if repo.lower() in ready:
                return {"repo": repo, "why": why}
            try:
                x, config, generation = self._look(repo, "main", token)
            except (hub.HubError, BadRequest):
                continue
            if catalog.quick(x)["mark"] == "works" and (config is None or catalog.judge(x, config, generation)["ok"]):
                return {"repo": x["repo"] or repo, "why": why}
        return None

    @staticmethod
    def _similar(m, store, have) -> list:
        """When a model can't be used: others that do the same."""
        out = [{"repo": s["id"], "title": s["name"], "params": s["params"], "npu": s["npu"], "mark": "have" if s["id"].lower() in have else "store"} for s in catalog.similar(m, list(store.values()))]
        kind = catalog.kind_of(m) if m["task"] in catalog.IN_STORE and catalog.IN_STORE[m["task"]][-1] in ("asr", "image-text-to-text") else ""
        tried = [s for s in catalog.STARTERS if (s["kind"] == kind or {s["kind"], kind} == {"chat", "sees"}) and s["repo"].lower() != m["repo"].lower()] if not cant() else []
        return out + [{"repo": s["repo"], "title": s["title"], "params": "", "npu": None, "mark": "have" if s["repo"].lower() in have else "works"} for s in sorted(tried, key=lambda s: s["kind"] != kind)[:1]]

    def _here(self, m, config, generation, have, limited=False) -> dict:
        """What converting it on this computer takes."""
        j = catalog.judge(m, config, generation)
        if not j["ok"]:
            return j
        why = cant()
        if arch() == "aarch64" and not why:
            j["notes"].append("This computer has an ARM processor. There, converting was only tried on an emulated computer so far, not on a real one: it should work.")
        out = {"ok": True, "why": why, "kind": j["kind"], "family": j["family_name"], "tried": j["tried"], "notes": j["notes"], "best": j["best_bits"], "download": j["download"],
               "name": self._free_name(m["repo"], have), "taken": sorted(have.values()), "options": []}
        if limited:
            out["options"] = [{"bits": b, "npu": j["npu"][b]["pct"], "npu_mb": j["npu"][b]["mb"]} for b in j["bits"]]
            return out
        link = self.runner.link()
        for b in j["bits"]:
            if j["npu"][b]["mb"] > catalog.NPU_MB:
                continue
            guess = self.runner.guess(j, b, link=link)
            out["options"].append({"bits": b, "npu": j["npu"][b]["pct"], "npu_mb": j["npu"][b]["mb"], "file": j["package"][b], "seconds": guess, "room": self.runner.room(j, b),
                                   "cable": self.runner.guess(j, b, link="usb")["send"] if link != "usb" else None})
        known = self.runner.shelf.speeds()["known"]
        out["guessed"] = not all(known[k] for k in ("down", "craft", "up-" + link))
        return out

    @staticmethod
    def _free_name(repo: str, have: dict) -> str:
        name, n = repo, 2
        while name.lower() in have:
            name, n = f"{repo}-{n}", n + 1
        return name

    def search(self, words: str, limited=False) -> tuple:
        """Models that match: Tiiny's store first, then Hugging Face's most downloaded ones, each marked with what would happen.
        And what else was looked for than names, in words."""
        token, meant = "" if limited else self.token(), catalog.meant(words)
        info = self.devconn.resolve()

        def answers(asked):
            rows = []
            for a in asked:
                try:
                    rows += a.result()
                except hub.HubError:      # then the list is a little shorter
                    pass
            return rows
        with ThreadPoolExecutor(16) as pool:
            def for_it(rest):
                return answers([pool.submit(hub.search, rest, token, 30, t, code) for t in catalog.types(meant["kind"]) for code in meant["codes"] or [""]])
            store = pool.submit(lambda: self._store(info) if info["address"] else {})
            have = pool.submit(lambda: self._have(info) if info["address"] else {})
            # Most of what people download are files for other programs: the kinds that can be converted are asked for by name too.
            named = pool.submit(hub.search, words, token)
            kinds = [pool.submit(hub.search, words, token, 10, t) for t in catalog.types()]
            near = for_it(meant["rest"]) if meant and meant["here"] else []
            if meant and meant["here"] and meant["rest"] and not near:   # "one that writes down Norwegian speech": what's left are no names
                meant["rest"], near = "", for_it("")
            found = named.result() + answers(kinds)
            store, have = store.result(), have.result()
        near = [m for m in near if catalog.quick(m)["mark"] == "works" and catalog.serves(catalog.kind_of(m), meant["kind"])]
        few = {m["repo"].lower() for m in near if meant["codes"] and catalog.tongues_of(m) <= 8}   # made for this language, not for a hundred
        bits = [w for w in re.split(r"[\s/_\-]+", words.lower()) if w]
        ready = [s for low, s in store.items() if bits and all(b in low for b in bits)][:8]
        of_kind = [s for s in store.values() if meant and s["type"].lower() in meant["store"] and s not in ready]
        fits = [s for s in of_kind if all(b in s["id"].lower() for b in meant["rest"].split())][:8]
        if of_kind and not fits and not near:
            meant["rest"], fits = "", of_kind[:8]
        out = [{"repo": s["id"], "title": s["name"], "mark": "have" if s["id"].lower() in have else "store", "why": s["type"], "params": s["params"]} for s in ready + fits]
        listed = {r["repo"].lower() for r in out}
        rows = sorted((m for low, m in {m["repo"].lower(): m for m in found + near}.items() if low not in listed), key=lambda m: (m["repo"].lower() not in few, -m["downloads"]))
        works = [m["repo"] for m in rows if catalog.quick(m)["mark"] == "works"]
        rows = [m for m in rows if m["repo"] not in works[FOUND * 3 // 2:]]

        def judge(m):
            q = catalog.quick(m)
            if m["repo"].lower() in have:
                q = {"mark": "have", "why": ""}
            elif m["repo"].lower() in store:
                q = {"mark": "store", "why": ""}
            elif q["mark"] == "works" and m["gated"] and not token:
                q = {"mark": "locked", "why": "Its makers ask you to agree to their terms first"}
            elif q["mark"] == "works":
                try:
                    j = catalog.judge(m, hub.config(m["repo"], m["sha"], token=token))
                    m["params"] = m["params"] or j.get("numbers")
                    q = {"mark": "works" if j["tried"] == "size" else "untried", "why": j["family_name"]} if j["ok"] else {"mark": "no", "why": j["why"]}
                except hub.HubError:
                    pass
            return {"repo": m["repo"], "title": nice_name(m["repo"]), "params": catalog.short(m["params"]) if m["params"] else "", "downloads": m["downloads"], "likes": m["likes"],
                    "updated": m["updated"], "kind": catalog.kind_of(m), **q}
        with ThreadPoolExecutor(16) as pool:
            out += list(pool.map(judge, rows))
        order, first = {"have": 0, "store": 1, "works": 2, "untried": 3, "locked": 4, "no": 5}, {s["id"] for s in ready}
        out.sort(key=lambda r: (r["repo"] not in first, order[r["mark"]]))
        good = [r for r in out if r["mark"] != "no"]
        also = meant["say"] + (f", with “{meant['rest']}” in their names" if meant["rest"] else "") if near or fits else ""
        return good[:FOUND] + [r for r in out if r["mark"] == "no"][:FOUND], also

    # ---- the Tiiny's own import
    def start_import(self, repo: str):
        """The Tiiny fetches and converts it by itself; this job only watches."""
        if not hub.REPO.fullmatch(repo or ""):
            raise BadRequest("That isn't the name of a model on Hugging Face.")
        if self.jobs.running("hfimport"):
            raise BadRequest("Your Tiiny is importing a model already. One at a time.")

        def work(job):
            conn, resp = device.device_open(self.devconn.resolve(), "core", "POST", "/api/v1/models/import", timeout=1800,
                                            body=json.dumps({"hf_url": f"{hub.PAGE}/{repo}", "model_desc": ""}).encode(), headers={"Content-Type": "application/json", "Accept": "text/event-stream"})
            model, over = "", False
            try:
                if resp.status >= 400:
                    text = resp.read(1 << 20).decode("utf-8", "replace")
                    try:
                        d = json.loads(text)
                    except ValueError:
                        d = None
                    raise DeviceError(error_message(d, text, resp.status))
                for line in resp:
                    job.check()
                    line = line.decode("utf-8", "replace").strip()
                    line = line[5:].strip() if line.startswith("data:") else line
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(d, dict):
                        continue
                    model = str(d.get("model_id") or model)
                    if d.get("error") or str(d.get("status")) in ("failed", "error"):
                        raise DeviceError("Your Tiiny couldn't import it: " + (error_message(d, "", 500) if d.get("error") else str(d.get("message") or "it didn't say why")))
                    what = str(d.get("message") or d.get("stage") or d.get("status") or "").replace("_", " ")
                    share = d.get("progress")
                    job.update(message=what[:1].upper() + what[1:200], progress=share / 100 if isinstance(share, (int, float)) else None, log=line[:400] if what != getattr(job, "said", None) else None)
                    job.said = what
                    if d.get("event") == "done" or d.get("status") == "downloaded":
                        over = True
                        break
            except (OSError, http.client.HTTPException):
                pass   # the Tiiny goes on without us: see below
            finally:
                conn.close()
            model = model or repo
            if not over and not self._turned_up(job, model):
                raise DeviceError("The connection to your Tiiny broke off while it was importing. It may still be working on it: look at your models in a while.")
            return {"model": model}
        return self.jobs.start("hfimport", f"Importing {nice_name(repo)}", work, {"repo": repo})

    def _turned_up(self, job, model: str, wait: float = 120) -> bool:
        """The Tiiny stopped telling how far it is: does the model show up in its list all the same?"""
        until = time.time() + wait
        while time.time() < until:
            job.update(message="Waiting for your Tiiny")
            if job.cancel_event.wait(4):
                job.check()
            try:
                if model.lower() in self._have(self.devconn.resolve()):
                    return True
            except DeviceError:
                pass
        return False

    # ---- converting here
    def start(self, body: dict):
        """Begin a conversion. What is asked for is worked out again here; the page's word isn't enough."""
        why = cant()
        if why:
            raise BadRequest(why)
        self._one_at_a_time()
        have = self._have(self.devconn.resolve()) if self.devconn.resolve()["address"] else {}
        run = {"id": new_id("c"), "created": time.time(), "state": "running", "step": "", "save": body.get("save") is True, "keep": body.get("keep") is True, "send": body.get("send") is not False}
        if body.get("folder"):
            m, config, generation = local(str(body["folder"]))
            run.update(folder=str(body["folder"]), repo="", sha="")
        else:
            repo, sha = str(body.get("repo") or ""), str(body.get("sha") or "main")
            m, config, generation = self._look(repo, sha if re.fullmatch(r"[0-9a-f]{40}|main", sha) else "main", self.token())
            run.update(repo=m["repo"], sha=m["sha"], files=[{k: f[k] for k in ("name", "size", "sha256", "git")} for f in hub.wanted(m)], gated=bool(m["gated"]))
        j = catalog.judge(m, config or {}, generation)
        if not j["ok"]:
            raise BadRequest(j["why"])
        bits = body.get("bits") or j["best_bits"]
        if bits not in j["bits"]:
            raise BadRequest(f"This kind of model can be converted with {' or '.join(map(str, j['bits']))} bits.")
        name = str(body.get("name") or "").strip() or self._free_name(m["repo"] or "local/" + re.sub(r"[^\w.\-]+", "-", Path(run["folder"]).name), have)
        if not hub.REPO.fullmatch(name):
            raise BadRequest("The name needs an owner and a model with a slash between them, such as me/my-model: letters, digits, dots, dashes and underscores.")
        if run["send"] and name.lower() in have:
            raise BadRequest(f"There is a model with the name {name} on your Tiiny already. Choose another name.")
        title = " ".join(str(body.get("title") or "").split())[:80] or nice_name(m["repo"] or name)
        version = str(body.get("version") or time.strftime("%Y%m%d"))
        if not re.fullmatch(r"20\d{6}", version):
            raise BadRequest("The version is a date such as 20261223.")
        room = self.runner.room(j, bits)
        if not room["disk_ok"]:
            raise BadRequest(f"This computer's disk is too full: converting needs {room['disk'] / 1e9:.0f} GB for a while, and {room['disk_free'] / 1e9:.0f} GB are free.")
        info = self.devconn.resolve()
        if run["send"] and info["address"]:   # better said now than after an hour of work
            why = send.takes(info) or send.room(info, j["package"][bits])
            if why:
                raise BadRequest(why)
        lic = m["license"]["name"] or m["license"]["id"]
        run.update(judged=j, bits=bits, model_id=name, title=title, version=version, license=lic,
                   description=f"{m['repo'] or title}{' from Hugging Face' if m['repo'] else ''}, converted with Tiiny's own converter ({bits} bits)." + (f" Licence: {lic}." if lic else ""))
        with self.turn:
            return self._go(run)

    def _go(self, run):
        self._one_at_a_time()
        self.runner.shelf.save(run)
        return self.jobs.start("convert", f"Converting {run['title']}" if not run.get("file") else f"Sending {run['title']}", lambda job: self.runner.work(job, run), {"run": run["id"], "repo": run.get("repo") or "", "title": run["title"]})

    def _one_at_a_time(self):
        j = self.jobs.running("convert")
        if j:
            raise BadRequest(f"“{j.meta.get('title') or 'Another model'}” is being converted right now. One at a time: it takes much of this computer.")

    def go_on(self, rid):
        with self.turn:
            run = self.runner.shelf.get(rid)
            if run["state"] == "done":
                raise BadRequest("This one is finished already.")
            return self._go(run)

    def forget(self, rid):
        with self.turn:
            run = self.runner.shelf.get(rid)
            j = self.jobs.running("convert")
            if j and j.meta.get("run") == rid:
                raise BadRequest("It's running. Stop it first.")
            if run.get("file") and run["state"] != "done" and not run.get("save"):
                self.runner.shelf.drop_file(run)
            self._drop(run)

    def _drop(self, run):
        if run.get("upload") and run["state"] != "done":
            self.runner.shelf.coming(add=run["upload"]["id"])
            threading.Thread(target=self._let_go, args=(run["upload"], 60), daemon=True).start()
        self.runner.shelf.forget(run)

    def _let_go(self, up, wait: float) -> bool:
        """Free an upload's place on the Tiiny. The note about it stays until the Tiiny says it's gone, so that it can be tried again."""
        try:
            gone = send.take_back(self.devconn.resolve(), up, wait)
        except (BadRequest, DeviceError, OSError):
            gone = False
        if gone:
            self.runner.shelf.coming(drop=up["id"])
        return gone

    def install_kit(self):
        with self.turn:
            self._one_at_a_time()
            return self.jobs.start("convert", "Setting up the converter", lambda job: self.kit.install(job) or {"kit": True}, {"title": "The converter", "kit": True})

    def remove_kit(self):
        """The converter, what it downloaded, and everything unfinished. Finished model files stay, also one that wasn't sent yet."""
        with self.turn:
            self._one_at_a_time()
            self.kit.remove()
            for r in self.runner.shelf.all():
                if r["state"] != "done":
                    self._drop(r)
            for d, ours in (("models", r".+@[0-9a-f]{12}"), ("work", r"c[0-9a-f]{12}"), ("server", r"(sha256-[0-9a-f]{64}|.+\.whl|tiiny-panel-.+)(\.part|\.pieces)?")):
                take_away(self.kit.base / d, ours)

    @staticmethod
    def try_token(token: str):
        if not re.fullmatch(r"hf_[A-Za-z0-9_]{8,200}", token):
            raise BadRequest("A Hugging Face token begins with hf_ and has only letters and digits after it.")
        hub.token_works(token)

    def folder_card(self, folder: str) -> dict:
        """A model in a folder on this computer."""
        m, config, generation = local(folder)
        info = self.devconn.resolve()
        have = self._have(info) if info["address"] else {}
        name = Path(folder).name
        here = self._here(dict(m, repo="local/" + (re.sub(r"[^\w.\-]+", "-", name).strip("-.") or "model")), config, generation, have)
        here["cant_send"] = send.takes(info) if info["address"] else ""
        return {"repo": "", "folder": folder, "title": nice_name(name), "url": "", "tiiny_asked": False, "store": None, "have": None, "tiiny": None, "here": here, "way": "here" if here["ok"] else "none"}

    # ---- finished model files
    def files(self) -> list:
        out = []
        for p in sorted((self.kit.base / "files").glob("*" + ENDING), key=lambda p: -p.stat().st_mtime):
            about = {}
            try:
                about = json.loads(Path(str(p) + ".json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            m = about.get("manifest") or {}
            out.append({"name": p.name, "bytes": p.stat().st_size, "when": about.get("when") or p.stat().st_mtime, "title": m.get("display_name") or p.name[:-len(ENDING)], "model": m.get("model_id") or "",
                        "kind": about.get("kind") or "", "npu": m.get("npu_usage"), "params": m.get("params") or ""})
        return out

    def file(self, name: str) -> Path:
        p = self.kit.base / "files" / str(name or "")
        if "/" in str(name) or not str(name).endswith(ENDING) or not p.is_file():
            raise BadRequest("That file isn't here any more.")
        return p

    def delete_file(self, name):
        self.file(name)
        its = [r for r in self.runner.shelf.all() if r["state"] != "done" and (r.get("file") or {}).get("name") == name]
        if any(r["state"] == "running" and not self._broke_off(r["id"]) for r in its):
            raise BadRequest("This file is being sent right now.")
        for x in ("", ".json"):
            try:
                os.unlink(self.kit.base / "files" / (name + x))
            except OSError:
                pass
        for r in its:
            if r.get("only_send"):   # there's nothing to go on with
                self._drop(r)
            else:                    # it makes a new one, and doesn't take another file of this name for its own
                self.runner.shelf.save(dict(r, file=None))

    def send_file(self, name):
        """Send a finished file again, to this or another Tiiny."""
        p = self.file(name)
        try:
            about = json.loads(Path(str(p) + ".json").read_text(encoding="utf-8"))
            m = about["manifest"]
            have = self._have(self.devconn.resolve())
            if str(m["model_id"]).lower() in have:
                raise BadRequest(f"{m['model_id']} is on your Tiiny already.")
            run = {"id": new_id("c"), "created": time.time(), "state": "running", "step": "send", "save": True, "keep": False, "send": True, "only_send": True, "repo": (m.get("source") or {}).get("huggingface") or "", "sha": "", "folder": str(p.parent),
                   "title": m["display_name"], "model_id": m["model_id"], "bits": 8, "version": str(m["version"]), "judged": {"kind": about["kind"], "npu": {}, "package": {8: about["bytes"]}, "download": 0},
                   "file": {"path": str(p), "name": p.name, "bytes": about["bytes"], "sha256": about["sha256"]}, "description": ""}
        except (OSError, ValueError, KeyError, TypeError):
            raise BadRequest("The notes that belong to this file are missing. Add it with “Add a model file”.")
        with self.turn:
            return self._go(run)

    # ---- a file from somewhere else
    def receive(self, name: str, size) -> dict:
        """Somebody's model file is coming: it is passed on to the Tiiny piece by piece and not kept here."""
        name = Path(str(name or "")).name
        if not name.endswith((ENDING, ".tar.zst")):
            raise BadRequest(f"A model file's name ends with {ENDING}. This one is something else.")
        if not isinstance(size, int) or isinstance(size, bool) or not 1000 < size < 200e9:
            raise BadRequest("That file is empty, or too large.")
        fid = new_id("i")

        def keep(up):
            self.incoming[fid] = {"up": up, "size": size, "name": name, "next": 0, "sha": hashlib.sha256(), "touched": time.time(), "lock": threading.Lock(), "line": send.Line(self.devconn.resolve)}
            try:
                self.runner.shelf.coming(add=up["id"])
            except BaseException:   # the disk is full: this file isn't coming after all
                self.incoming.pop(fid, None)
                raise
        up = send.kept(self.devconn.resolve(), send.begin(self.devconn.resolve(), name, size, self._spare()), keep)
        for k in [k for k, x in list(self.incoming.items()) if time.time() - x["touched"] > 7200]:
            self.refuse_received(k)
        return {"id": fid, "piece": up["piece"], "count": up["count"]}

    def _spare(self):
        """Gives up uploads this panel can do without, one with each step, the least useful first. The Tiiny takes only two at a
        time, and keeps one that was left behind for a day: a page that was closed before somebody decided mustn't block the next
        file for that long."""
        shelf, known = self.runner.shelf, {x["up"]["id"] for x in list(self.incoming.values())}
        for i in shelf.coming():
            if i not in known and self._let_go({"id": i}, 8):   # cancelled a moment ago, or from before the panel was restarted
                yield i
        for k, x in sorted(list(self.incoming.items()), key=lambda kx: kx[1]["touched"]):
            if time.time() - x["touched"] > IDLE and not x.get("adding"):
                self.incoming.pop(k, None)
                x["line"].cut()
                if self._let_go(x["up"], 8):
                    yield x["up"]["id"]
        for run in reversed(shelf.all()):   # stopped on its way: when it goes on, it's sent from the beginning
            if run.get("upload") and run["state"] != "done" and (run["state"] != "running" or self._broke_off(run["id"])) and self._let_go(run["upload"], 8):
                shelf.save(dict(run, upload=None))
                yield run["id"]

    def _coming(self, fid) -> dict:
        x = self.incoming.get(fid)
        if not x:
            raise BadRequest("This upload is over. Choose the file again.")
        x["touched"] = time.time()
        return x

    def piece(self, fid, n: int, data: bytes) -> dict:
        x = self._coming(fid)
        with x["lock"]:
            if n < x["next"]:
                return {"next": x["next"]}   # it's there already: the answer got lost
            if n > x["next"] or len(data) != min(x["up"]["piece"], x["size"] - n * x["up"]["piece"]):
                raise BadRequest("The pieces came in the wrong order. Choose the file again.")
            send.put(x["line"](), x["up"], n, data, len(data))
            x["sha"].update(data)
            x["next"] = n + 1
            return {"next": x["next"]}

    def received(self, fid) -> dict:
        """All of it arrived: what does the Tiiny say about it? Nothing is added by this."""
        x = self._coming(fid)
        info = x["line"]()
        if x["next"] != x["up"]["count"]:
            raise BadRequest("The file isn't complete yet.")
        try:
            send.complete(info, x["up"], x["sha"].hexdigest())
        except send.Refused as e:
            self.refuse_received(fid)
            raise BadRequest(f"{e} Choose it again.")
        said = send.look(info, x["up"])
        m = said["about"]
        source = m.get("source") if isinstance(m.get("source"), dict) else {}
        s = lambda v, n=200: str(v if isinstance(v, (str, int, float)) else "")[:n]   # noqa: E731
        x["about"], x["bad"] = None, bool(said["errors"])
        x["about"] = {"model": s(m.get("model_id")), "title": s(m.get("display_name") or m.get("model_id")), "description": s(m.get("description"), 600), "type": s(m.get("type")), "npu": m.get("npu_usage"),
                      "npu_mb": m.get("npu_mb"), "params": s(m.get("params")), "version": s(m.get("version")), "source": s(source.get("huggingface")), "license": s(source.get("license")),
                      "made_with": s(source.get("made_with")), "program": s((said["image"].get("tags") or [""])[0] if isinstance(said["image"].get("tags"), list) else ""), "bytes": x["size"]}
        have = x["about"]["model"].lower() in self._have(info)
        x["bad"] = x["bad"] or have or not x["about"]["model"]
        if x["bad"]:   # it can't be added: its place on the Tiiny is free for another one
            self.refuse_received(fid)
        return {"about": x["about"], "errors": said["errors"], "warnings": said["warnings"], "have": have}

    def add_received(self, fid):
        x = self._coming(fid)
        if not x.get("about"):
            raise BadRequest("Your Tiiny hasn't looked at this file yet.")
        if x["bad"]:
            raise BadRequest("Your Tiiny doesn't take this file.")

        def work(job):
            job.update(message="Your Tiiny is adding it", progress=0)
            x["adding"] = True
            try:
                model = send.add(self.devconn.resolve, x["up"], x["about"]["model"], tell=lambda share, what: job.update(progress=share))
            except send.Refused:   # its place on the Tiiny is free for another one
                self.refuse_received(fid)
                raise
            finally:
                x["adding"] = False
            self.incoming.pop(fid, None)
            self.runner.shelf.coming(drop=x["up"]["id"])
            return {"model": model or x["about"]["model"]}
        return self.jobs.start("modelfile", f"Adding {x['about']['title']}", work, {"title": x["about"]["title"]})

    def refuse_received(self, fid):
        """Somebody decided against it. A piece that's still on its way is cut off: before that, the Tiiny doesn't free the place."""
        x = self.incoming.pop(fid, None)
        if x:
            x["line"].cut()
            threading.Thread(target=self._let_go, args=(x["up"], 300), daemon=True).start()

    # ---- for the page
    def overview(self) -> dict:
        shelf = self.runner.shelf
        now = self.jobs.running("convert")
        runs = []
        for r in shelf.all():
            if r["state"] == "done":
                continue
            if r["state"] == "running" and self._broke_off(r["id"]):
                r.update(state="failed", error="It broke off, probably because this computer's disk is full. Make some room, then press Continue.")
            left = shelf.leftovers(r) + ((r.get("file") or {}).get("bytes") or 0)
            runs.append({**{k: r.get(k) for k in ("id", "title", "repo", "state", "step", "error", "reason", "created", "updated", "bits", "send")},
                         "held": left, "job": now.id if now and now.meta.get("run") == r["id"] else None})
        done = [{k: r.get(k) for k in ("id", "title", "repo", "finished", "added", "took", "bits")} for r in shelf.all() if r["state"] == "done"][:5]
        base = self.kit.base
        try:
            free = shutil.disk_usage(base).free
        except OSError:
            free = None
        held, kit = {d: size_of(base / d) for d in ("models", "server", "files")}, self.kit.status()
        if now:   # what's there is being worked with, not left behind
            kit["left"] = 0
        return {"kit": kit, "job": now.info() if now else None, "runs": runs, "done": done, "files": self.files(), "token": bool(self.token()), "starters": self.starters(),
                "works": catalog.ways(), "here": {**memory(), "disk_free": free, "cores": os.cpu_count()}, "held": held, "where": str(base)}

    def _broke_off(self, rid) -> bool:
        """It says it's running, but nothing runs: it ended, and even that couldn't be written down."""
        with self.turn:   # not between the note that it runs and its start
            try:
                return not self.jobs.running("convert", run=rid) and self.runner.shelf.get(rid)["state"] == "running"
            except BadRequest:
                return False

    def starters(self) -> list:
        return [dict(s) for s in catalog.STARTERS]

    def log(self, rid) -> str:
        run = self.runner.shelf.get(rid)
        try:
            return (self.runner.shelf.base / "jobs" / (run["id"] + ".log")).read_text(encoding="utf-8", errors="replace")[-400_000:]
        except OSError:
            return ""


def formats(files) -> dict:
    """How many numbers of each format are in these safetensors files. Their beginning says so."""
    out = {}
    for p in files:
        try:
            with open(p, "rb") as f:
                n = int.from_bytes(f.read(8), "little")
                head = json.loads(f.read(n)) if 0 < n < 100_000_000 else {}
            for name, t in head.items():
                if name != "__metadata__":
                    size = 1
                    for x in t["shape"]:
                        size *= int(x)
                    out[str(t["dtype"])] = out.get(str(t["dtype"]), 0) + size
        except (OSError, ValueError, KeyError, TypeError, AttributeError):    # a broken file is refused when it's converted
            pass
    return out


def local(folder: str) -> tuple:
    """A model that lies on this computer: the same facts hub.model() finds on Hugging Face."""
    d = Path(folder)
    if not d.is_absolute() or not d.is_dir():
        raise BadRequest("That folder isn't there.")

    def read(name):
        try:
            x = json.loads((d / name).read_text(encoding="utf-8"))
            return x if isinstance(x, dict) else {}
        except (OSError, ValueError):
            return {}
    config = read("config.json")
    if not config:
        raise BadRequest("There is no model in that folder: a model has a config.json beside its files.")
    files = [{"name": p.name, "size": p.stat().st_size, "sha256": None, "git": None} for p in sorted(d.iterdir()) if p.is_file()]
    try:
        template = (d / "chat_template.jinja").read_text(encoding="utf-8")
    except (OSError, ValueError):
        template = read("tokenizer_config.json").get("chat_template")
    kinds = formats(d / f["name"] for f in files if f["name"].endswith(".safetensors"))
    m = {"repo": "", "sha": "", "gated": False, "task": "", "library": "", "tags": [], "model_type": str(config.get("model_type") or ""), "quantized": bool(config.get("quantization_config")),
         "adapter": (d / "adapter_config.json").is_file(), "params": sum(kinds.values()) or None, "kinds": kinds, "base": {}, "license": {"id": "", "name": "", "link": ""}, "files": files, "languages": [], "template": bool(template), "tools": hub.uses_tools(template)}
    return m, config, read("generation_config.json") or None
