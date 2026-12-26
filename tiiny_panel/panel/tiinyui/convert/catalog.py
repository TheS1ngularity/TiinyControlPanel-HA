"""Which models can be converted, and what each one needs. Only kinds that were really converted and tried on a Tiiny are
offered (TRIED below); everything else is refused with the reason, before anything is downloaded.

The numbers come from the model's own config.json. They are worked out the way the converter lays a model out in the
Tiiny's memory, and were compared with what the tried ones really take."""

from __future__ import annotations

import itertools
import math
import re

from . import hub

CONTEXT = 65536           # tokens: the converter's fixed choice for every chat model
SMALL = 1.5e9             # numbers: below this, models get tools wrong. Ten questions with the panel's 15 tools (2026-12-23): Qwen3 0.6B missed 7 of 8,
                          # Qwen3.5 0.8B and MiniCPM5 1B found 7 and 8 of 8 but also used one when none was needed, Qwen3.5 2B and Ministral 3 3B found all 8
NPU_MB = 49_024           # the Tiiny's memory for models
IMAGE_BYTES = {"chat": 65_000_000, "speech": 95_000_000, "sees": 72_000_000}   # the program that runs it, packed

# What the converter calls each size, by the number of layers. "main": which of its names stands for which width.
FAMILIES = {
    "llama": {"name": "Llama", "kind": "chat", "types": ("llama",), "sizes": {16: "llama_3_2_1b", 24: "minicpm5_1b", 28: "llama_3_2_3b", 32: "llama_3_1_8b"}},
    "qwen3": {"name": "Qwen3", "kind": "chat", "types": ("qwen3",), "sizes": {28: "qwen3_0.6b", 36: {2560: "qwen3_4b", 4096: "qwen3_8b", 0: "qwen3_4b"}}},
    "ministral3": {"name": "Ministral 3", "kind": "chat", "types": ("mistral3", "ministral3"), "sizes": {26: "ministral_3_3b", 34: "ministral_3_8b"}},
    "qwen3_5": {"name": "Qwen3.5", "kind": "sees", "types": ("qwen3_5", "qwen3_5_text"), "sizes": {24: {1024: "qwen3_5_0.8b", 2048: "qwen3_5_2b", 0: "qwen3_5_2b"}, 32: {2560: "qwen3_5_4b", 4096: "qwen3_5_9b", 0: "qwen3_5_4b"}, 64: "qwen3_5_27b"}},
    "gemma4_e": {"name": "Gemma 4 E", "kind": "sees", "types": ("gemma4", "gemma4_text"), "sizes": {35: "gemma4_e2b", 42: "gemma4_e4b"}},
    "gemma4": {"name": "Gemma 4", "kind": "sees", "types": ("gemma4", "gemma4_unified", "gemma4_text", "gemma4_unified_text"), "sizes": {30: "gemma4_26b_a4b", 48: "gemma4_12b", 60: "gemma4_31b"}},
    "whisper": {"name": "Whisper", "kind": "speech", "types": ("whisper",), "sizes": None},
}
# Tried on a real Tiiny, the whole way: converted here, loaded there, compared with the original. The converter's name for
# the size, and the width: another model with as many layers is still another model.
TRIED = {
    "qwen3_0.6b:1024": "2026-12-22",
    "whisper:1280": "2026-12-23",
    "whisper:768": "2026-12-23",
    "whisper:384": "2026-12-23",
    "qwen3_5_0.8b:1024": "2026-12-23",
    "qwen3_5_2b:2048": "2026-12-23",
    "minicpm5_1b:1536": "2026-12-23",
    "ministral_3_3b:3072": "2026-12-23",
    "gemma4_e2b:1536": "2026-12-23",
    "llama_3_1_8b:4096": "2026-12-23",
}
# A few to start with: tried here, described in plain words. The page shows them to whoever doesn't know what to look for.
STARTERS = [
    {"repo": "Qwen/Qwen3.5-2B", "title": "Qwen3.5 2B", "kind": "sees", "text": "It sees: ask it about photos, receipts, signs and charts. Good for everyday questions, too."},
    {"repo": "Qwen/Qwen3.5-0.8B", "title": "Qwen3.5 0.8B", "kind": "sees", "text": "It sees too, takes half the memory and answers twice as fast, but misreads a word now and then."},
    {"repo": "google/gemma-4-E2B-it", "title": "Gemma 4 E2B", "kind": "sees", "text": "It sees as well, reads small print, and is the best of these with tools. From Google. A bigger download, and slower."},
    {"repo": "mistralai/Ministral-3-3B-Instruct-2512-BF16", "title": "Ministral 3 3B", "kind": "chat", "text": "Good answers for its size, in many languages, and it reads long texts. From Mistral AI in France."},
    {"repo": "openbmb/MiniCPM5-1B", "title": "MiniCPM5 1B", "kind": "chat", "text": "Small and fast, for short questions in English and Chinese."},
    {"repo": "NbAiLab/nb-whisper-large", "title": "NB-Whisper Large", "kind": "speech", "text": "Writes down Norwegian speech, bokmål and nynorsk. From the National Library of Norway."},
    {"repo": "fdtn-ai/Foundation-Sec-8B-Reasoning", "title": "Foundation-Sec 8B", "kind": "chat", "text": "For IT security: weaknesses, attacks, log files. It thinks before it answers. From Cisco. A big download (16 GB)."},
    {"repo": "Qwen/Qwen3-0.6B", "title": "Qwen3 0.6B", "kind": "chat", "text": "Tiny and very fast. Good for trying out how converting works; its answers are simple."},
]
# What was found out about a speech model while trying it: the languages to listen for when nobody says, and how sure it is when it guesses.
SPEECH = {"NbAiLab/nb-whisper-large": {"languages": ["no", "en"], "unsure": -0.6}}
ONLY_TEXT = "This version reads text only: its part for pictures was taken out. The converter needs the whole model."
OTHER_FORMS = (("gguf", "GGUF, for llama.cpp, Ollama and LM Studio"), ("mlx", "MLX, for Macs"), ("awq", "AWQ"), ("gptq", "GPTQ"), ("exl2", "EXL2"), ("exl3", "EXL3"),
               ("onnx", "ONNX"), ("openvino", "OpenVINO"), ("litert-lm", "LiteRT, for phones"), ("coreml", "Core ML, for Apple devices"), ("compressed-tensors", "compressed tensors"))
