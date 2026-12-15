# SPDX-License-Identifier: MIT
"""The languages that a request asks for, in its ``Accept-Language`` (RFC 9110, section 12.5.4)."""

import re
from collections.abc import Iterable

# A limit on a tag's length lets one of this many characters through, at least (RFC 5646,
# section 4.4.1).
SHORTEST_LIMIT = 35

# One element of the field: a language range, and its weight, 1 when it names none (RFC 9110,
# 12.4.2, and RFC 4647, 2.1). "*" is no language, and English ends every look-up anyway.
_ELEMENT = re.compile(
    r"[ \t]*([a-z]{1,8}(?:-[a-z0-9]{1,8})*)"
    r"[ \t]*(?:;[ \t]*q=(0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)[ \t]*)?",
    re.IGNORECASE,
)
# What an element holds besides its tag, at most, as RFC 9110 asks a sender to write it: one space
# where white space may be (5.6.3), and a weight of three decimals at most (12.4.2).
_AROUND_TAG = len(" " + " ; q=0.001" + " ")


def accepted_languages(fields: Iterable[str], *, most: int, longest: int) -> list[str]:
    """The BCP 47 tags of a request's ``Accept-Language`` fields, the most preferred first, and as
    the request orders them at equal weights. One of weight 0 is not wanted. Anyone can write
    anything there, so what is read is bounded, and a longer field costs no more: an element that
    is malformed counts for nothing, those past the first ``most`` are not read, and a tag longer
    than ``longest`` characters is skipped, never cut. An element too long to hold one that is not
    is passed over before anything else is done with it."""
    weighed: list[tuple[float, str]] = []
    for element in ",".join(fields).split(",", most)[:most]:
        if len(element) > longest + _AROUND_TAG:
            continue
        if (found := _ELEMENT.fullmatch(element)) and len(found[1]) <= longest:
            tag, weight = found.groups(default="1")
            if float(weight) > 0:
                weighed.append((float(weight), tag))
    return [tag for _, tag in sorted(weighed, key=lambda each: each[0], reverse=True)]
