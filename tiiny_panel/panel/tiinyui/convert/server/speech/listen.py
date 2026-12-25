"""From sound to written words: windows of at most 30 seconds, the language, Whisper's own rules for choosing words, and what to do
when it gets stuck, can't make sense of what it hears, or nobody speaks."""
import zlib

import numpy as np

NAMES = dict(p.split(":") for p in (
    "en:english zh:chinese de:german es:spanish ru:russian ko:korean fr:french ja:japanese pt:portuguese tr:turkish pl:polish ca:catalan nl:dutch ar:arabic "
    "sv:swedish it:italian id:indonesian hi:hindi fi:finnish vi:vietnamese he:hebrew uk:ukrainian el:greek ms:malay cs:czech ro:romanian da:danish hu:hungarian "
    "ta:tamil no:norwegian th:thai ur:urdu hr:croatian bg:bulgarian lt:lithuanian la:latin mi:maori ml:malayalam cy:welsh sk:slovak te:telugu fa:persian "
    "lv:latvian bn:bengali sr:serbian az:azerbaijani sl:slovenian kn:kannada et:estonian mk:macedonian br:breton eu:basque is:icelandic hy:armenian ne:nepali "
    "mn:mongolian bs:bosnian kk:kazakh sq:albanian sw:swahili gl:galician mr:marathi pa:punjabi si:sinhala km:khmer sn:shona yo:yoruba so:somali af:afrikaans "
    "oc:occitan ka:georgian be:belarusian tg:tajik sd:sindhi gu:gujarati am:amharic yi:yiddish lo:lao uz:uzbek fo:faroese ht:haitian ps:pashto tk:turkmen "
    "nn:nynorsk mt:maltese sa:sanskrit lb:luxembourgish my:burmese bo:tibetan tl:tagalog mg:malagasy as:assamese tt:tatar haw:hawaiian ln:lingala ha:hausa "
    "ba:bashkir jw:javanese su:sundanese yue:cantonese").split())
CODES = {**{n: c for c, n in NAMES.items()}, "nb": "no", "nob": "no", "nor": "no", "bokmål": "no", "bokmal": "no", "norsk": "no", "nno": "nn", "eng": "en", "engelsk": "en",
         "swe": "sv", "dan": "da", "deu": "de", "ger": "de", "fra": "fr", "fre": "fr", "spa": "es", "jv": "jw", "iw": "he"}
RATE = 16000


class Refused(Exception):
    """The request can't be answered as it is."""


def chances(scores):
    x = scores - scores.max()
    x -= np.log(np.exp(x).sum())
    return x   # logarithms


def repeats(text):
    """How much shorter a text gets when repetition is squeezed out. Ordinary writing: below 2."""
    b = text.encode()
    return len(b) / len(zlib.compress(b)) if b else 0.0


