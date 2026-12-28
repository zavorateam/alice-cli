import json
from pathlib import Path

def test_parse_nsb_card_importable_from_tools_parser():
    from tools.parser import parse_nsb_card  # noqa: F401


def test_rich_uicard_unknown_does_not_raise():
    from tools.parser import parse_nsb_card
    # пустой card — не должно бросать
    text, steps, sources = parse_nsb_card({})
    assert text == ""
    assert steps == []
    assert sources == []


def test_parse_nsb_card_ignores_malformed_shapes():
    from tools.parser import parse_nsb_card

    for card in (None, [], {"neuro_structured_blocks_card": []},
                 {"neuro_structured_blocks_card": {
                     "json_structured_data": "[]",
                 }}):
        assert parse_nsb_card(card) == ("", [], [])


def test_parse_nsb_card_handles_cycles_and_repeated_children():
    from tools.parser import parse_nsb_card

    card = {"neuro_structured_blocks_card": {"json_structured_data": {
        "TreeHierarchyRepresentation": {"Id": "root"},
        "BlocksData": [
            {"Id": "root", "ContentType": "VerticalComposition",
             "CompositionInfo": {"ChildIds": ["answer", "answer", "root"]}},
            {"Id": "answer", "ContentType": "Markdown",
             "Markdown": {"TargetMarkdownText": "Answer"}},
        ],
    }}}

    text, steps, sources = parse_nsb_card(card)
    assert text == "Answer"
    assert steps == []
    assert sources == []
