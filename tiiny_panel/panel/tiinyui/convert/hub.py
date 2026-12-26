"""Hugging Face, where the models come from: what a link means, what a model is, searching, and which files to fetch.
Only model files in the safe format (safetensors) and settings are ever fetched. Program files in a repository are left
alone, and nothing from a repository is run."""

from __future__ import annotations

import json
import re
import time
import urllib.parse

from ..common import BadRequest
from . import fetch
from .server.chat import calls

HOST = "https://huggingface.co"
LARGEST_TEXT = 40 * 1024 * 1024
WAITS = (0.4, 1.2)       # seconds: a connection that breaks off is tried again
NAME = r"[A-Za-z0-9][\w.\-]{0,95}"
REPO = re.compile(rf"({NAME})/({NAME})", re.A)
SHA = re.compile(r"[0-9a-f]{40}")
PAGE = "https://huggingface.co"     # for links people click, and for the Tiiny
LISTED = ("config", "downloads", "likes", "gated", "pipeline_tag", "tags", "lastModified", "library_name", "safetensors", "siblings", "sha")   # siblings: the names of its files, without sizes
# What the converter and the program on the Tiiny read, besides the model itself.
SETTINGS_FILES = re.compile(r"(config|generation_config|preprocessor_config|processor_config|video_preprocessor_config|tokenizer|tokenizer_config|special_tokens_map|"
                            r"added_tokens|vocab|normalizer|chat_template|model\.safetensors\.index)\.json|merges\.txt|chat_template\.jinja|tokenizer\.model|"
                            r"(README|LICEN[CS]E|NOTICE|USE_POLICY)([\w\-]|\.\d)*(\.(md|txt))?", re.I)


class HubError(BadRequest):
    """What Hugging Face said, in words for the page. kind: offline | missing | locked | token | busy."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def parse(text: str) -> dict:
    """What somebody typed: {"repo", "rev"} for a link or an owner/name, {"search"} for words."""
    t = (text or "").strip().strip("<>\"'").strip()
    if not t:
        raise BadRequest("Paste a link, or type what you're looking for.")
    if len(t) > 500:
        raise BadRequest("That's too long for a link or a search.")
    m = re.match(r"(?:https?://)?(?:www\.)?(huggingface\.co|hf\.co)(?:/(.*))?$", t, re.I)
    if m:
        path = urllib.parse.unquote((m[2] or "").split("?")[0].split("#")[0]).strip("/")
        for kind, what in (("datasets/", "a data set"), ("spaces/", "an app (a Space)"), ("collections/", "a collection"), ("papers/", "a paper"), ("blog/", "a blog post"), ("docs/", "a manual")):
            if path.lower().startswith(kind):
                raise BadRequest(f"That link leads to {what}, not to a model.")
        bits = path.split("/")
        if len(bits) >= 2 and REPO.fullmatch("/".join(bits[:2]).split(":")[0]):
            rev = bits[3] if len(bits) > 3 and bits[2] in ("tree", "blob", "resolve", "commit") else "main"
            return {"repo": "/".join(bits[:2]).split(":")[0], "rev": rev if re.fullmatch(r"[\w.\-]{1,100}", rev) else "main"}
        raise BadRequest("That's a page of Hugging Face, but not a model's. A model's link looks like https://huggingface.co/owner/model")
    if re.match(r"\w+://", t):
        raise BadRequest("Models come from Hugging Face. A model's link looks like https://huggingface.co/owner/model")
    if REPO.fullmatch(t):
        return {"repo": t, "rev": "main"}
    words = " ".join(re.sub(r"[^\w.\-/ ]", " ", t).split())
    if len(words) < 2:
        raise BadRequest("Type at least two letters.")
    return {"search": words[:120]}


def get(path: str, token: str = "", timeout: float = 20, largest: int = LARGEST_TEXT) -> bytes:
    for wait in (*WAITS, None):
        began = time.time()
        try:
            with fetch.open_url(HOST + path, token=token, timeout=timeout) as r:
                b = r.read(largest + 1)
            break
        except fetch.FetchError as e:
            trouble, hiccup = said(e, bool(token)), e.kind == "offline" or (e.status or 0) >= 500
        except OSError as e:
            trouble, hiccup = HubError("offline", f"The connection to huggingface.co broke off ({e})."), True
        if wait is None or not hiccup or time.time() - began > 5:
            raise trouble
        time.sleep(wait)
    if len(b) > largest:
        raise HubError("busy", "Hugging Face sent more than expected.")
    return b


def said(e: fetch.FetchError, with_token: bool) -> BadRequest:
    """A refusal of Hugging Face in plain words."""
    if e.code == "GatedRepo" or (e.status == 403 and with_token):
        return HubError("locked", "This model is locked: its makers want you to agree to their terms on its page first." if not with_token else
                        "This model is locked, and your token doesn't open it. Agree to the terms on the model's page with the account the token belongs to (some makers answer by hand, which can take a while).")
    if e.status == 401:
        return HubError("token", "Hugging Face doesn't accept your token. Make a new one, or remove it.") if with_token else HubError("missing", "Hugging Face has no such model, or it's private.")
    if e.status in (404, 410):
        return HubError("missing", "Hugging Face has no such model.")
    if e.status == 429:
        return HubError("busy", "Hugging Face asks for a pause: too many questions from your network in the last minutes. Try again in five minutes.")
    if e.status:
        return HubError("busy", f"Hugging Face is having trouble (it answered {e.status}). Try again in a while.")
    return HubError("offline", str(e))


def _json(path, token="", timeout=20):
    b = get(path, token, timeout)
    try:
        return json.loads(b)
    except (ValueError, RecursionError):
        raise HubError("busy", "Hugging Face's answer couldn't be read.")


def base_of(tags, card=None) -> dict:
    """What a model was made from, and how: {"repo", "how": "quantized" | "finetune" | "adapter" | "merge" | ""}."""
    best = {}
    for t in tags or []:
        m = re.fullmatch(rf"base_model:(?:(quantized|finetune|adapter|merge):)?({NAME}/{NAME})", str(t), re.A)
        if m and (m[1] or not best):
            best = {"repo": m[2], "how": m[1] or ""}
    if not best and isinstance(card, dict):
        b = card.get("base_model")
        b = b[0] if isinstance(b, list) and b else b
        if isinstance(b, str) and REPO.fullmatch(b):
            best = {"repo": b, "how": ""}
    return best


def uses_tools(template):
    """Can a model with this chat template use tools? None: there's no template to tell."""
    if isinstance(template, list):   # several, each with a name
        named = {str(t.get("name")): t.get("template") for t in template if isinstance(t, dict)}
        template = named.get("tool_use") or named.get("default")
    return calls.ways(template) is not None if isinstance(template, str) and template else None


