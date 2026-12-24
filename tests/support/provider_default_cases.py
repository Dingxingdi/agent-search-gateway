"""Former optional request fields, independent of production policies and example config."""

from dataclasses import dataclass

from tests.support.provider_option_cases import CASES, OperationCase, operation_keys

# The historical recipe is indexed by configuration section.
V9Key = tuple[str, str, str]


def v9_cases(key: V9Key) -> tuple[OperationCase, ...]:
    family, provider, operation = key
    interface = family if operation == "search" else operation
    samples = tuple(CASES[k] for k in operation_keys(provider, interface))
    assert len(samples) == (2 if provider == "baiduqianfan" else 1)
    return samples


@dataclass(frozen=True)
class V9Field:
    key: V9Key
    path: tuple[str, ...]
    former: object
    override: object
    toml_value: str


# The engine list triggered v9's limit but was never an implicit field itself.
OPEN_WEBSEARCH_ENGINES = V9Field(
    ("web", "open_websearch", "search"),
    ("engines",),
    ["bing", "duckduckgo"],
    ["custom_z", " custom_a ", "custom_z"],
    '["bing", "duckduckgo"]',
)


V9_FIELDS = (
    V9Field(("web", "brave", "search"), ("count",), 10, 3, "10"),
    V9Field(("web", "anysearch", "search"), ("max_results",), 10, 4, "10"),
    V9Field(("web", "keenable", "search"), ("max_results",), 10, 6, "10"),
    V9Field(("web", "langsearch", "search"), ("count",), 10, 5, "10"),
    V9Field(("web", "linkup", "fetch"), ("extractImages",), False, True, "false"),
    V9Field(("web", "youcom", "search"), ("count",), 10, 7, "10"),
    V9Field(("web", "nimble", "search"), ("max_results",), 10, 6, "10"),
    V9Field(("web", "nimble", "search"), ("search_depth",), "lite", "standard", '"lite"'),
    V9Field(("web", "context_dev", "search"), ("numResults",), 10, 4, "10"),
    V9Field(
        ("web", "context_dev", "fetch"), ("sharedParams", "mainContentOnly"), True, False, "true"
    ),
    V9Field(("web", "valyu", "search"), ("max_num_results",), 10, 6, "10"),
    V9Field(("web", "valyu", "search"), ("response_length",), 1000, 800, "1000"),
    V9Field(("academic", "valyu", "search"), ("max_num_results",), 10, 7, "10"),
    V9Field(("academic", "valyu", "search"), ("response_length",), 1000, 500, "1000"),
    V9Field(("web", "valyu", "fetch"), ("extract_effort",), "normal", "high", '"normal"'),
    V9Field(("web", "valyu", "fetch"), ("response_length",), "short", "long", '"short"'),
    V9Field(("web", "firecrawl", "search"), ("limit",), 10, 1, "10"),
    V9Field(("web", "firecrawl", "search"), ("highlights",), True, False, "true"),
    V9Field(("web", "firecrawl", "fetch"), ("formats",), ["markdown"], ["rawHtml"], '["markdown"]'),
    V9Field(("web", "firecrawl", "fetch"), ("parsers",), [], ["pdf"], "[]"),
    V9Field(("academic", "arxiv", "search"), ("max_results",), 10, 8, "10"),
    V9Field(
        ("academic", "arxiv", "search"), ("sortBy",), "relevance", "submittedDate", '"relevance"'
    ),
    V9Field(
        ("academic", "arxiv", "search"), ("sortOrder",), "descending", "ascending", '"descending"'
    ),
    V9Field(("academic", "semantic_scholar", "search"), ("limit",), 10, 5, "10"),
    V9Field(("academic", "openalex", "search"), ("per_page",), 10, 4, "10"),
    V9Field(("academic", "dblp", "search"), ("h",), 10, 3, "10"),
    V9Field(("academic", "crossref", "search"), ("rows",), 10, 7, "10"),
    V9Field(("academic", "crossref", "search"), ("sort",), "relevance", "published", '"relevance"'),
    V9Field(("academic", "crossref", "search"), ("order",), "desc", "asc", '"desc"'),
    V9Field(("academic", "core", "search"), ("limit",), 10, 8, "10"),
    V9Field(("academic", "core", "search"), ("offset",), 0, 12, "0"),
    V9Field(
        ("web", "baiduqianfan", "search"),
        ("web_search", "edition"),
        "standard",
        "pro",
        '"standard"',
    ),
    V9Field(
        ("web", "baiduqianfan", "search"),
        ("web_search", "resource_type_filter"),
        [
            {"type": "web", "top_k": 20},
            {"type": "image", "top_k": 10},
            {"type": "video", "top_k": 10},
        ],
        [{"type": "web", "top_k": 4}],
        '[{ type = "web", top_k = 20 }, { type = "image", top_k = 10 }, '
        '{ type = "video", top_k = 10 }]',
    ),
    V9Field(("web", "baiduqianfan", "search"), ("agentic_search", "count"), 10, 4, "10"),
    V9Field(("web", "open_websearch", "search"), ("limit",), 50, 7, "50"),
    V9Field(("web", "zenrows", "search"), ("mode",), "auto", "auto", '"auto"'),
    V9Field(("web", "zenrows", "fetch"), ("mode",), "auto", "auto", '"auto"'),
)
