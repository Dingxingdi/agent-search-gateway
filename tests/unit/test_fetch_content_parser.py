import pytest

from agent_search_gateway.errors import ExecutionFailure, ParserFailure
from agent_search_gateway.fetch_content_parser import FetchUnavailable, parse_fetch_markdown
from agent_search_gateway.llm import prompts


@pytest.mark.parametrize(
    "response",
    [
        "",
        "## Result\nPRIVATE_PAGE",
        "## Content",
        "## Content\n \t\n",
        " ## Content\nPRIVATE_PAGE",
        "## Content \nPRIVATE_PAGE",
        " ## Unavailable",
        "## Unavailable ",
        "## Unavailable\nPRIVATE_PAGE",
        "## Unavailable\n\n",
    ],
)
def test_malformed_response_is_a_private_parser_failure(response: str) -> None:
    with pytest.raises(ParserFailure) as caught:
        parse_fetch_markdown(response)
    assert "PRIVATE_PAGE" not in str(caught.value)


@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_only_standalone_marker_signals_unavailability(ending: str) -> None:
    with pytest.raises(FetchUnavailable) as caught:
        parse_fetch_markdown("## Unavailable" + ending)
    assert not isinstance(caught.value, ExecutionFailure)


def test_body_headings_are_not_control_markers() -> None:
    body = "## Content\r\n## Unavailable\r\n    code\r\n"
    assert parse_fetch_markdown("## Content\r\n" + body).content == body


def test_prompt_only_requests_body_for_the_exact_target() -> None:
    url = "https://example.org/page?a=b&c=1"
    system, user = prompts.fetch_content_messages(url)
    assert system == prompts.fetch_content_messages("https://example.net/other")[0]
    assert system["role"] == "system"
    assert "## Content" in system["content"]
    assert "## Unavailable" in system["content"]
    assert "focus" not in system["content"].lower()
    assert user == {"role": "user", "content": url}


def test_content_keeps_all_markdown_after_the_first_line() -> None:

    body = "\nIntro\n\n## Details\n- [source](https://example.org)\n\n    code  \n\n"
    candidate = parse_fetch_markdown("## Content\n" + body)
    assert candidate.raw_content == candidate.content == body
