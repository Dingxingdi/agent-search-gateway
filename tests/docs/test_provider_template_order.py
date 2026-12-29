"""Only the shipped examples require this layout. TOML users may choose another order."""

import re
import tomllib
from itertools import groupby
from pathlib import Path

import pytest

from agent_search_gateway.config import resolve_config
from agent_search_gateway.providers.native.registry import builtin_definitions
from tests.support.template_config import (
    assert_fresh_template,
    expected_template_instances,
    stub_environment,
)

_ROOT = Path(__file__).parents[2]
_TEMPLATE = _ROOT / "config.example.toml"
_LLM_EXAMPLES = ("openai_responses", "anthropic_messages", "gemini_interactions")


def _provider(name: str, count: int, prefix: str = "") -> list[str]:
    return [
        f"{prefix}[providers.{name}]",
        f"{prefix}[[providers.{name}.credentials]]",
        *[f"{prefix}[[providers.{name}.instances]]"] * count,
    ]


def _assert_layout(source: str) -> None:
    expected: list[str] = []
    rows = expected_template_instances(free_youcom=False)
    for name, group in groupby(rows, key=lambda row: row[0].provider):
        if name == "antigravity":
            break
        expected.extend(_provider(name, len(list(group))))
        if name == "youcom":
            expected.extend(
                [
                    "# BEGIN You.com free MCP replacement",
                    *_provider("youcom", 2, "# "),
                    "# END You.com free MCP replacement",
                ]
            )
    expected.append("# [[providers.openai_main.instances]]")
    for alias in _LLM_EXAMPLES:
        expected.extend([f"# BEGIN {alias}", *_provider(alias, 1, "# "), f"# END {alias}"])
    expected.extend(
        [
            *_provider("antigravity", 1),
            "[input_limits]",
            "[fetch]",
            "[fetch_llm]",
            "[[fetch_llm.providers]]",
            "# [fetch_llm.judge]",
            "# [[fetch_llm.judge.providers]]",
            "[retry]",
        ]
    )
    headers = re.findall(r"^(?:\[|# (?:\[|BEGIN |END )).*$", source, re.MULTILINE)
    assert headers == expected
    for header, comment in (
        ("[[providers.tavily.credentials]]", "# Development key."),
        ("[[providers.youcom.credentials]]", "# Self-serve REST Search and Contents"),
        ("[[providers.deepseek.credentials]]", "# To try Vercel AI Gateway"),
        ("[fetch]", "# Unlisted enabled Fetch instances"),
    ):
        assert f"{header}\n{comment}" in source
    for comment, header in (
        ("# Selecting both instances", "[[providers.zhihu.instances]]"),
        ("# To prefer a separate judge", "# [[providers.openai_main.instances]]"),
        ("# Install/authenticate agy", "[providers.antigravity]"),
        ("# Ready stage candidates", "[fetch_llm]"),
        ("# Uncomment this stage together", "# [fetch_llm.judge]"),
    ):
        assert re.search(rf"^{re.escape(comment)}.*\n{re.escape(header)}$", source, re.MULTILINE)


def test_provider_groups_and_member_tables_precede_consumers() -> None:
    _assert_layout(_TEMPLATE.read_text(encoding="utf-8"))
    assert_fresh_template(_TEMPLATE)


@pytest.mark.parametrize(
    "line",
    [
        "# Development key.",
        "# END anthropic_messages",
        "# [[fetch_llm.judge.providers]]",
        "# [[providers.openai_main.instances]]",
    ],
)
def test_layout_detects_misplaced_commented_lines(line: str) -> None:
    source = _TEMPLATE.read_text(encoding="utf-8")
    assert source.count(line) == 1
    broken = source.replace(line + "\n", "") + line + "\n"
    assert tomllib.loads(broken) == tomllib.loads(source)
    with pytest.raises(AssertionError):
        _assert_layout(broken)


def test_user_config_can_put_consumers_first() -> None:
    raw = tomllib.loads("""
[fetch_llm]
providers = [{ provider = "local", instance = "process" }]

[providers.local]
type = "llm"

[[providers.local.instances]]
name = "process"
interface = "processing"
protocol = "openai"
endpoint = "chat_completions"
model = "example"

[[providers.local.instances]]
name = "web"
interface = "web"
protocol = "openai"
endpoint = "chat_completions"
model = "example"

[[providers.local.credentials]]
api_url = "https://example.test"
api_key_env = "TEST_KEY"
""")
    config = resolve_config(raw, builtin_definitions(), stub_environment(raw))
    [provider] = config.providers
    assert config.fetch_llm.public_pool.keys == (provider.instances[0].key,)


def test_free_fragment_uses_the_same_provider_layout() -> None:
    source = (_ROOT / "config.youcom-free.fragment.toml").read_text(encoding="utf-8")
    guide = (_ROOT / "docs/youcom-free-mcp.md").read_text(encoding="utf-8")
    _, example, _ = guide.split("```", 2)
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    (quickstart,) = [
        block
        for block in re.findall(r"^```toml\n(.*?)^```", readme, re.M | re.S)
        if "[providers.youcom]" in block and "https://api.you.com/mcp/free" in block
    ]
    for block in (source, example, quickstart):
        assert re.findall(r"^\[.*$", block, re.MULTILINE) == _provider("youcom", 2)


@pytest.mark.parametrize(
    ("original", "changed"),
    [
        ("requests = 100, period_seconds = 60", "requests = 101, period_seconds = 60"),
        ("max_concurrency = 5", "max_concurrency = 6"),
        ("min_interval_seconds = 3", "min_interval_seconds = 4"),
        ("example_serp_zone", "wrong_zone"),
    ],
)
def test_template_rejects_credential_drift(tmp_path: Path, original: str, changed: str) -> None:
    source = _TEMPLATE.read_text(encoding="utf-8")
    assert original in source
    copy = tmp_path / "changed.toml"
    copy.write_text(source.replace(original, changed, 1), encoding="utf-8")
    with pytest.raises(AssertionError):
        assert_fresh_template(copy)
