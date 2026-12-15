# SPDX-License-Identifier: MIT
"""The catalogs' module: which language a text comes in, how its values are written, and what
happens when a message is missing or fails (ai-platform's catalogs/README.md; its ADR-0020)."""

import json
import logging
import re
from datetime import UTC, datetime
from itertools import product
from pathlib import Path

import pytest
from babel import localedata

from ai_cloud.shared.catalog import (
    LOCALES_DIR_ENV,
    SOURCE,
    Catalog,
    CatalogError,
    locales_dir,
    read_catalogs,
)

CATALOGS = {
    "en": {
        "home.title": "{$name}'s home",
        "home.devices": ".input {$count :integer}\n.match $count\none {{{$count} device}}\n"
        "* {{{$count} devices}}",
        "home.until": "Until {$time :datetime dateFields=month-day dateLength=long"
        " timePrecision=minute timeZone=UTC}",
        "home.empty": "No device yet.",
    },
    "vi": {"home.title": "Nhà của {$name}", "home.devices": "{$count :integer} thiết bị"},
}
ISOLATES = re.compile("[\u2066-\u2069]")


@pytest.mark.parametrize(
    ("preferred", "available", "languages"),
    [
        (["vi-VN", "en-US"], ["en", "vi"], ("vi", "en")),
        (["pt-BR"], ["en", "pt"], ("pt", "en")),
        (["pt-BR"], ["en", "pt", "pt-BR"], ("pt-BR", "en")),
        (["zh-Hant-TW"], ["en", "zh-Hant"], ("zh-Hant", "en")),
        (["fr-FR", "VI"], ["en", "vi"], ("vi", "en")),
        (["en-GB", "vi"], ["en", "vi"], ("en", "vi")),
        (["vi", "vi-VN", "vi"], ["en", "vi"], ("vi", "en")),
        (["pt"], ["en", "pt-BR"], ("en",)),  # a lookup never adds a region
        (["vietnamese", "v", "", "-", "*", "vi_VN", "../vi"], ["en", "vi"], ("en",)),
        ([], ["en", "vi"], ("en",)),
    ],
)
def test_the_languages_of_a_person(
    preferred: list[str], available: list[str], languages: tuple[str, ...]
) -> None:
    assert Catalog({tag: {} for tag in available}, preferred).languages == languages


def test_one_tag_is_not_a_list_of_them() -> None:
    with pytest.raises(TypeError, match="not one tag"):
        Catalog(CATALOGS, "vi")


def test_made_up_tags_leave_nothing_in_memory() -> None:
    letters = "abcdefghijklmnopqrstuvwxyz"
    made_up = [f"en-q{''.join(rest)}-GB" for rest in product(letters, repeat=3)]
    made_up.remove("en-qaag-GB")  # Zawgyi, the one script in Q that has a name
    made_up += [f"en-Latn-{number}" for number in range(420, 1000)]  # past the last of the UN's
    Catalog(CATALOGS, ["en", "vi"])
    held = localedata.exists.cache_info().currsize
    for tag in made_up:
        assert Catalog(CATALOGS, [tag]).languages == ("en",)
    assert localedata.exists.cache_info().currsize == held


def test_a_text_comes_in_the_first_language_that_has_it(caplog: pytest.LogCaptureFixture) -> None:
    vietnamese = Catalog(CATALOGS, ["vi"])
    assert vietnamese.plain_text("home.title", name="Linh") == "Nhà của Linh"
    assert vietnamese.text("home.empty") == "No device yet."  # a translation may lack it
    assert Catalog(CATALOGS, ["en", "vi"]).plain_text("home.title", name="Linh") == "Linh's home"
    assert caplog.records == []


def test_a_text_to_read_isolates_its_values_and_one_for_data_does_not() -> None:
    catalog = Catalog(CATALOGS, ["en"])
    shown = catalog.text("home.title", name="Linh")
    assert shown != "Linh's home" and ISOLATES.sub("", shown) == "Linh's home"
    assert catalog.plain_text("home.title", name="Linh") == "Linh's home"


@pytest.mark.parametrize(
    ("preferred", "until"),
    [
        (["en-GB"], "Until 6 November, 08:10"),
        (["en-US"], "Until November 6, 8:10 AM"),
        (["en"], "Until November 6, 8:10 AM"),
        (["vi-VN", "en-gb", "en-US"], "Until 6 November, 08:10"),  # the first that chose it
        (["en-Latn-GB"], "Until 6 November, 08:10"),
        (["en-latn-gb"], "Until 6 November, 08:10"),
        (["en-150"], "Until 6 November, 08:10"),  # Europe
        (["en-XX"], "Until November 6, 8:10 AM"),  # no such region: the language's own
        (["en-GBR"], "Until November 6, 8:10 AM"),
        (["en-GB-x-" + "y" * 10_000], "Until 6 November, 08:10"),
        (["en-" + "y" * 10_000], "Until November 6, 8:10 AM"),
    ],
)
def test_values_are_written_as_the_person_s_region_does(preferred: list[str], until: str) -> None:
    time = datetime(2026, 11, 6, 8, 10, tzinfo=UTC)
    text = Catalog(CATALOGS, preferred).plain_text("home.until", time=time)
    assert text == until


