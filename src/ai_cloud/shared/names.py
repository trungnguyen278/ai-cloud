# SPDX-License-Identifier: MIT
"""Values that people write: what the cloud shows of one, how it trims a name that it keeps, and
how it cleans a name that it did not check (ai-platform's ADR-0021; the app API's Names,
platform/protocols/app/README.md).

A name that a request sets is checked by the app API's schema, whose ``$defs/name`` writes four
rules as four patterns. Their characters are written here once more, as code points, for what a
schema cannot do: show a value, trim a name, and clean one. tests/shared/test_names.py holds them
to the patterns of the pinned schema, at every code point.
"""

import re
from itertools import chain

# Fixed by the app API (platform/protocols/app/schema.json).
NAME_MAX = 100  # $defs/name, maxLength

type _Ranges = tuple[tuple[int, int], ...]


def _code_points(ranges: _Ranges) -> frozenset[int]:
    return frozenset(chain.from_iterable(range(first, last + 1) for first, last in ranges))


def _class(ranges: _Ranges) -> str:
    """A regular expression's class of the characters of ``ranges``."""
    return "[" + "".join(f"{re.escape(chr(a))}-{re.escape(chr(b))}" for a, b in ranges) + "]"


# Rule 1, $defs/name's first pattern: the characters that no name holds. The control characters;
# the line and paragraph separators; and those that set the direction of text: the marks U+061C,
# U+200E and U+200F, the embeddings and overrides, and the isolates.
REFUSED = _code_points(
    (
        (0x0000, 0x001F),
        (0x007F, 0x009F),
        (0x061C, 0x061C),
        (0x200E, 0x200F),
        (0x2028, 0x202E),
        (0x2066, 0x2069),
    )
)

# Those of them that break or separate text, each of which shows as one space (README.md, Names):
# the bidi classes B and S of UAX #9, the form feed and the line separator.
BREAKS = _code_points(((0x0009, 0x000D), (0x001C, 0x001F), (0x0085, 0x0085), (0x2028, 0x2029)))

# A carriage return then a line feed: one line break, one newline function (the Unicode Standard,
# section 5.8.1, Table 5-2), which shows as one space.
CR_LF = chr(0x0D) + chr(0x0A)

# Rule 2, $defs/name's second pattern: the characters that show nothing, of which a name is not
# made alone. Unicode 18.0's White_Space (PropList.txt) and Default_Ignorable_Code_Point
# (DerivedCoreProperties.txt), and U+2800, the blank Braille pattern.
BLANK = _code_points(
    (
        (0x0009, 0x000D),
        (0x0020, 0x0020),
        (0x0085, 0x0085),
        (0x00A0, 0x00A0),
        (0x00AD, 0x00AD),
        (0x034F, 0x034F),
        (0x061C, 0x061C),
        (0x115F, 0x1160),
        (0x1680, 0x1680),
        (0x17B4, 0x17B5),
        (0x180B, 0x180F),
        (0x2000, 0x200F),
        (0x2028, 0x202F),
        (0x205F, 0x206F),
        (0x2800, 0x2800),
        (0x3000, 0x3000),
        (0x3164, 0x3164),
        (0xFE00, 0xFE0F),
        (0xFEFF, 0xFEFF),
        (0xFFA0, 0xFFA0),
        (0xFFF0, 0xFFF8),
        (0x1BCA0, 0x1BCA3),
        (0x1D173, 0x1D17A),
        (0xE0000, 0xE0FFF),
    )
)

# White space, which a kept name loses at its ends: Unicode 18.0's White_Space (PropList.txt,
# PropList-18.0.0.txt of 2026-08-07, read on 2026-12-20). All of it shows nothing (rule 2).
WHITE_SPACE = _code_points(
    (
        (0x0009, 0x000D),
        (0x0020, 0x0020),
        (0x0085, 0x0085),
        (0x00A0, 0x00A0),
        (0x1680, 0x1680),
        (0x2000, 0x200A),
        (0x2028, 0x2029),
        (0x202F, 0x202F),
        (0x205F, 0x205F),
        (0x3000, 0x3000),
    )
)

