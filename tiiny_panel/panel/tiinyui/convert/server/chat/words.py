"""Text to tokens and back: the model's own chat template, answers piece by piece, thinking told apart from the answer."""
import datetime, json, os

import jinja2
import jinja2.ext
import jinja2.nodes
import jinja2.sandbox
from tokenizers import Tokenizer

import calls


class Refused(Exception):
    """The request can't be answered as it is."""


class Marked(jinja2.ext.Extension):
    """{% generation %} ... {% endgeneration %}: some templates mark what the model itself says with it, for training. The text stays as it is."""
    tags = {"generation"}

    def parse(self, parser):
        line = next(parser.stream).lineno
        body = parser.parse_statements(["name:endgeneration"], drop_needle=True)
        return jinja2.nodes.CallBlock(self.call_method("_same"), [], [], body).set_lineno(line)

    def _same(self, caller):
        return caller()


class Words:
    def __init__(self, folder):
        load = lambda name: json.load(open(os.path.join(folder, name), encoding="utf-8")) if os.path.exists(os.path.join(folder, name)) else {}   # noqa: E731
        self.tokenizer = Tokenizer.from_file(os.path.join(folder, "tokenizer.json"))
        config = self.config = load("tokenizer_config.json")
        self.defaults = {k: v for k, v in load("generation_config.json").items() if v is not None}   # some files say null
        source = config.get("chat_template") or load("chat_template.json").get("chat_template")
        tooled = None
        if isinstance(source, list):   # several, by name: one of them may be for conversations with tools
            named = {t.get("name"): t["template"] for t in source}
            source, tooled = named.get("default") or source[0]["template"], named.get("tool_use")
        if os.path.exists(os.path.join(folder, "chat_template.jinja")):
            tooled, source = None, open(os.path.join(folder, "chat_template.jinja"), encoding="utf-8").read()
        env = jinja2.sandbox.ImmutableSandboxedEnvironment(trim_blocks=True, lstrip_blocks=True, extensions=[jinja2.ext.loopcontrols, Marked])
        env.filters["tojson"] = lambda v, ensure_ascii=False, indent=None, separators=None, sort_keys=False: json.dumps(v, ensure_ascii=ensure_ascii, indent=indent, separators=separators, sort_keys=sort_keys)
        env.globals["raise_exception"] = self._refuse
        env.globals["strftime_now"] = lambda form: datetime.datetime.now().strftime(form)
        self.template, self.source = env.from_string(source) if source else None, source or ""
        self.tooled = env.from_string(tooled) if tooled else self.template
        self.begins = calls.ways(tooled or self.source)   # how it asks for a tool
        name = lambda t: t.get("content") if isinstance(t, dict) else t   # noqa: E731
        self.special = {k: name(config[k]) for k in ("bos_token", "eos_token", "pad_token", "unk_token") if config.get(k)}
        ends = self.defaults.get("eos_token_id")
        ends = [*ends] if isinstance(ends, list) else [ends]
        if self.special.get("eos_token"):
            ends.append(self.tokenizer.token_to_id(self.special["eos_token"]))
        self.ends = {e for e in ends if e is not None}
        self.signs = {i for i, t in self.tokenizer.get_added_tokens_decoder().items() if t.special}   # what keeps the turns of a conversation apart
        for opens, closes, called in (("<think>", "</think>", ""), ("[THINK]", "[/THINK]", ""), ("<|channel>", "<channel|>", "thought\n")):
            self.think, self.answer = (self.tokenizer.token_to_id(t) for t in (opens, closes))
            if self.think is not None and self.answer is not None:
                self.mark, self.called = opens, called   # Gemma gives its thoughts a heading
                break
        else:
            self.think = self.answer = self.mark = self.called = None

    @staticmethod
    def _refuse(message):
        raise Refused(message)

    def prompt(self, messages, tools=None, **more):
        """The tokens of a conversation, ready for the answer."""
        if not self.template:
            raise Refused("This model has no chat template. Use /v1/completions.")
        try:
            text = (self.tooled if tools else self.template).render(messages=messages, tools=tools or None, add_generation_prompt=True, **{**self.special, **more})
        except jinja2.TemplateError as e:
            raise Refused(f"The model's chat template can't take these messages: {e}")
        return self.tokens(text)

    def tokens(self, text):
        return self.tokenizer.encode(text, add_special_tokens=False).ids

    def thinking(self, ids):
        """Does this prompt end inside a thought? (Some templates open it themselves.)"""
        for t in reversed(ids[-8:]):
            if t in (self.think, self.answer) and t is not None:
                return t == self.think
            if t in self.signs or t in self.ends:   # what comes before belongs to the question
                break
        return False

    def named(self, token, p):
        """One token of an answer the way OpenAI describes it; `p`: the logarithm of how likely it was."""
        text = self.tokenizer.decode([token], skip_special_tokens=False)
        return {"id": token, "token": text, "logprob": round(max(p, -9999.0), 4), "bytes": None if "\ufffd" in text else list(text.encode())}

    def about_thinking(self):
        """Does the model think before it answers, can that be switched off, and is it on when nobody says?"""
        if not self.mark or not (self.mark in self.source or "enable_thinking" in self.source):
            return {"supported": False}
        on, off, plain = (self.prompt([{"role": "user", "content": "Hi"}], **k) for k in ({"enable_thinking": True}, {"enable_thinking": False}, {}))
        return {"supported": True, "toggleable": on != off, "enabled_by_default": on == plain if on != off else True}