TASKS = {"text-to-image": "makes pictures", "image-to-image": "changes pictures", "text-to-video": "makes videos", "image-to-video": "makes videos", "text-to-speech": "speaks",
         "text-to-audio": "makes sounds", "feature-extraction": "turns text into numbers for searching", "sentence-similarity": "turns text into numbers for searching",
         "text-ranking": "sorts search results", "image-to-3d": "makes 3D models", "text-to-3d": "makes 3D models", "object-detection": "finds things in pictures",
         "image-classification": "sorts pictures", "text-classification": "sorts text", "token-classification": "marks words in text", "fill-mask": "fills in gaps in text",
         "translation": "translates", "summarization": "summarises", "time-series-forecasting": "predicts numbers", "reinforcement-learning": "plays or steers"}

# Hugging Face's search only knows names. A language, or what a model is for, is looked for with its filters instead.
TONGUES = {"Afrikaans": "af", "Arabic": "ar", "Basque": "eu", "Bengali": "bn", "Bulgarian": "bg", "Catalan": "ca", "Chinese": "zh", "Croatian": "hr", "Czech": "cs", "Danish": "da", "Dutch": "nl",
           "English": "en", "Estonian": "et", "Filipino": "tl", "Finnish": "fi", "French": "fr", "Galician": "gl", "German": "de", "Greek": "el", "Hebrew": "he", "Hindi": "hi", "Hungarian": "hu",
           "Icelandic": "is", "Indonesian": "id", "Irish": "ga", "Italian": "it", "Japanese": "ja", "Korean": "ko", "Latvian": "lv", "Lithuanian": "lt", "Malay": "ms", "Marathi": "mr",
           "Norwegian": "no nb", "Persian": "fa", "Polish": "pl", "Portuguese": "pt", "Romanian": "ro", "Russian": "ru", "Serbian": "sr", "Slovak": "sk", "Slovenian": "sl", "Spanish": "es",
           "Swahili": "sw", "Swedish": "sv", "Tamil": "ta", "Telugu": "te", "Thai": "th", "Turkish": "tr", "Ukrainian": "uk", "Urdu": "ur", "Vietnamese": "vi", "Welsh": "cy"}
TONGUE_WORDS = {**{t.lower(): t for t in TONGUES}, "norsk": "Norwegian", "bokmål": "Norwegian", "bokmal": "Norwegian", "nynorsk": "Norwegian", "dansk": "Danish", "svenska": "Swedish", "suomi": "Finnish",
                "íslenska": "Icelandic", "deutsch": "German", "français": "French", "francais": "French", "español": "Spanish", "espanol": "Spanish", "italiano": "Italian", "português": "Portuguese",
                "portugues": "Portuguese", "nederlands": "Dutch", "polski": "Polish", "čeština": "Czech", "magyar": "Hungarian", "română": "Romanian", "ελληνικά": "Greek", "türkçe": "Turkish",
                "русский": "Russian", "українська": "Ukrainian", "العربية": "Arabic", "עברית": "Hebrew", "فارسی": "Persian", "farsi": "Persian", "हिन्दी": "Hindi", "ไทย": "Thai", "中文": "Chinese",
                "mandarin": "Chinese", "日本語": "Japanese", "한국어": "Korean"}
