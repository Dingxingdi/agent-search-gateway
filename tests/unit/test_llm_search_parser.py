import pytest

from agent_search_gateway.errors import ParserFailure
from agent_search_gateway.llm_search_parser import parse_search_markdown


def test_restricted_markdown_parser_accepts_only_result_blocks_and_drops_empty_abstracts() -> None:
    markdown = """
[Outside](https://ignore.example)

## Result
URL: https://EXAMPLE.com/One?Q=1#frag
Abstract: First result

## Result
URL: https://example.com/two
Abstract:

Some [other link](https://ignore-too.example)

## Result
URL: http://Example.COM/three
Abstract: Third result

## Result
    URL: https://Example.COM/indented
    Abstract: Indented result
"""

    records = parse_search_markdown(markdown)
    assert [(str(record.url), record.abstract) for record in records] == [
        ("https://example.com/One?Q=1#frag", "First result"),
        ("http://example.com/three", "Third result"),
        ("https://example.com/indented", "Indented result"),
    ]


@pytest.mark.parametrize(
    "markdown",
    [
        "plain text with https://example.com",
        "## Result\nAbstract: missing url",
        "## Result\nURL: https://example.com\n",
        "## Result\nURL: https://example.com\nURL: https://example.org\nAbstract: duplicate",
        "## Result\nURL: ftp://example.com\nAbstract: invalid url",
    ],
)
def test_restricted_markdown_parser_rejects_malformed_required_structure(markdown: str) -> None:
    with pytest.raises(ParserFailure):
        parse_search_markdown(markdown)


def test_restricted_markdown_parser_preserves_repeated_results() -> None:
    block = "## Result\nURL: https://EXAMPLE.com/path\nAbstract: result"
    single = parse_search_markdown(block)
    assert len(single) == 1
    assert parse_search_markdown(f"{block}\n{block}") == single * 2


def test_parser_errors_do_not_include_raw_model_payload() -> None:
    sentinel = "RAW_MODEL_PAYLOAD_SENTINEL"
    valid = "## Result\nURL: https://example.com\nAbstract: valid"
    malformed = f"## Result\nURL: ftp://example.com/{sentinel}\nAbstract: {sentinel}"
    with pytest.raises(ParserFailure) as caught:
        parse_search_markdown(f"{valid}\n{malformed}")
    assert sentinel not in caught.value.message
