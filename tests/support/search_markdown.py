"""Synthetic search results shared by offline Web and Academic tests."""

VALID_BLOCK = """## Paper
Title: Example Paper
Authors: Alice Example; Bob Example
Abstract: Example abstract.
DOI: 10.1000/EXAMPLE
arXiv: 2401.12345v2
Published: 2024-01-02
Updated: 2024-02-03
URL: https://EXAMPLE.com/paper
PDF: https://example.com/paper.pdf
Venue: ExampleConf
Topics: Machine Learning; AI
Citations: 17
Open Access: true
OA Status: gold
License: cc-by"""


def web_markdown(url: str = "https://example.test/web", abstract: str = "Agent result") -> str:
    return f"## Result\nURL: {url}\nAbstract: {abstract}\n"