def loud(sound):
    """Is there anything to hear at all (louder than -66 dB somewhere)?"""
    x = sound[:len(sound) // 800 * 800].reshape(-1, 800) if len(sound) >= 800 else sound[None]
    return x.size > 0 and float(np.square(x).mean(axis=1).max()) >= 2.5e-7


class Listener:
    def __init__(self, engine, picture, tokenizer, about):
        c = engine.config
        self.engine, self.picture, self.tokenizer = engine, picture, tokenizer
        self.start, self.end = int(c["decoder_start_token_id"]), int(c["eos_token_id"])
        self.plain, self.stamps = int(c["no_timestamps_token_id"]), int(c["timestamp_begin_token_id"])
        self.silence = tokenizer.token_to_id("<|nospeech|>") or tokenizer.token_to_id("<|nocaptions|>") or self.plain - 1
        self.tasks = {k: int(v) for k, v in c["task_to_id"].items()}
        self.languages = {k.strip("<|>"): int(v) for k, v in (c.get("lang_to_id") or {}).items()}
        self.never = np.array(sorted(set(c.get("suppress_tokens") or []) - {-1}), np.int64)
        self.not_first = np.array(c.get("begin_suppress_tokens") or [], np.int64)
        expected = [x for x in about.get("languages") or [] if x in self.languages]
        self.expected = expected or list(self.languages)   # the languages to choose from when nobody says which one it is
        # Below this (the average logarithm of the chosen words' chances) it may be guessing. How far apart speech and noise are
        # differs from model to model, so the package can say it; -1 is what the original program uses.
        self.unsure = float(about.get("unsure", -1.0))
        self.read = self.written = 0
        self.guess, self.notes = {}, []

    def language(self, asked):
        """A language code this model knows; None = listen for it."""
        a = (asked or "").strip().lower()
        if a in ("", "auto", "detect", "und"):
            return None
        for x in (a, a.replace("_", "-").split("-")[0]):
            x = CODES.get(x, x)
            if x in self.languages:
                return x
        raise Refused(f"The model doesn't know the language “{asked}”. Use a code such as {', '.join(self.expected[:3])}, or leave it out.")

    # -- one window --------------------------------------------------------------------------------------------------------

    def rules(self, s, tokens):
        if len(self.never):
            s[self.never] = -np.inf
        if not tokens and len(self.not_first):
            s[self.not_first] = -np.inf
        s[self.stamps:] = -np.inf   # no times

    def write(self, lead, gone):
        """Write down what was heard in this window, always the likeliest word; None when nobody waits for it any more."""
        s, past, tokens, total, stuck = self.engine.read(lead, 1), 1 + len(lead), [], 0.0, False
        self.read += len(lead)
        while True:
            self.rules(s, tokens)
            p = chances(s)
            t = int(p.argmax())
            total += float(p[t])
            self.written += 1
            if t == self.end:
                break
            tokens.append(t)
            if past >= self.engine.room or (len(tokens) >= 96 and len(tokens) % 32 == 0 and repeats(self.text(tokens)) > 3):
                stuck = True
                break
            if gone():
                return None
            s = self.engine.write(t, past)
            past += 1
        text = self.text(tokens)
        return {"text": text, "tokens": len(tokens), "sure": total / (len(tokens) + 1), "stuck": stuck or repeats(text) > 2.4}

    def text(self, tokens):
        return self.tokenizer.decode([t for t in tokens if t < self.end], skip_special_tokens=True)

    def window(self, sound, at, language, task, gone):
        """What was said in these at most 30 seconds, which begin at sample `at`: a list of parts, or None when nobody waits any more."""
        self.engine.hear(self.picture(sound))
        p = np.exp(chances(self.engine.read([self.start], 0)))
        self.read += 1
        quiet = float(p[self.silence])
        self.guess = {x: round(float(p[self.languages[x]]), 4) for x in self.expected[:4]}   # for the log
        spoken = language or max(self.expected, key=lambda x: p[self.languages[x]])
        r = self.write([self.languages[spoken], self.tasks[task], self.plain], gone)
        if r is None:
            return None
        # Speech is written with certainty and comes at some speed; for noise it guesses a few words.
        guessing = r["sure"] < 1.5 * self.unsure or (r["sure"] < self.unsure and r["tokens"] < 2 * len(sound) / RATE)
        self.notes.append((round(r["sure"], 2), round(quiet, 2), r["tokens"], round(len(sound) / RATE, 1)))   # for the log
        if (r["stuck"] or guessing) and not (guessing and quiet > 0.6) and len(sound) >= 8 * RATE:
            # Too much at once, or no speech at all: listen to each half by itself.
            cut, out = self.quietest(sound, len(sound) * 7 // 20, len(sound) * 13 // 20), []
            for piece, start in ((sound[:cut], at), (sound[cut:], at + cut)):
                parts = self.window(piece, start, language, task, gone) if loud(piece) else []
                if parts is None:
                    return None
                out += parts
            return out
        text = r["text"].strip()
        # Nobody spoke: it guesses, writes nothing but dots, or goes round in circles (nobody says 15 tokens a second).
        if guessing or not any(x.isalnum() for x in text) or r["tokens"] > 5 + 15 * len(sound) / RATE:
            return []
        return [{"start": round(at / RATE, 2), "end": round((at + len(sound)) / RATE, 2), "text": text, "sure": round(r["sure"], 3), "quiet": round(quiet, 3), "language": spoken}]

    # -- a whole recording ---------------------------------------------------------------------------------------------------

    def quietest(self, sound, low, high):
        """The middle of the quietest third of a second between these two samples: a good place to cut."""
        step = RATE // 50
        x = sound[low:high]
        e = np.square(x[:len(x) // step * step].reshape(-1, step)).mean(axis=1)
        e = np.convolve(e, np.ones(15) / 15, "same")[7:-7]
        return low + (int(e.argmin()) + 7) * step + step // 2

    def transcribe(self, sound, language=None, task="transcribe", gone=lambda: False):
        """The whole recording, cut where it is quiet."""
        self.read = self.written = 0
        self.engine.spent.update(dict.fromkeys(self.engine.spent, 0.0))
        self.notes = []
        size, at, out = self.picture.samples, 0, []
        while at < len(sound) - RATE // 20:
            if gone():
                return None
            end = len(sound) if len(sound) - at <= size else self.quietest(sound, at + size * 3 // 5, at + size * 29 // 30)
            if loud(sound[at:end]):
                parts = self.window(sound[at:end], at, language, task, gone)
                if parts is None:
                    return None
                out += parts
            at = end
        spoken = [s["language"] for s in out]
        return {"text": " ".join(s["text"] for s in out), "segments": out, "language": max(set(spoken), key=spoken.count) if spoken else language,
                "usage": {"prompt_tokens": self.read, "completion_tokens": self.written, "total_tokens": self.read + self.written}}
