"""Caption tags: parsing, space resolution and folder aliases.

The resolution that needs a real install (a tag → a registered space) is exercised
here only in its negative form; the positive path is covered end-to-end by the
triage tests, which inject a space lookup.
"""

from __future__ import annotations

from pathlib import Path

from navig.inbox import tag_intent as TI


def test_read_tags_lowercases_dedupes_and_keeps_order() -> None:
    assert TI.read_tags("#Inbox some #GRABNITE caption #branding #inbox") == (
        "inbox",
        "grabnite",
        "branding",
    )


def test_read_tags_handles_empty_and_hashtagless_captions() -> None:
    assert TI.read_tags("") == ()
    assert TI.read_tags(None) == ()
    assert TI.read_tags("a plain caption") == ()


def test_strip_tags_removes_tags_for_naming_and_model_text() -> None:
    assert TI.strip_tags("#inbox #grabnite our new logo") == "our new logo"
    assert TI.strip_tags("our new logo") == "our new logo"


def test_a_space_tag_and_a_folder_tag_resolve_together() -> None:
    def lookup(tag: str) -> tuple[str, Path] | None:
        if tag == "grabnite":
            return ("grabnite", Path("C:/spaces/grabnite"))
        return None

    intent = TI.resolve_intent("#inbox #grabnite #branding", space_lookup=lookup)
    assert intent.marker is True
    assert intent.space == ("grabnite", Path("C:/spaces/grabnite"))
    assert intent.kind_tags == ("branding",)
    assert intent.space_conflict is False
    assert intent.explicit is True


def test_marker_alone_is_not_an_instruction() -> None:
    intent = TI.resolve_intent("#inbox")
    assert intent.marker is True
    assert intent.space is None
    assert intent.kind_tags == ()
    assert intent.explicit is False


def test_two_space_tags_conflict_and_the_first_wins() -> None:
    def lookup(tag: str) -> tuple[str, Path] | None:
        return (tag, Path(f"C:/spaces/{tag}")) if tag in {"grabnite", "navig"} else None

    intent = TI.resolve_intent("#grabnite #navig", space_lookup=lookup)
    assert intent.space_conflict is True
    assert len(intent.spaces) == 2
    assert intent.space is not None and intent.space[0] == "grabnite"


def test_content_hashtags_are_not_folder_tags() -> None:
    intent = TI.resolve_intent("#ai #design", space_lookup=lambda _tag: None)
    match = TI.match_kind(intent.kind_tags, ["branding", "images"])
    assert match.kind == ""
    assert match.matches == ()


def test_kind_aliases_map_to_real_folders() -> None:
    assert TI.match_kind(("logo",), ["branding", "images"]).kind == "branding"
    assert TI.match_kind(("logos",), ["branding"]).kind == "branding"
    assert TI.match_kind(("screenshot",), ["images"]).kind == "images"
    assert TI.match_kind(("pdf",), ["docs"]).kind == "docs"
    assert TI.match_kind(("labs",), ["lab"]).kind == "lab"


def test_a_tag_naming_a_folder_the_space_lacks_is_not_used() -> None:
    """`#video` in a space with no videos folder must not be obeyed."""
    assert TI.match_kind(("video",), ["branding", "docs"]).kind == ""


def test_two_folder_tags_conflict() -> None:
    match = TI.match_kind(("logo", "docs"), ["branding", "docs"])
    assert match.conflict is True
    assert match.matches == (("branding", "logo"), ("docs", "docs"))


def test_an_unknown_tag_names_no_space_on_this_install() -> None:
    assert TI.resolve_tag_space("definitely-not-a-space-xyz") is None