class Voice:
    """Tokens in, text out: only whole characters, and nothing that might still become a stop word or a call for one of the tools."""

    def __init__(self, words, thinking, stops, tools=None):
        self.w, self.thinking, self.stops, self.tools = words, thinking, [s for s in stops if s], tools
        self.begins = words.begins if tools else ()
        self.alone, self.asks, self.calls = "" in self.begins, None, []   # asks: what it wrote since a call began
        self.ids, self.a, self.b = [], 0, 0
        self.held, self.begun, self.said, self.stopped, self.heading = "", False, False, False, ""

    def _text(self, last=False):
        d = lambda ids: self.w.tokenizer.decode(ids, skip_special_tokens=not self.tools)   # noqa: E731
        before, now = d(self.ids[self.a:self.b]), d(self.ids[self.a:])
        if len(now) <= len(before) or (now.endswith("\ufffd") and not last):
            return ""
        self.a, self.b = self.b, len(self.ids)
        return now[len(before):]

    def _out(self, text, last=False):
        if self.heading and self.thinking:
            n = min(len(text), len(self.heading))
            text, self.heading = (text[n:], self.heading[n:]) if text[:n] == self.heading[:n] else (text, "")
        if not self.begun:
            text = text.lstrip("\n")
            if text[:1] == " " and text[1:2] != " ":      # small models like to begin with " Yes"; an indented line of code stays
                text = text[1:]
            self.begun = bool(text)
        if self.thinking:
            return [("reasoning_content", text)] if text else []
        if self.asks is not None:
            return self._ask(text)
        text, self.held = self.held + text, ""
        if self.alone and not self.said and text[:1] == "{":
            return self._ask(text)
        marks = [*self.stops, *filter(None, self.begins)]
        found = min(((text.find(s), n) for n, s in enumerate(marks) if s in text), default=None)
        if found:
            text, rest = text[:found[0]], text[found[0]:]
            if found[1] < len(self.stops):
                self.stopped = True
            else:
                self._ask(rest)
        elif marks and not last:
            for n in range(min(len(text), max(map(len, marks)) - 1), 0, -1):
                if any(s.startswith(text[-n:]) for s in marks):
                    text, self.held = text[:-n], text[-n:]
                    break
        self.said = self.said or bool(text)
        return [("content", text)] if text else []

    def _ask(self, text):
        """More of a call. Whatever comes after it, other than another one, is made up: the tool's answer has to come first."""
        self.asks = (self.asks or "") + text
        self.calls, rest = calls.read(self.asks, self.tools, self.alone)
        rest = rest.strip()
        going = any(b.startswith(rest) or rest.startswith(b) for b in self.begins) or any(e.startswith(rest) for e in calls.ENDS)   # these may come in several pieces
        self.stopped = bool(self.calls and rest) and (self.alone or not going)
        return []

    def turns(self, token):
        """Does a thought begin or end here? In the middle of an answer, and in a call for a tool, <think> is a word like any other.
        (Gemma does think again after its first words.)"""
        return token is not None and token in (self.w.think, self.w.answer) and self.asks is None and (self.thinking or not self.said or bool(self.w.called))

    def add(self, token):
        """What this token adds: a list of (which part, text)."""
        if self.turns(token):
            out = self._out(self._text(last=True), last=self.thinking)
            self.thinking, self.begun, self.ids, self.a, self.b, self.heading = token == self.w.think, False, [], 0, 0, self.w.called
            return out
        self.ids.append(token)
        return self._out(self._text())

    def end(self):
        out = [] if self.stopped else self._out(self._text(last=True), last=True)
        if self.asks and not self.calls:   # it only looked like a call
            out.append(("content", self.asks))
        return out