MEANT = {   # what a model is for: in words, the words people use for it, and what Tiiny's store calls it. The first that fits counts.
    "speak": ("that speak", r"text.to.speech|tts|read\w* aloud|speaks?", ("text-to-speech",)),
    "draw": ("that draw pictures", r"text.to.image|(?:image|picture|photo)s?.(?:generat|edit|mak)\w+|draw\w*|paint\w*", ("text-to-image",)),
    "video": ("that make videos", r"(?:text.to.)?videos?|films?", ("text-to-video",)),
    "music": ("that make music", r"music|songs?", ("music generation",)),
    "3d": ("that make 3D objects", r"(?:(?:text|image).to.)?3d", ("image-to-3d",)),
    "find": ("for searching by meaning", r"embeddings?|semantic search", ("text embedding",)),
    "speech": ("that write down speech", r"speech.to.text|speech|hears?|listens?|voices?|spoken|audio|dictat\w+|transcri\w+|subtitles?|recordings?|interviews?|meetings?|asr", ("asr",)),
    "sees": ("that see pictures", r"(?:picture|photo|photograph|image|screenshot|receipt|chart|diagram)s?|vision|visual|ocr|handwriting", ("image-text-to-text",)),
    "chat": ("for chatting", r"chat(?:s|ting|bots?)?|assistants?|conversations?|translat\w+", ("text generation", "image-text-to-text"))}
PURPOSE = re.compile(rf"\b(?:{'|'.join(how for _, how, _ in MEANT.values())})\b")
FILLERS = set("a an the and or for in on of to with from about that which who what is are can could my me i model models llm llms ai good best need want find some any something all please language languages "
              "make makes making create creates generate generates write writes writing down read reads see sees understand understands know knows use".split())

# What Tiiny's store calls the models that do the same as one of Hugging Face's tasks.
IN_STORE = {"text-to-image": ("text-to-image",), "image-to-image": ("text-to-image",), "text-to-video": ("text-to-video",), "image-to-video": ("text-to-video",),
            "text-to-speech": ("text-to-speech",), "text-to-audio": ("music generation",), "feature-extraction": ("text embedding",), "sentence-similarity": ("text embedding",),
            "text-ranking": ("text reranking",), "image-to-3d": ("image-to-3d",), "text-to-3d": ("image-to-3d",), "image-to-text": ("image-to-text",), "automatic-speech-recognition": ("asr",),
            "image-text-to-text": ("image-text-to-text",), "any-to-any": ("image-text-to-text",), "text-generation": ("text generation", "image-text-to-text"), "": ("text generation", "image-text-to-text")}


def similar(m: dict, store: list, most=3) -> list:
    """Ready-made models of Tiiny's store that do the same as this one: those of the same name first, then those of about its size."""
    task = "text-ranking" if "rerank" in m["repo"].lower() else m["task"]
    kinds, names = IN_STORE.get(task, ()), [s["name"].lower() for s in store]
    size = lambda text: (lambda n: float(n[1]) * {"K": 1e3, "M": 1e6, "B": 1e9}[n[2].upper()] if n else 0)(re.match(r"\s*([\d.]+)\s*([KMB])", str(text or ""), re.I))   # noqa: E731
    word = lambda name: (re.findall(r"[a-z]+", name.split("/")[-1].lower()) or [""])[0]   # noqa: E731
    mine, own = m["params"] or 0, word(m["repo"])

    def far(s):
        its = size(s["params"])
        return (word(s["id"]) != own, abs(math.log(its / mine)) if its and mine else 9, s["id"])
    # "X-Turbo" or "X-Background-Remove" beside "X": a variant or a helper, not another model
    return sorted((s for s in store if s["type"].lower() in kinds and not any(s["name"].lower().startswith(n + "-") for n in names)), key=far)[:most]


def ways() -> str:
    """What works, for a sentence."""
    names = [f["name"] + {"speech": " (speech)", "sees": " (pictures too)"}.get(f["kind"], "") for k, f in FAMILIES.items() if on(k)]
    return ", ".join(names[:-1]) + (" and " if len(names) > 1 else "") + names[-1]


def types(kind: str = "") -> list:
    """What Hugging Face calls the kinds of models that can be converted: all of them, or those for "chat", "sees" or "speech"."""
    return list(dict.fromkeys(t for k, f in FAMILIES.items() if on(k) and serves(f["kind"], kind) for t in f["types"] if not t.endswith("_text")))


def serves(its: str, kind: str) -> bool:
    """Is a model of this kind what somebody looks for? One that sees pictures can chat as well."""
    return kind in ("", its) or (its, kind) == ("sees", "chat")


def meant(words: str) -> dict:
    """What somebody is looking for, beyond names: {"kind", "codes": languages, each entry together, "rest": words for the names, "store": what Tiiny's
    store calls it, "say": which models these are}; {} when there's nothing of that kind in it."""
    text = " ".join(words.lower().split())
    kind = next((k for k, (_, how, _) in MEANT.items() if re.search(rf"\b(?:{how})\b", text)), "")
    bits = [b for b in (w.strip(".:!?()'\"“”‘’«»") for w in re.findall(r"[^\s,;/]+", PURPOSE.sub(" ", text))) if b]
    tongues = list(dict.fromkeys(TONGUE_WORDS[b] for b in bits if b in TONGUE_WORDS))[:2]
    if not tongues and not kind:
        return {}
    here = not kind or any(f["kind"] == kind for f in FAMILIES.values())   # what can't be converted is only in the store, which doesn't say which languages it knows
    say = " ".join(["models"] + ([MEANT[kind][0]] if kind else []) + (["and" if kind in ("speech", "sees") else "that", "say they know", " and ".join(tongues)] if tongues and here else []))
    return {"kind": kind, "here": here, "codes": [" ".join(c) for c in itertools.product(*(TONGUES[t].split() for t in tongues))] if tongues else [], "rest": " ".join(b for b in bits if b not in TONGUE_WORDS and b not in FILLERS),
            "store": MEANT[kind][2] if kind and not (tongues and here) else (), "say": say}


