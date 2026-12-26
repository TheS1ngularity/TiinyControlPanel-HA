"""Tools: what a model writes when it wants to use one, read and handed on the way OpenAI's answers describe it.
Every family writes it in its own way; its chat template shows which:

  Qwen3, Hermes    <tool_call>{"name": "look", "arguments": {"where": "up"}}</tool_call>
  Qwen3.5          <tool_call><function=look><parameter=where>up</parameter></function></tool_call>
  MiniCPM5         <function name="look"><param name="where">up</param></function>
  Ministral 3      [TOOL_CALLS]look[ARGS]{"where": "up"}
  Gemma 4          <|tool_call>call:look{where:<|"|>up<|"|>}<tool_call|>
  Llama 3          {"name": "look", "parameters": {"where": "up"}}, and nothing else"""
import ast, json, math, re

BEGINS = ("<|tool_call>", "[TOOL_CALLS]", "<tool_call>", "<function name=")
ALONE = ("<|python_tag|>", "")   # Llama: the whole answer is the call
ENDS = ("</tool_call>", "<tool_call|>")
LEAD, TAIL = re.compile(r"\s*(?:<\|tool_call>|\[TOOL_CALLS\]|<tool_call>|<\|python_tag\|>)?\s*"), re.compile(r"\s*(?:" + "|".join(map(re.escape, ENDS)) + ")")
QWEN = re.compile(r"<function=([^>\n]+)>"), re.compile(r"\s*<parameter=([^>\n]+)>\n?(.*?)\n?</parameter>(?=\s*(?:<parameter=|</function>))", re.S)
MINI = re.compile(r'<function name="([^"\n]+)">'), re.compile(r'\s*<param name="([^"\n]+)">(<!\[CDATA\[.*?\]\]>|.*?)</param>(?=\s*(?:<param name=|</function>))', re.S)
ARGS, WORD, SPACE, QUOTE = re.compile(r"([\w.:/-]+)\[ARGS\]\s*"), re.compile(r"[^,\]}]*"), re.compile(r"\s*"), '<|"|>'
DECODE = json.JSONDecoder(parse_constant=str, parse_float=lambda s: float(s) if math.isfinite(float(s)) else s, strict=False)   # NaN and 1e999 stay text: JSON can't carry them


def ways(template):
    """How a call can begin in this model's answers. None: it can't use tools, or it writes them in a way nobody here knows."""
    if "tools" not in template:
        return None
    return tuple(b for b in BEGINS if b in template) or (ALONE if '"name": ' in template and '"parameters": ' in template else None)


def offered(body, begins):
    """The tools this answer may ask for, complete. A model that can't use any isn't told of them: it answers in words."""
    tools, choice = body.get("tools"), body.get("tool_choice")
    if not isinstance(tools, list) or choice == "none" or begins is None:
        return None
    only = choice["function"].get("name") if isinstance(choice, dict) and isinstance(choice.get("function"), dict) else None
    good = [t["function"] for t in tools if isinstance(t, dict) and isinstance(t.get("function"), dict) and isinstance(t["function"].get("name"), str)]
    wants = lambda f: f["parameters"] if isinstance(f.get("parameters"), dict) and f["parameters"] else {"type": "object", "properties": {}}   # noqa: E731
    return [{"type": "function", "function": {"description": "", **f, "parameters": wants(f)}} for f in good if only in (None, f["name"])] or None


def typed(text, about):
    """A value written as plain text, as what the tool wants: a number, yes or no, a list."""
    about = about if isinstance(about, dict) else {}
    kinds = {k for a in [about, *(about.get("anyOf") or [])] for k in (a["type"] if isinstance(a.get("type"), list) else [a.get("type")]) if k}
    if not kinds or "string" in kinds:
        return text
    for read in (json.loads, ast.literal_eval):   # some write True and ['milk'], as Python does
        try:
            v = read(text.strip())
            json.dumps(v, allow_nan=False)   # Python knows more than JSON can carry: ..., {1, 2}, b'x'
            return v
        except (TypeError, ValueError, SyntaxError, RecursionError, MemoryError):
            pass
    return text


def gemma(raw, i):
    """What begins at i in Gemma's own notation, and where it ends."""
    i = SPACE.match(raw, i).end()
    if raw.startswith(QUOTE, i):
        end = raw.index(QUOTE, i + len(QUOTE))
        return raw[i + len(QUOTE):end], end + len(QUOTE)
    if raw[i] in "{[":
        out, close, i = ({}, "}", i + 1) if raw[i] == "{" else ([], "]", i + 1)
        while True:
            i = SPACE.match(raw, i).end()
            if raw[i] == close:
                return out, i + 1
            if close == "}":
                k, i = gemma(raw, i) if raw.startswith(QUOTE, i) else (raw[i:raw.index(":", i)].strip(), raw.index(":", i))
                out[k], i = gemma(raw, raw.index(":", i) + 1)
            else:
                v, i = gemma(raw, i)
                out.append(v)
            i = SPACE.match(raw, i).end()
            if raw[i] == ",":
                i += 1
            elif raw[i] != close:   # written wrongly: going on from here would never end
                raise ValueError
    word = WORD.match(raw, i)
    return typed(word[0].strip(), {"type": "number"}), word.end()


def one(raw, i, about, alone):
    """The call that begins at i, as (name, arguments), and where it ends. Whatever isn't a whole call is an error."""
    if raw[i] in "{[":
        got, end = DECODE.raw_decode(raw, i)
        calls = []
        for c in got if isinstance(got, list) else [got]:
            args = c.get("arguments", c.get("parameters")) if isinstance(c, dict) else None
            args = DECODE.decode(args) if isinstance(args, str) and args.strip() else args or {}
            if not isinstance(c, dict) or not isinstance(c.get("name"), str) or not isinstance(args, dict) or alone and c["name"] not in about:
                raise ValueError
            calls.append((c["name"], args))
        return calls, end
    if raw.startswith("call:", i):
        name = raw[i + 5:raw.index("{", i)].strip()
        args, end = gemma(raw, raw.index("{", i))
        return [(name, args)], end
    m = ARGS.match(raw, i)
    if m:
        args, end = DECODE.raw_decode(raw, m.end())
        return [(m[1], args if isinstance(args, dict) else {})], end
    for head, value in (QWEN, MINI):
        m = head.match(raw, i)
        if m:
            name, args, i = m[1].strip(), {}, m.end()
            for v in iter(lambda: value.match(raw, i), None):
                text = v[2][9:-3] if v[2].startswith("<![CDATA[") else v[2]
                args[v[1].strip()], i = typed(text, (about.get(name) or {}).get(v[1].strip())), v.end()
            return [(name, args)], re.compile(r"\s*</function>").match(raw, i).end()
    raise ValueError


def read(raw, tools, alone=False):
    """The calls this text begins with, and what follows them; what isn't finished, or is no call after all, follows them too."""
    about, out, at = {t["function"]["name"]: t["function"]["parameters"].get("properties") or {} for t in tools}, [], 0
    while not (alone and out):
        try:
            got, end = one(raw, LEAD.match(raw, at).end(), about, alone)
        except (ValueError, IndexError, AttributeError, RecursionError):
            break
        out += got
        tail = TAIL.match(raw, end)
        at = tail.end() if tail else end
    return out, raw[at:]