def test_each_language_writes_numbers_and_plurals_its_own_way() -> None:
    english, vietnamese = Catalog(CATALOGS, ["en"]), Catalog(CATALOGS, ["vi"])
    assert english.plain_text("home.devices", count=1) == "1 device"
    assert english.plain_text("home.devices", count=1000) == "1,000 devices"
    assert vietnamese.plain_text("home.devices", count=1000) == "1.000 thiết bị"
    american = Catalog(CATALOGS, ["vi-US"])  # which has no locale data of its own
    assert american.plain_text("home.devices", count=1000) == "1.000 thiết bị"


class Unprintable:
    def __str__(self) -> str:
        raise RuntimeError("s3cr3t")


@pytest.mark.parametrize(
    ("message", "error"),
    [
        ("{{unclosed", "ParseError"),
        (".match $name\n* {{x}}", "MissingSelectorAnnotation"),
        (".input {$count :integer}\n.match $count\none {{x}}", "MissingFallbackVariant"),
        ("{$missing}", "UnresolvedVariable"),
        ("{$name :no_such}", "UnknownFunction"),
        ("{$name :number}", "BadOperand"),
        ("{$broken}", "RuntimeError"),
    ],
)
def test_a_message_that_fails_falls_back_and_its_values_stay_out_of_the_log(
    message: str, error: str, caplog: pytest.LogCaptureFixture
) -> None:
    catalog = Catalog({"en": {"home.title": "Home"}, "vi": {"home.title": message}}, ["vi"])
    assert catalog.text("home.title", name="s3cr3t", broken=Unprintable()) == "Home"
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    fields = vars(record)
    assert (fields["message_id"], fields["language"], fields["error"]) == (
        "home.title",
        "vi",
        error,
    )
    assert record.exc_info is None
    assert "s3cr3t" not in str(fields)


def test_a_message_that_no_language_gives_is_its_id(caplog: pytest.LogCaptureFixture) -> None:
    catalog = Catalog({"en": {"home.title": "{$name}"}, "vi": {}}, ["vi"])
    assert catalog.text("home.no_such", name="s3cr3t") == "home.no_such"
    assert catalog.text("home.title", nom="s3cr3t") == "home.title"
    assert [(record.levelname, vars(record)["message_id"]) for record in caplog.records] == [
        ("ERROR", "home.no_such"),
        ("WARNING", "home.title"),
        ("ERROR", "home.title"),
    ]
    assert not any("s3cr3t" in str(vars(record)) for record in caplog.records)


def test_a_value_may_have_any_name() -> None:
    catalog = Catalog({"en": {"a.b": "{$self} {$message_id}"}}, [])
    assert catalog.plain_text("a.b", self=1, message_id=2) == "1 2"


def write(directory: Path, **catalogs: object) -> None:
    for tag, messages in catalogs.items():
        (directory / f"{tag}.json").write_text(json.dumps(messages), encoding="utf-8")


def test_the_catalogs_are_read_from_their_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = Path(__file__).resolve().parents[2]
    assert locales_dir() == checkout / "locales"
    assert SOURCE in read_catalogs()

    write(tmp_path, en={"a.b": "Hello"}, vi={"a.b": "Chào"})
    (tmp_path / "README.md").write_text("not a catalog", encoding="utf-8")
    expected = {"en": {"a.b": "Hello"}, "vi": {"a.b": "Chào"}}
    assert read_catalogs(tmp_path) == expected
    monkeypatch.setenv(LOCALES_DIR_ENV, str(tmp_path))
    assert read_catalogs() == expected


@pytest.mark.parametrize(
    ("name", "text", "says"),
    [
        ("vi.json", "{}", "en.json not found"),
        ("en.json", "{", "en.json: "),
        ("en.json", '{"a.b": "x", "a.b": "y"}', "en.json: "),
        ("en.json", '["a.b"]', "not an object of messages"),
        ("en.json", '{"a.b": {"c": "x"}}', "not an object of messages"),
        ("english.json", "{}", "no locale data"),
        ("xx.json", "{}", "no locale data"),
    ],
)
def test_catalogs_that_cannot_be_read_stop_the_process(
    tmp_path: Path, name: str, text: str, says: str
) -> None:
    (tmp_path / name).write_text(text, encoding="utf-8")
    with pytest.raises(CatalogError, match=re.escape(says)):
        read_catalogs(tmp_path)
