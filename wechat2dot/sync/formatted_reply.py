"""Apply WeChat formatting to prose while keeping literal Markdown examples intact."""

import re

from markdown_it import MarkdownIt

from .layout_blocks import LayoutBlock, _SOURCE_LINES, _end_of_line
from .markdown_filter import filter_markdown

_PARSER = MarkdownIt("commonmark")
_MATH = re.compile(
    r"(?<![\\$])\$(?![\s$])"
    r"(?!\d+(?:[.,]\d+)*(?:[，。；：！？元]|[ \t]+[A-Za-z\u3400-\u9fff]))"
    r"(?P<dollar>(?:\\[^\r\n]|[^\r\n$\\])+?)(?<!\s)\$(?![\d$])"
    r"|(?<!\\)\\\((?P<paren>.+?)\\\)"
)
_DISPLAY = re.compile(r"^ {0,3}(\$\$|\\\[)(.*)")
_BLOCK_CODE = {"code_block", "fence", "html_block"}


def _protected_lines(text):
    protected = set()
    for token in _PARSER.parse(text):
        if token.type in _BLOCK_CODE and token.map:
            protected.update(range(*token.map))
    return protected


def _marker(content, minimum):
    return "`" * max(
        minimum, max((len(m[0]) + 1 for m in re.finditer(r"`+", content)), default=1)
    )


def display_math(text):
    """Expose display formulas as actual fences before layout and long-block splitting."""
    if "$$" not in text and r"\[" not in text:
        return text
    protected = _protected_lines(text)
    lines = _SOURCE_LINES.findall(text)
    opening, closing = None, None
    for i, line in enumerate(lines):
        if i in protected:
            opening = None
            continue
        ending = _end_of_line(line)
        stripped = line.rstrip()
        if opening is None:
            match = _DISPLAY.fullmatch(stripped)
            if not match:
                continue
            opening = i
            closing = "$$" if match[1] == "$$" else r"\]"
            first = match[2].strip()
            if not first.endswith(closing):
                continue
            body = first[:-2].rstrip()
        else:
            if not stripped.endswith(closing):
                continue
            last = stripped[:-2].rstrip()
            interior = "".join(lines[opening + 1 : i])
            if first:
                interior = first + (_end_of_line(lines[opening]) or "\n") + interior
            body = (interior + last).rstrip("\r\n")
        if body:
            marker = _marker(body, 3)
            newline = _end_of_line(lines[opening]) or ending or "\n"
            lines[opening] = marker + newline + body + newline + marker + ending
            for used in range(opening + 1, i + 1):
                lines[used] = ""
        opening = None
    return "".join(lines)


def _prose(text, protected):
    # Protect native links, inline code, and converted formula bodies across
    # the upstream pass, which scans raw characters rather than Markdown tokens.
    literals = []
    # A source can itself contain the sentinel. Select an unused namespace
    # without repeatedly scanning a message containing a long run of NULs.
    used = set(re.findall(r"\x00[0-9]+:", text))
    prefix = next(p for n in range(len(used) + 1) if (p := f"\x00{n}:") not in used)

    def literal(value):
        literals.append(value)
        return prefix + str(len(literals) - 1) + prefix

    def math(match):
        value = match["dollar"] or match["paren"]
        marker = _marker(value, 1)
        pad = " " if value.startswith("`") or value.endswith("`") else ""
        return literal(marker + pad + value + pad + marker)

    chunks, offset = [], 0
    for match in protected.finditer(text):
        chunks.extend(
            (_MATH.sub(math, text[offset : match.start()]), literal(match.group()))
        )
        offset = match.end()
    chunks.append(_MATH.sub(math, text[offset:]))
    output = filter_markdown("".join(chunks))
    if literals:
        output = re.sub(
            re.escape(prefix) + r"([0-9]+)" + re.escape(prefix),
            lambda m: literals[int(m[1])],
            output,
        )
    return output


def filter_blocks(blocks, protected):
    for block in blocks:
        if block.kind in {"fence", "html"}:
            yield block
            continue
        text = block.text
        if block.kind in {"list", "quote"}:
            # Fences and indented code can be nested inside a container.
            lines = _SOURCE_LINES.findall(text)
            literal = _protected_lines(text)
            chunks, start = [], 0
            for i in sorted(literal):
                chunks.extend((_prose("".join(lines[start:i]), protected), lines[i]))
                start = i + 1
            text = "".join(chunks) + _prose("".join(lines[start:]), protected)
        else:
            text = _prose(text, protected)
        if text:
            yield LayoutBlock(block.kind, text)