# Rule 3, $defs/name's third pattern: the variation selectors (PropList.txt, Variation_Selector),
# one at most after a character, and none first.
_SELECTORS: _Ranges = ((0x180B, 0x180D), (0x180F, 0x180F), (0xFE00, 0xFE0F), (0xE0100, 0xE01EF))
SELECTORS = _code_points(_SELECTORS)

# Rule 4, $defs/name's fourth pattern: the tag characters come only in a flag, U+1F3F4, then 3 to 7
# tags of digits and small letters, then U+E007F (UTS #51, Annex C.1).
_TAGS: _Ranges = ((0xE0000, 0xE007F),)
TAGS = _code_points(_TAGS)
FLAG = 0x1F3F4
_FLAG_TAGS: _Ranges = ((0xE0030, 0xE0039), (0xE0061, 0xE007A))
FLAG_TAGS = _code_points(_FLAG_TAGS)
CANCEL_TAG = 0xE007F
FLAG_TAGS_MIN, FLAG_TAGS_MAX = 3, 7

# What showing does to each character of rule 1: a space for a break, nothing for the others.
_SHOWING = {code: " " if code in BREAKS else None for code in REFUSED}
# What leaves nothing of the characters that show nothing.
_UNSEEN = dict.fromkeys(BLANK)
# A flag, which keeps its tags, or a tag outside one, which goes. Either is matched where it starts,
# and neither can fail after a long match: the time is linear in the text.
_FLAGS_AND_TAGS = re.compile(
    f"({re.escape(chr(FLAG))}{_class(_FLAG_TAGS)}{{{FLAG_TAGS_MIN},{FLAG_TAGS_MAX}}}"
    f"{re.escape(chr(CANCEL_TAG))})|{_class(_TAGS)}"
)
# What a trim removes from the start of a name, and from its end.
_STARTING = "".join(map(chr, sorted(WHITE_SPACE | SELECTORS)))
_ENDING = "".join(map(chr, sorted(WHITE_SPACE)))
# A selector, then the selectors that follow it, which go. A run of selectors is matched whole, and
# the match fails at once anywhere else: the time is linear in the text.
_SELECTOR_RUNS = re.compile(f"({_class(_SELECTORS)}){_class(_SELECTORS)}+")


def shown(value: str) -> str | None:
    """``value`` as every side shows a string from outside its catalogs, isolated or not, and
    alone: each line break and separator as one space, a carriage return then a line feed as one,
    and without the other characters of rule 1. ``None`` when what is left shows nothing, of spaces
    or characters that show nothing, for which a side shows what it shows for a missing value.
    The rest stays as written (ADR-0021, decision 3; vectors/showing.json)."""
    shows = value.replace(CR_LF, chr(0x0A)).translate(_SHOWING)
    return shows if shows.translate(_UNSEEN) else None


def trimmed(name: str) -> str:
    """``name`` as the cloud keeps every name and label: without the white space and the variation
    selectors that start it, before its first other character, and without the white space that
    ends it (the app API 1.15's Names; ADR-0021, decision 2, revised on 2026-12-18). A name that
    meets ``$defs/name`` still does: the trim removes only characters that show nothing, leaves no
    selector first, and moves none of the others."""
    return name.lstrip(_STARTING).rstrip(_ENDING)


def cleaned(name: str) -> str | None:
    """``name`` as the cloud keeps a name that it did not check: cut to ``NAME_MAX`` characters,
    shown, then without the tags outside a flag, trimmed, and then without each selector that
    follows another selector, so that it meets ``$defs/name``. ``None`` when it shows nothing, for
    which the caller takes what a missing name of its kind takes (ADR-0021, decision 2)."""
    shows = shown(name[:NAME_MAX])
    if shows is None:
        return None
    untagged = _FLAGS_AND_TAGS.sub(lambda found: found[1] or "", shows)
    # Tags, white space and selectors show nothing, so what showed something still does.
    return _SELECTOR_RUNS.sub(lambda found: found[1], trimmed(untagged))