def count(n, otherwise=0):
    """A number of things or bytes, as far as it can be one."""
    return n if isinstance(n, int) and not isinstance(n, bool) and 0 <= n < 1 << 50 else otherwise


def tidy(d: dict) -> dict:
    """One entry of Hugging Face, with what the panel uses of it."""
    tags = [str(t) for t in d.get("tags") or [] if isinstance(t, str)]
    card = d.get("cardData") if isinstance(d.get("cardData"), dict) else {}
    config = d.get("config") if isinstance(d.get("config"), dict) else {}
    st = d.get("safetensors") if isinstance(d.get("safetensors"), dict) else {}
    lic = next((t[8:] for t in tags if t.startswith("license:")), "") or (card.get("license") if isinstance(card.get("license"), str) else "")
    name = card.get("license_name") if isinstance(card.get("license_name"), str) else ""
    link = card.get("license_link") if isinstance(card.get("license_link"), str) else ""
    kinds = {str(k): count(n) for k, n in (st.get("parameters") if isinstance(st.get("parameters"), dict) else {}).items() if count(n)}   # how many numbers of each format
    files = [{"name": str(s.get("rfilename") or ""), "size": count(s.get("size"), None), "sha256": (s.get("lfs") or {}).get("sha256") if isinstance(s.get("lfs"), dict) else None, "git": s.get("blobId")}
             for s in d.get("siblings") or [] if isinstance(s, dict)]
    told = config.get("tokenizer_config") if isinstance(config.get("tokenizer_config"), dict) else {}
    template = config.get("chat_template_jinja") or told.get("chat_template")
    return {"repo": str(d.get("id") or d.get("modelId") or ""), "sha": str(d.get("sha") or ""), "gated": d.get("gated") or False, "private": bool(d.get("private")),
            "disabled": bool(d.get("disabled")), "task": str(d.get("pipeline_tag") or ""), "library": str(d.get("library_name") or ""), "tags": tags,
            "model_type": str(config.get("model_type") or ""), "quantized": bool(config.get("quantization_config")), "adapter": bool(config.get("peft")) or "adapter" in tags or "lora" in [t.lower() for t in tags],
            "template": bool(template) or any(f["name"] in ("chat_template.jinja", "chat_template.json") for f in files), "tools": uses_tools(template),
            "params": max(count(st.get("total")), sum(kinds.values())) or None, "kinds": kinds, "base": base_of(tags, card),
            "license": {"id": lic, "name": name[:80], "link": link if link.startswith("https://") else (f"{HOST}/{d.get('id')}/blob/main/{urllib.parse.quote(link)}" if link and ":" not in link else "")},
            "downloads": count(d.get("downloads")), "likes": count(d.get("likes")), "updated": str(d.get("lastModified") or ""),
            "languages": [x for x in (card.get("language") if isinstance(card.get("language"), list) else [card.get("language")]) if isinstance(x, str)][:200],
            "files": files}