def tongues_of(m: dict) -> int:
    """How many languages a model says it knows."""
    return sum(bool(re.fullmatch(r"[a-z]{2,3}", t)) for t in m["tags"])


def on(key: str) -> bool:
    """Is this family offered? Once one of its sizes was tried."""
    f = FAMILIES[key]
    if f["sizes"] is None:
        return any(t.startswith(key + ":") for t in TRIED)
    tried = {t.split(":")[0] for t in TRIED}
    return any(t in tried for s in f["sizes"].values() for t in (s.values() if isinstance(s, dict) else (s,)))


def family_of(model_type: str, config: dict = None):
    """The family a model belongs to. Where two share a name, its number of layers says which; without that, one that's offered."""
    keys = [k for k, f in FAMILIES.items() if model_type in f["types"]]
    inner = (config or {}).get("text_config")
    layers = _int(inner if isinstance(inner, dict) else config or {}, "num_hidden_layers")
    return next((k for k in keys if layers and layers in (FAMILIES[k]["sizes"] or ())), None) or next((k for k in keys if on(k)), keys[0] if keys else None)


def kind_of(m: dict) -> str:
    """"chat", "sees" or "speech", for a search result."""
    key = family_of(m["model_type"])
    return FAMILIES[key]["kind"] if key else {"automatic-speech-recognition": "speech", "image-text-to-text": "sees", "any-to-any": "sees"}.get(m["task"], "chat")


def _int(d, *names, default=0) -> int:
    for n in names:
        v = d.get(n)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) < 1e15:   # no "Infinity" either
            return int(v)
    return default


def form_of(m: dict) -> str:
    """The other format a repository is in, or ""."""
    tags = [t.lower() for t in m["tags"]] + [m["library"].lower()]
    for tag, name in OTHER_FORMS:
        if tag in tags or re.search(rf"[-_.]{tag}($|[-_.])", m["repo"].lower()):
            return name
    return ""


def no(why: str, instead: dict = None, what: str = "") -> dict:
    return {"ok": False, "why": why, "instead": instead or None, "what": what}


def shrunk(m: dict) -> bool:
    """Whether its numbers are in a format of 8 bits or less (a few whole numbers beside them are normal)."""
    small = sum(n for k, n in m["kinds"].items() if k not in ("F64", "F32", "F16", "BF16"))
    return small > sum(m["kinds"].values()) * 0.1


def quick(m: dict) -> dict:
    """A first look for search results, without asking anything more: {"mark": "works" | "untried" | "no", "why"}."""
    if m["adapter"]:
        return {"mark": "no", "why": "An add-on for another model"}
    form = form_of(m)
    key = family_of(m["model_type"])
    if m["quantized"] or shrunk(m) or (form and not (key and m["params"])):   # with "params" there are safetensors too, whatever else is there
        return {"mark": "no", "why": f"In another format ({(form or 'shrunk already').split(',')[0]})"}
    if not key or not on(key) or m["task"] in TASKS:
        return {"mark": "no", "why": f"It {TASKS[m['task']]}" if m["task"] in TASKS else "Another kind of model"}
    if m["files"] and not hub.weights(m):
        return {"mark": "no", "why": "Without files in the safe format"}
    return {"mark": "works", "why": FAMILIES[key]["name"]}


def judge(m: dict, config: dict, generation: dict = None, npu_mb: int = NPU_MB) -> dict:
    """Can this model be converted here, and what does it take? {"ok": True, "type", "kind", ...} or {"ok": False, "why", "instead"}.
    `config` and `generation` are its config.json and (for speech) its generation_config.json."""
    try:
        return _judge(m, config, generation, npu_mb)
    except Exception:   # noqa: BLE001: anybody can publish a model, and write anything into its settings
        return no("Its settings file is written in a way the panel can't read.")


