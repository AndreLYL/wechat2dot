"""Whole-message port of Tencent/openclaw-weixin markdown-filter.ts, ffc7ae1 (MIT).

The native reader freezes a completed reply. Its equivalent upstream invocation
is one feed(text) followed by flush(), as in codecs/markdown.mjs.
"""

import re

_CJK = re.compile(r"[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_TRIGGER = re.compile(r"!\[|[*_\n]")
_HEADING = re.compile(r"#{5,6} ")
_RULE = re.compile(r"(?P<c>[-*_]) *(?P=c) *(?P=c)(?:(?P=c)| )*(?:\n|\Z)")


def filter_markdown(text: str) -> str:
    output = []
    pos = 0
    sol, fenced = True, False
    while pos < len(text):
        if sol:
            if fenced or text.startswith("```", pos):
                if text.startswith("```", pos):
                    fenced = not fenced
                nl = text.find("\n", pos)
                end = len(text) if nl < 0 else nl + 1
                output.append(text[pos:end])
                pos = end
                continue
            rule = _RULE.match(text, pos)
            if rule:
                output.append(rule.group())
                pos = rule.end()
                continue
            heading = _HEADING.match(text, pos)
            if heading:
                pos = heading.end()
            sol = False

        trigger = _TRIGGER.search(text, pos)
        if not trigger:
            output.append(text[pos:])
            break
        output.append(text[pos : trigger.start()])
        pos = trigger.start()
        char = text[pos]
        if char == "\n":
            output.append(char)
            sol = True
            pos += 1
        elif char == "!":
            cb = text.find("]", pos + 2)
            if cb < 0 or cb + 1 >= len(text):
                output.append(text[pos:])
                break
            if text[cb + 1] != "(":
                output.append(text[pos : cb + 1])
                pos = cb + 1
                continue
            end = text.find(")", cb + 2)
            if end < 0:
                output.append(text[pos:])
                break
            pos = end + 1
        else:
            triple = text.startswith(char * 3, pos)
            if not triple and text.startswith(char * 2, pos):
                output.append(char * 2)
                pos += 2
                continue
            if not triple and text[pos + 1 : pos + 2] in ("", " ", "\n"):
                output.append(char)
                pos += 1
                continue
            marker = char * (3 if triple else 1)
            start = pos + len(marker)
            if triple:
                end = text.find(marker, start)
            else:
                # Upstream skips doubled markers inside single-marker italics.
                close = _ITALIC_END[char].match(text, start)
                end = close.end() - 1 if close else -1
                if end >= 0 and text[end] == "\n":
                    output.append(text[pos : end + 1])
                    pos, sol = end + 1, True
                    continue
            if end < 0:
                output.append(text[pos:])
                break
            body = text[start:end]
            pos = end + len(marker)
            output.append(body if _CJK.search(body) else marker + body + marker)
    return "".join(output)


# Each even run is consumed as pairs, then scanning resumes at the next run.
_ITALIC_END = {
    "*": re.compile(r"(?:[^*\n]++|\*\*)*+(?:\*|\n)"),
    "_": re.compile(r"(?:[^_\n]++|__)*+(?:_|\n)"),
}
