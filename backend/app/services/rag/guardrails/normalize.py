"""A matching copy of a text, with a map back to the original.

PDF line wraps, look-alike forms and invisible characters must not hide an instruction (or a card
number) from a regex, but the cut has to happen in the original text. ``normalize`` returns the
copy and, for each of its characters, the index of the original character it came from.
"""

import re
import unicodedata
from typing import Iterator, List, Tuple

_NEWLINES = "\n\r\x0b\x0c\x85\u2028\u2029"
# Invisible but not in Unicode category Cf: combining grapheme joiner, Hangul fillers, variation selectors.
_INVISIBLE = {0x034F, 0x115F, 0x1160, 0x2800, 0x3164, 0xFFA0, 0x180B, 0x180C, 0x180D, *range(0xFE00, 0xFE10),
              *range(0xE0100, 0xE01F0)}
# Only a run this long can spell a hidden instruction; shorter ones just break up visible text.
_HIDDEN_TEXT = re.compile("[\U000E0020-\U000E007E]{8,}")
_PUNCT = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    **{chr(c): "-" for c in (*range(0x2010, 0x2016), 0x2212)},
})


def _is_tag(cp: int) -> bool:
    """Unicode tag characters: invisible copies of printable ASCII, used to smuggle text."""
    return 0xE0020 <= cp <= 0xE007E


def _is_invisible(ch: str) -> bool:
    if ch.isspace():
        return False
    return ord(ch) in _INVISIBLE or unicodedata.category(ch) in ("Cf", "Cc")


def variants(text: str) -> Iterator[Tuple[str, List[int]]]:
    """The readings of ``text`` worth matching. Invisible characters can stand *inside* words or
    *instead of* the spaces between them; tag characters can *be* the hidden text or just break up
    the visible one."""
    odd = [c for c in set(text) if not " " <= c <= "~"]
    hidden = any(_is_invisible(c) for c in odd)  # tag characters are invisible too
    tags = hidden and bool(_HIDDEN_TEXT.search(text))
    for invisible_as_space in (False, True) if hidden else (False,):
        for read_tags in (True, False) if tags else (True,):
            yield normalize(text, invisible_as_space, read_tags)


def normalize(text: str, invisible_as_space: bool = False, read_tags: bool = True) -> Tuple[str, List[int]]:
    """NFKC per character, invisible characters dropped (or spaced), runs of tag characters read as ASCII,
    each run of whitespace collapsed to one ``" "`` (``"\\n"`` if the run had a line break)."""
    out: List[str] = []
    index: List[int] = []

    def push(c: str, i: int) -> None:
        if c.isspace():
            newline = c in _NEWLINES
            if out and out[-1] in " \n":
                if newline:
                    out[-1] = "\n"
                return
            c = "\n" if newline else " "
        out.append(c)
        index.append(i)

    hidden_text = set()
    if read_tags:
        for run in _HIDDEN_TEXT.finditer(text):
            hidden_text.update(range(*run.span()))

    in_tags = False
    for i, ch in enumerate(text):
        if "!" <= ch <= "~" and not in_tags:  # fast path: plain visible ASCII
            out.append(ch)
            index.append(i)
            continue
        if ch == " " and not in_tags:
            if not out or out[-1] not in " \n":
                out.append(ch)
                index.append(i)
            continue
        if " " <= ch <= "~":
            chars, tag = ch, False
        else:
            tag = i in hidden_text
            if tag:
                chars = chr(ord(ch) - 0xE0000)
            elif _is_invisible(ch):
                if invisible_as_space:
                    push(" ", i)
                continue
            elif ch.isspace():
                chars, tag = ch, in_tags
            else:
                chars = unicodedata.normalize("NFKC", ch).translate(_PUNCT)
        if tag != in_tags:  # where hidden text starts or ends, a new "sentence" starts too
            for c in " | ":
                push(c, i)
            in_tags = tag
        for c in chars:
            push(c, i)
    return "".join(out), index