def _judge(m: dict, config: dict, generation: dict, npu_mb: int) -> dict:
    base = m["base"].get("repo")
    original = {"repo": base, "why": "the original"} if base and base != m["repo"] else None
    if m["adapter"]:
        return no("This is an add-on (an adapter) for another model, not a whole one. Look for a version with the add-on built in; its makers often call it “merged”.", original)
    form = form_of(m)
    st = hub.weights(m)
    if form and not (st and family_of(m["model_type"]) and not m["quantized"]):
        return no(f"This version is in another format ({form}). Converting needs the original.", original)
    if m["quantized"] or shrunk(m) or any(isinstance(config.get(k), dict) for k in ("quantization_config", "quantization")):
        return no("This version was made smaller already, for other programs. Converting needs the original.", original)
    kind = config.get("model_type") or m["model_type"]
    key = family_of(kind, config)
    what = TASKS.get(m["task"])
    if not key or not on(key) or what:
        if many_experts(config) and not what:
            return no("It's a mixture of experts: many small networks, of which only a few work on each word. The panel can't convert this kind yet, on any computer: more memory wouldn't help.")
        return no((f"This model {what}. " if what else "") + f"Converting works for {ways()} models so far" + (f"; this one is of the kind “{kind}”." if kind and not what else "."))
    made_for = next((str(a) for a in config.get("architectures") or [] if isinstance(a, str)), "")
    if made_for and not made_for.endswith(("ForCausalLM", "ForConditionalGeneration")):
        return no(f"It's built on {FAMILIES[key]['name']}, but for another task ({made_for}).")
    if not st:
        if any(f["name"].endswith((".bin", ".pt", ".pth", ".ckpt")) for f in m["files"]):
            return no("Its files are in an old format that can run programs when it's opened. Only the safe format (safetensors) is accepted.", original)
        return no("There are no model files in this repository.")
    fam = FAMILIES[key]
    out = {"ok": True, "family": key, "family_name": fam["name"], "kind": fam["kind"], "notes": []}
    got = whisper(fam, config, out, generation, m) if key == "whisper" else {"qwen3_5": qwen3_5, "gemma4": gemma4, "gemma4_e": gemma4}.get(key, chat)(fam, config, out)
    if not got["ok"]:
        return got
    if out["kind"] != "speech" and (not m.get("template") or re.search(r"[-_]base$", m["repo"], re.I)):
        return no("This is a “base” model: it goes on with a text, but can't hold a conversation. Look for its version for chatting, often called “instruct”, “chat” or “it”.")
    names = {f["name"] for f in m["files"]}
    lacks = [n for n in ("config.json", "tokenizer.json") if n not in names]
    if lacks:
        return no(f"This repository is incomplete: it has no {' and no '.join(lacks)}.")
    if out["kind"] == "sees":
        out["notes"].append(f"It looks at a picture in about {out.pop('looks')} dots, however large it is. For fine print, cut out the part you mean.")
        if isinstance(config.get("audio_config"), dict):
            out["notes"].append("The original can listen, too. The converter leaves that part out: on your Tiiny it reads and sees.")
    if out["kind"] != "speech" and m.get("tools") is not None:
        out["notes"].append("It can't use tools, so agent mode does nothing with it: its makers didn't teach it that." if not m["tools"]
                            else "It can use tools, so agent mode works with it." if out["params"] >= SMALL
                            else "It can use tools, but a model this small gets them wrong now and then: it misses when to use one, or uses one for nothing. For agent mode, take a larger one.")
    out["download"], out["weights"] = (sum(f["size"] or 0 for f in x) for x in (hub.wanted(m), st))
    out["tried"] = "size" if out["size_key"] in TRIED else "family"
    if out["npu"][max(out["bits"])]["mb"] > npu_mb and out["npu"][min(out["bits"])]["mb"] > npu_mb:
        need = out["npu"][min(out["bits"])]["mb"]
        return no(f"It's too large for your Tiiny: it would take {need / 1024:.0f} GB of the {npu_mb / 1024:.0f} GB for models.")
    if out["npu"][out["best_bits"]]["mb"] > npu_mb:
        out["best_bits"] = min(out["bits"])
    return out


def size_of(fam: dict, layers: int, hidden: int):
    """What the converter calls this size; or the reason why there's none."""
    size = fam["sizes"].get(layers)
    if isinstance(size, dict):
        size = size.get(hidden) or size[0]
    if size:
        return size, None
    known = sorted(fam["sizes"])
    return None, no(f"The converter knows {fam['name']} models with {', '.join(map(str, known[:-1]))} or {known[-1]} layers; this one has {layers}.")


def differs(fam: dict, odd: list) -> dict:
    return no(f"It looks like a {fam['name']} model, but is built differently: {', '.join(odd)}. The converter can't do that.")


def many_experts(config: dict) -> bool:
    """Whether it's a mixture of experts, like the “35B-A3B” models: its settings say how many there are."""
    t = config.get("text_config") if isinstance(config.get("text_config"), dict) else config
    return any(_int(t, k) > 1 for k in ("num_experts", "num_local_experts", "n_routed_experts", "moe_num_experts"))


def laid_out(out: dict, size: str, width: int, numbers: float, memory: float, embed: int, **more) -> dict:
    """What a language model takes on the Tiiny, for each quality. `eyes`: numbers of the part that sees, always at 8 bits;
    `memory`: bytes for what was read; `embed`: bytes of the word lists that stay outside the NPU; `room`: bytes to work in, where it's much;
    `longest`: numbers of the longest list, the one that turns into words at the end (it's in memory as a whole a few times)."""
    eyes, room = more.pop("eyes", 0), more.pop("room", 0)
    best = 8 if numbers < 15e9 else 4   # with 4 bits an 8B model was eight times as far from the original as with 8, and lost its thread while thinking
    out.update(type=size, size_key=f"{size}:{width}", bits=[8, 4], best_bits=best, numbers=numbers + eyes, embed=embed, npu={}, package={}, **more)
    for b in out["bits"]:
        w = _packed(numbers, b, eyes) + _packed(eyes, 8, eyes)
        mb = math.ceil((w + memory + room) / 1048576) + (170 if eyes else 40)   # and what else it takes, as measured
        out["npu"][b] = {"mb": mb, "pct": share(mb)}
        out["package"][b] = int((w + embed) * 0.94 + IMAGE_BYTES[out["kind"]])
    return out


