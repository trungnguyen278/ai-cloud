# SPDX-License-Identifier: MIT
"""The texts that people read from the cloud, such as a page or an e-mail: messages in Unicode
MessageFormat 2, found by ID along a person's languages, then in English (ai-platform's
catalogs/README.md; its ADR-0002, ADR-0007 and ADR-0020).

``locales/`` has one catalog per language, named by its BCP 47 tag. Only this module uses the
MessageFormat library and its locale data (an import contract in pyproject.toml).
"""

import logging
import os
import re
from collections.abc import Iterable, Mapping
from functools import cache
from pathlib import Path
from typing import Any

from babel import Locale, UnknownLocaleError
from messageformat2 import Message

from ai_cloud.shared.names import shown
from ai_cloud.shared.protocols import Unreadable, read_json

log = logging.getLogger(__name__)

LOCALES_DIR_ENV = "AI_CLOUD_LOCALES_DIR"

# The source language: it has every message, and every look-up ends with it (ADR-0002).
SOURCE = "en"

# Each language's messages, by its BCP 47 tag, then by their IDs.
type Catalogs = Mapping[str, Mapping[str, str]]

# The subtags that choose a locale's data: a language, its script and its region, in this order
# (RFC 5646, section 2.1). Their lengths are bounded, and what follows them is left out: a tag may
# come from a request, and Babel looks for a file by what it is given.
_SUBTAGS = re.compile(
    r"([a-z]{2,3})(?:-([a-z]{4}))?(?:-([a-z]{2}|[0-9]{3}))?(?:-|\Z)", re.IGNORECASE
)

# The scripts and the regions that Babel has a name for. It remembers every locale that it is asked
# for, the ones that it does not have too, so it is never asked for another: a request could make up
# any number of them.
_SCRIPTS = frozenset(Locale(SOURCE).scripts)
_REGIONS = frozenset(Locale(SOURCE).territories)


class CatalogError(Exception):
    """The catalogs are missing or malformed."""


def locales_dir() -> Path:
    """``$AI_CLOUD_LOCALES_DIR`` if set, otherwise the ``locales`` folder of this checkout."""
    if value := os.environ.get(LOCALES_DIR_ENV):
        return Path(value)
    # src/ai_cloud/shared/catalog.py -> locales
    return Path(__file__).resolve().parents[3] / "locales"


def read_catalogs(directory: Path | None = None) -> Catalogs:
    """The catalogs of ``directory``, to read once, when a process starts. A message that does not
    parse is for the tests to find (tests/shared/test_catalogs.py): here it falls back."""
    directory = locales_dir() if directory is None else directory
    catalogs = {path.stem: _read(path) for path in sorted(directory.glob("*.json"))}
    if SOURCE not in catalogs:
        raise CatalogError(f"{directory / SOURCE}.json not found (see {LOCALES_DIR_ENV})")
    return catalogs


def _read(path: Path) -> dict[str, str]:
    try:
        messages = read_json(path.read_bytes())
        babel_locale(path.stem)
    except Unreadable as error:
        raise CatalogError(f"{path}: {error}") from None
    except UnknownLocaleError:
        raise CatalogError(f"{path}: no locale data for a language of this name") from None
    if not isinstance(messages, dict) or not all(isinstance(m, str) for m in messages.values()):
        raise CatalogError(f"{path}: not an object of messages by their IDs")
    return messages


def babel_locale(tag: str) -> Locale:
    """The locale data of a BCP 47 ``tag``, as the MessageFormat library takes it, which reads no
    tag itself (ADR-0020); ``UnknownLocaleError`` if there is none, as for ``en-XX``."""
    found = _SUBTAGS.match(tag)
    if found is None:
        raise UnknownLocaleError(tag)
    language, script, region = found.groups()
    if (script and script.title() not in _SCRIPTS) or (region and region.upper() not in _REGIONS):
        raise UnknownLocaleError(tag)
    return Locale.parse("_".join(subtag for subtag in (language, script, region) if subtag))


def _look_up(wanted: str, available: Iterable[str]) -> str | None:
    """The tag of ``available`` that RFC 4647's lookup (section 3.4) finds for ``wanted``:
    ``pt-BR``, else ``pt``. It goes through the tags of ``available``, which are few, and not
    through the subtags of ``wanted``, which may come from a request."""
    wanted = f"{wanted.lower()}-"
    found = (tag for tag in available if wanted.startswith(f"{tag.lower()}-"))
    return max(found, key=len, default=None)


class Catalog:
    """The catalogs, for a person who prefers the languages ``preferred``: BCP 47 tags, the most
    preferred first, such as those of an ``Accept-Language`` header or of the person's account.

    ``languages`` are those that messages are looked up in, in order. A page whose texts come from
    here names the first as its own (``<html lang>``).
    """

    def __init__(self, catalogs: Catalogs, preferred: Iterable[str]) -> None:
        if isinstance(preferred, str):  # whose letters would each be a tag, and none a language
            raise TypeError("the preferred languages are a list of tags, not one tag")
        self._catalogs = catalogs
        # Each language, with the locale that its values are formatted in: that of the tag that
        # chose it, so that an ``en`` message has British dates for ``en-GB``.
        self._locales: dict[str, Locale] = {}
        for wanted in (*preferred, SOURCE):
            language = _look_up(wanted, catalogs)
            if language is None or language in self._locales:
                continue
            try:
                self._locales[language] = babel_locale(wanted)
            except UnknownLocaleError:
                self._locales[language] = babel_locale(language)

    @property
    def languages(self) -> tuple[str, ...]:
        return tuple(self._locales)

    def text(self, message_id: str, /, **values: Any) -> str:
        """A message with its ``values``, for a person to read, on a screen or in an e-mail. Each
        value is isolated by invisible marks, so that one written right to left cannot reorder the
        text around it. It is text, not HTML: a page escapes it, as any other."""
        return self._format(message_id, values, isolated=True)

    def plain_text(self, message_id: str, /, **values: Any) -> str:
        """The same without the marks, for text that becomes data, a log's or speech."""
        return self._format(message_id, values, isolated=False)

    def _format(self, message_id: str, values: dict[str, Any], *, isolated: bool) -> str:
        values = _shown(values)
        for language, locale in self._locales.items():
            source = self._catalogs[language].get(message_id)
            if source is None:
                continue
            try:
                return _parsed(source).format(values, locale, bidi_isolation=isolated)
            except Exception as error:  # a value's own __str__ may raise anything
                # The error's text quotes the values, which may be personal, so only its type.
                failure = type(error).__name__
                fields = {"message_id": message_id, "language": language, "error": failure}
                log.warning("a message did not format", extra=fields)
        # The catalogs' checks keep a message from being missing in English, or wrong there.
        log.error("no language gives a message", extra={"message_id": message_id})
        return message_id


def _shown(values: dict[str, Any]) -> dict[str, Any]:
    """``values``, each string as every side shows one, isolated or not (ai-platform's ADR-0021,
    which amends ADR-0020's decision 2): a line break as a space, and without the characters that
    could end its isolation or turn the message around. A caller gives a name that shows something,
    its kind's fallback if need be (the app API's Names): one that shows nothing is left out, as a
    missing value is."""
    shows = {
        key: shown(value) if isinstance(value, str) else value for key, value in values.items()
    }
    return {key: value for key, value in shows.items() if value is not None}


@cache  # as many as the catalogs' messages
def _parsed(source: str) -> Message:
    return Message(source)