def tidied(rows) -> list:
    """Many of them. Anybody can publish a model there and write anything into it: what makes no sense is left out."""
    out = []
    for d in rows if isinstance(rows, list) else []:
        try:
            if REPO.fullmatch(str(d.get("id") or d.get("modelId") or "")):
                out.append(tidy(d))
        except Exception:   # noqa: BLE001
            pass
    return out


def model(repo: str, rev: str = "main", token: str = "") -> dict:
    """Everything about one model."""
    if not REPO.fullmatch(repo or ""):
        raise BadRequest("That isn't the name of a model on Hugging Face.")
    q = "" if rev == "main" else "/revision/" + urllib.parse.quote(rev, safe="")
    d = _json(f"/api/models/{repo}{q}?blobs=true", token)
    m = next(iter(tidied([d])), None)
    if not m or not SHA.fullmatch(m["sha"]):   # its folder here is named after both
        raise HubError("busy", "What Hugging Face says about this model couldn't be read.")
    if m["disabled"]:
        raise HubError("missing", "Hugging Face has taken this model down.")
    return m


def text(repo: str, sha: str, name: str, token: str = "", largest: int = LARGEST_TEXT) -> str:
    where = f"{urllib.parse.quote(sha or 'main', safe='')}/{urllib.parse.quote(name)}"
    b = get(f"/{repo}/raw/{where}", token, largest=largest)      # in one go: /resolve/ leads to another address first
    if b.startswith(b"version https://git-lfs."):                # kept elsewhere, as large files are
        b = get(f"/{repo}/resolve/{where}", token, largest=largest)
    return b.decode("utf-8", "replace")


def config(repo: str, sha: str, name: str = "config.json", token: str = "") -> dict:
    """A settings file of a model; {} when there is none, or it isn't one."""
    try:
        d = json.loads(text(repo, sha, name, token, 4 * 1024 * 1024))
    except (ValueError, RecursionError):
        return {}
    except HubError as e:
        if e.kind == "missing":
            return {}
        raise
    return d if isinstance(d, dict) else {}


def search(words: str, token: str = "", limit: int = 24, kind: str = "", language: str = "") -> list:
    """The most downloaded models with these words in their names. kind: only this type of model, with files in the safe format;
    language: only those that say they know it ("no"), or all of them ("en no")."""
    only = [("filter", x) for x in ("safetensors", kind, *language.split())] if kind else []
    q = urllib.parse.urlencode([("search", words), ("limit", limit), ("sort", "downloads")] + only + [("expand[]", x) for x in LISTED])
    return tidied(_json("/api/models?" + q, token))


def token_works(token: str) -> None:
    """Does Hugging Face accept this token? Its answer (who you are there) isn't kept or shown."""
    try:
        get("/api/whoami-v2", token, largest=1024 * 1024)
    except HubError as e:
        if e.kind in ("token", "locked"):
            raise HubError("token", "Hugging Face doesn't accept this token. Copy it once more, or make a new one.")
        raise


def weights(m: dict) -> list:
    """The model's own files: safetensors at the top of the repository. When a repository has them twice (split and in one,
    or in Mistral's own format as well), the ones the converter reads."""
    st = [f for f in m["files"] if "/" not in f["name"] and f["name"].endswith(".safetensors")]
    split = [f for f in st if re.fullmatch(r"model[\w.\-]*-\d{5}-of-\d{5}\.safetensors", f["name"])]
    whole = [f for f in st if f["name"] == "model.safetensors"]
    index = any(f["name"] == "model.safetensors.index.json" for f in m["files"])
    return (split if split and (index or not whole) else whole) or [f for f in st if not f["name"].startswith("consolidated")]


def wanted(m: dict) -> list:
    """The files to fetch: the model, and the settings around it."""
    return weights(m) + [f for f in m["files"] if "/" not in f["name"] and SETTINGS_FILES.fullmatch(f["name"]) and (f["size"] or 0) <= 60_000_000]


def url(repo: str, sha: str, name: str) -> str:
    return f"{HOST}/{repo}/resolve/{urllib.parse.quote(sha, safe='')}/{urllib.parse.quote(name)}"