def _packed(params: float, bits: int, sees=False) -> float:
    """Bytes of numbers once the converter has packed them: 64 neighbours share a scale of two bytes, and rows are filled up.
    Models that see have parts which take more. Measured: within 1 MB for a 0.6B, a 1B and an 8B, within 10 MB for those that see."""
    return params * (bits / 8 * 1.052 + 0.026 if sees else bits / 8 + 0.049)


def chat(fam: dict, c: dict, out: dict) -> dict:
    """A language model: the checks the converter makes itself, but before the download."""
    t = c.get("text_config") if isinstance(c.get("text_config"), dict) else c
    layers, hidden, inner = _int(t, "num_hidden_layers"), _int(t, "hidden_size"), _int(t, "intermediate_size")
    heads, vocab = _int(t, "num_attention_heads"), _int(t, "vocab_size")
    kv = _int(t, "num_key_value_heads", default=heads)
    each = _int(t, "head_dim") or (hidden // heads if heads else 0)
    if not all((layers, hidden, inner, heads, vocab, kv, each)):
        return no("Its settings file doesn't say how it's built.")
    size, wrong = size_of(fam, layers, hidden)
    if wrong:
        return wrong
    odd = []
    if (t.get("hidden_act") or "silu") != "silu":
        odd.append("another activation")
    if t.get("attention_bias") or t.get("mlp_bias"):
        odd.append("extra bias numbers")
    if t.get("use_sliding_window"):
        odd.append("a sliding window")
    rope = t.get("rope_parameters") or t.get("rope_scaling")
    if isinstance(rope, dict) and "dynamic" in str(rope.get("rope_type") or rope.get("type") or ""):
        odd.append("a changing position table")
    if hidden % 64 or inner % 64 or (heads * each) % 64 or (kv * each) % 32 or heads % kv:
        odd.append(f"unusual sizes (width {hidden}, {heads} heads)")
    if odd:
        return differs(fam, odd)
    rows = -(-vocab // 32) * 32   # the converter wants a multiple of 32 words: package.py fills the lists up, and the program never picks one of those
    tied = bool(t.get("tie_word_embeddings", c.get("tie_word_embeddings", False)))
    layer = hidden * heads * each * 2 + hidden * kv * each * 2 + 3 * hidden * inner
    numbers = layers * layer + rows * hidden   # the layers, and the list of words at the end
    memory = 2 * layers * kv * each * CONTEXT   # one byte for each number it keeps of what was read
    return laid_out(out, size, hidden, numbers, memory, vocab * hidden * 2, params=numbers + (0 if tied else vocab * hidden), layers=layers,
                    context=min(CONTEXT, _int(t, "max_position_embeddings", default=CONTEXT) or CONTEXT), vocab=vocab, longest=rows * hidden, fill=rows if rows != vocab else 0)


def qwen3_5(fam: dict, c: dict, out: dict) -> dict:
    """Three of four layers keep a small state instead of everything that was read, so these take little of the Tiiny's memory."""
    t, v = c.get("text_config"), c.get("vision_config")
    if not isinstance(t, dict) or not isinstance(v, dict):
        return no(ONLY_TEXT)
    layers, hidden, inner, vocab = (_int(t, k) for k in ("num_hidden_layers", "hidden_size", "intermediate_size", "vocab_size"))
    heads, kv, each = (_int(t, k) for k in ("num_attention_heads", "num_key_value_heads", "head_dim"))
    keys, values = (_int(t, f"linear_num_{k}_heads") * _int(t, f"linear_{k}_head_dim") for k in ("key", "value"))
    if not all((layers, hidden, inner, vocab, heads, kv, each, keys, values)):
        return no("Its settings file doesn't say how it's built.")
    size, wrong = size_of(fam, layers, hidden)
    if wrong:
        return wrong
    rope, odd = t.get("rope_parameters") or t.get("rope_scaling") or {}, []
    if t.get("layer_types") != ["full_attention" if i % 4 == 3 else "linear_attention" for i in range(layers)]:
        odd.append("another order of layers")
    if (t.get("hidden_act") or "silu") != "silu" or _int(t, "linear_conv_kernel_dim", default=4) != 4:
        odd.append("other calculations inside")
    if int(each * float(rope.get("partial_rotary_factor") or 1)) != 64 or list(rope.get("mrope_section") or [11, 11, 10]) != [11, 11, 10]:
        odd.append("another position table")
    if hidden % 64 or values % 64 or vocab % 32 or _int(v, "out_hidden_size") != hidden or _int(v, "temporal_patch_size", default=2) != 2:
        odd.append(f"unusual sizes (width {hidden}, {vocab} words)")
    if odd:
        return differs(fam, odd)
    full = layers // 4
    numbers = full * hidden * each * (3 * heads + 2 * kv) + (layers - full) * hidden * (2 * keys + 3 * values) + layers * 3 * hidden * inner + vocab * hidden
    wide, merged = _int(v, "hidden_size"), _int(v, "hidden_size") * _int(v, "spatial_merge_size", default=2) ** 2
    eyes = _int(v, "depth") * wide * (4 * wide + 2 * _int(v, "intermediate_size")) + merged * (merged + hidden)
    memory = 2 * full * kv * each * CONTEXT + (layers - full) * 4 * (4 * (2 * keys + values) + values * _int(t, "linear_key_head_dim"))
    return laid_out(out, size, hidden, numbers, memory, vocab * hidden * 2, eyes=eyes, looks="768 × 768", params=numbers + eyes + (0 if t.get("tie_word_embeddings", c.get("tie_word_embeddings")) else vocab * hidden),
                    layers=layers, context=min(CONTEXT, _int(t, "max_position_embeddings", default=CONTEXT)), vocab=vocab, longest=vocab * hidden, fill=0)


def gemma4(fam: dict, c: dict, out: dict) -> dict:
    """Most layers look at the latest tokens only, but the converter keeps room for all of them there too, two bytes for each
    number: the larger ones take much of the Tiiny's memory for that."""
    t, v = c.get("text_config"), c.get("vision_config")
    if not isinstance(t, dict) or not isinstance(v, dict):
        return no(ONLY_TEXT)
    layers, hidden, inner, vocab, heads, kv, each = (_int(t, k) for k in ("num_hidden_layers", "hidden_size", "intermediate_size", "vocab_size", "num_attention_heads", "num_key_value_heads", "head_dim"))
    kinds = t.get("layer_types")
    if not all((layers, hidden, inner, vocab, heads, kv, each)) or not isinstance(kinds, list) or len(kinds) != layers:
        return no("Its settings file doesn't say how it's built.")
    size, wrong = size_of(fam, layers, hidden)
    if wrong:
        return wrong
    shared, second, odd = _int(t, "num_kv_shared_layers"), _int(t, "hidden_size_per_layer_input"), []
    if bool(second) != (fam is FAMILIES["gemma4_e"]) or bool(shared) != bool(second) or vocab % 32 or hidden % 64 or inner % 64 or _int(t, "vocab_size_per_layer_input", default=vocab) != vocab:
        odd.append(f"unusual sizes (width {hidden}, {vocab} words)")
    if (t.get("hidden_activation") or "gelu_pytorch_tanh") != "gelu_pytorch_tanh" or t.get("attention_bias") or t.get("use_bidirectional_attention") == "all" or t.get("per_layer_config"):
        odd.append("other calculations inside")
    if _int(v, "head_dim", default=64) not in (64, 72):
        odd.append("another part for pictures")
    if odd:
        return differs(fam, odd)
    same = bool(t.get("attention_k_eq_v"))   # in the layers that look at everything, one set of numbers for two
    wide_each, wide_kv = _int(t, "global_head_dim", default=512), _int(t, "num_global_key_value_heads") if same else 0
    numbers, memory, last = vocab * hidden, 0, {k: max((i for i, x in enumerate(kinds[:layers - shared]) if x == k), default=-1) for k in set(kinds)}
    for i, x in enumerate(kinds):
        wide, full = i >= layers - shared, x == "full_attention"
        h, k = (wide_each, wide_kv or kv) if full else (each, kv)
        numbers += hidden * h * (2 * heads + (0 if wide else k if same and full else 2 * k)) + 3 * hidden * inner * (2 if wide and t.get("use_double_wide_mlp") else 1) + 2 * hidden * second
        if not wide:
            memory += 2 * k * h * CONTEXT * (1 if full and not (second and last[x] == i) else 2)
    many, few = _int(t, "num_experts"), _int(t, "moe_intermediate_size", "expert_intermediate_size")
    numbers += layers * many * few * 3 * hidden
    room = 4 * CONTEXT * (each + wide_each)   # the places' own numbers, for both kinds of layers
    if second:   # these compare each word with all places at once (measured: 813 MB for E2B); the larger ones do it piece by piece
        room += 2 * CONTEXT * (4 * wide_each * kv + 257 * (2 * heads + 1.4)) + 4 * hidden * second * layers
    eyes, w = _int(v, "num_hidden_layers") * _int(v, "hidden_size") * (4 * _int(v, "hidden_size") + 3 * _int(v, "intermediate_size")) + 6912 * hidden, vocab * layers * second
    return laid_out(out, size, hidden, numbers, memory, (vocab * hidden + w) * 2, eyes=eyes, room=room, looks="570 × 570", params=numbers + eyes + w, layers=layers,
                    context=min(CONTEXT, _int(t, "max_position_embeddings", default=CONTEXT)), vocab=vocab, longest=vocab * hidden, fill=0)


def whisper(fam: dict, c: dict, out: dict, g: dict, m: dict) -> dict:
    width, ears, words = _int(c, "d_model"), _int(c, "encoder_layers"), _int(c, "decoder_layers")
    heads, vocab, mel = _int(c, "encoder_attention_heads"), _int(c, "vocab_size"), _int(c, "num_mel_bins", default=80)
    if not all((width, ears, words, heads, vocab)):
        return no("Its settings file doesn't say how it's built.")
    if _int(c, "max_source_positions", default=1500) != 1500 or (c.get("activation_function") or "gelu") != "gelu" or width % 64 or width // heads != 64 or mel not in (80, 128):
        return no("It looks like a Whisper model, but is built differently from the ones the converter knows.")
    if vocab == 51864 or (g or {}).get("is_multilingual") is False:
        return no("This is the version for English only, which the converter doesn't take. The one for all languages works, and understands English as well.",
                  {"repo": m["repo"][:-3], "why": "for all languages"} if m["repo"].endswith(".en") else None)
    lacks = [k for k in ("no_timestamps_token_id", "task_to_id", "lang_to_id", "begin_suppress_tokens", "suppress_tokens", "is_multilingual") if k not in (g or {})]
    if g is not None and lacks:
        return no(f"Its settings (generation_config.json) are incomplete: {', '.join(lacks[:3])} missing. The converter needs them.")
    inner = _int(c, "encoder_ffn_dim", default=4 * width)
    numbers = ears * (4 * width * width + 2 * width * inner) + words * (8 * width * width + 2 * width * inner) + vocab * width
    keep = 2 * words * width * (1536 + 512) * 2
    out.update(type="whisper_large_v3_turbo", size_key=f"whisper:{width}", params=numbers, layers=ears + words, bits=[8], best_bits=8, numbers=numbers, embed=vocab * width * 2,
               server=SPEECH.get(m["repo"]) or {"languages": spoken(m["languages"])})
    w = _packed(numbers, 8)
    mb = math.ceil((w + keep) / 1048576 + 20 + width * width / 6500)   # and what else it takes: as measured with a tiny, a small and a large one
    out["npu"] = {8: {"mb": mb, "pct": share(mb)}}
    out["package"] = {8: int((w + out["embed"]) * 0.94 + IMAGE_BYTES["speech"])}
    return out


def spoken(languages: list) -> list:
    """The languages a speech model was made for, by its own page; [] (all of them) unless that names just a few."""
    out = []
    for x in languages:
        x = {"nb": "no", "nob": "no", "nor": "no", "nno": "nn", "jv": "jw", "iw": "he"}.get(x.lower(), x.lower().split("-")[0])
        if re.fullmatch(r"[a-z]{2,3}", x) and x not in out:
            out.append(x)
    return out if len(out) <= 8 else []


def seconds(j: dict, bits: int, at_once: int = 4) -> int:
    """How long converting takes on the computer it was measured on (16 threads), with so many parts at the same time."""
    each = 10 if j["family"] == "gemma4_e" else 0.6   # nearly every layer of a Gemma E is built differently; the others repeat a few
    translating = 120 if j["kind"] == "speech" else 85 + each * j["layers"] + (50 if j["kind"] == "sees" else 0)
    return round(translating * {1: 2.0, 2: 1.25, 3: 1.1}.get(at_once, 1.0) + _work(j, bits) / 85e6)


def _work(j: dict, bits: int) -> float:
    """Bytes of the converter's work files: it writes the numbers out once in 16 bits, and packed twice."""
    return 2 * j["numbers"] + 2 * _packed(j["numbers"], bits) + j["embed"]


def short(params: float) -> str:
    """8030261248 -> "8B"; 241734912 -> "0.2B"."""
    n = params / 1e9
    return f"{n:.0f}B" if n >= 9.95 else f"{n:.1f}B".replace(".0B", "B") if n >= 0.95 else f"{n:.1f}B" if n >= 0.15 else f"{params / 1e6:.0f}M"


def share(mb: float) -> int:
    """The percentage of the Tiiny's memory to list a model with: rounded up, since the listed shares are what the Tiiny goes by."""
    return max(1, math.ceil(mb * 1.02 / NPU_MB * 100))


def needs(j: dict, bits: int) -> dict:
    """What converting takes on this computer, in bytes: disk, memory for one part at a time, and more memory for each further
    part at the same time. Measured with lean.py, then rounded up."""
    if j["kind"] == "speech":
        memory, more = max(1.9e9, 0.5e9 + 2 * j["numbers"]), 0.6e9
    else:
        memory, more = 1.4e9 + 5 * j["longest"] + (0.6e9 if j["kind"] == "sees" else 0), 0.5e9 + j["longest"]
    changed = (2 * j["embed"] if j.get("fill") else 0) + (0.2 * j["numbers"] if j["kind"] == "chat" else 0)   # what "fill" and "even" write anew
    return {"disk": int(j["download"] + changed + 1.15 * _work(j, bits) + 1.2e9), "memory": int(memory), "more": int(more)}
