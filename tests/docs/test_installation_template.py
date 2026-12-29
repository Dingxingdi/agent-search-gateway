"""Run the README's exact Python heredoc with isolated home, CLI and HTTPS responses."""

import os
import re
import subprocess
import tempfile
import urllib.request
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest

import agent_search_gateway
from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.template_config import assert_fresh_template

_ROOT = Path(__file__).parents[2]
_VERSION = agent_search_gateway.__version__
_TEMPLATE = (_ROOT / "config.example.toml").read_bytes()
_RAW = "https://raw.githubusercontent.com/Dingxingdi/agent-search-gateway/refs/tags"


def _template_script() -> str:
    guide = (_ROOT / "README.md").read_text(encoding="utf-8")
    matches = re.findall(r"```bash\npython3 - <<'PY'\n(.*?)\nPY\n```", guide, re.S)
    assert len(matches) == 1, "Expected one executable version-matched configuration example"
    script: str = matches[0]
    return script


def _run() -> None:
    exec(compile(_template_script(), "README.md", "exec"), {})


class _Response(BytesIO):
    def __init__(
        self, data: bytes, *, length: int | None = None, status: int = 200, chunked: bool = True
    ):
        super().__init__(data)
        self.headers = {"Content-Length": str(length)} if length is not None else {}
        self.chunked = length is None and chunked
        self.status = status


def _project(version: str = _VERSION, name: str = "agent-search-gateway") -> _Response:
    return _Response(f'[project]\nname="{name}"\nversion="{version}"\n'.encode())


@pytest.fixture
def destination(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    return RuntimePaths.from_home(tmp_path).config_file


@pytest.fixture(autouse=True)
def cli(monkeypatch: pytest.MonkeyPatch) -> Mock:
    command = Mock(return_value=f"agent-search-gateway {_VERSION}\n")
    monkeypatch.setattr(subprocess, "check_output", command)
    return command


@pytest.fixture(autouse=True)
def download(monkeypatch: pytest.MonkeyPatch) -> Mock:
    request = Mock(side_effect=[_project(), _Response(_TEMPLATE)])
    monkeypatch.setattr(urllib.request, "urlopen", request)
    return request


@pytest.mark.parametrize(
    ("version", "tag"),
    [
        ("0.29.0", "v0.29.0"),
        ("0.29.0rc0", "v0.29.0-rc.0"),
        ("0.29.0a14", "v0.29.0-pre.14"),
    ],
)
def test_installs_matching_candidate_template(
    destination: Path,
    cli: Mock,
    download: Mock,
    version: str,
    tag: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli.return_value = f"agent-search-gateway {version}\n"
    template = _TEMPLATE.replace(
        f"agent-search-gateway_{_VERSION}".encode(), f"agent-search-gateway_{version}".encode()
    )
    download.side_effect = [_project(version), _Response(template, length=len(template))]
    _run()
    assert cli.call_args.args[0] == ["agent-search-gateway", "--version"]
    assert [call.args[0] for call in download.call_args_list] == [
        f"{_RAW}/{tag}/pyproject.toml",
        f"{_RAW}/{tag}/config.example.toml",
    ]
    assert list(destination.parent.iterdir()) == [destination]
    assert destination.read_bytes() == template
    monkeypatch.setattr(agent_search_gateway, "__version__", version)
    assert_fresh_template(destination)


@pytest.mark.parametrize(
    "setting",
    [
        'command = "agy"',
        "timeout_seconds = 300",
        "pass_env = []",
        "max_concurrency = 1",
        "min_interval_seconds = 2",
        "rate_limits = [{ requests = 2, period_seconds = 60 }]",
    ],
)
def test_installer_rejects_agent_root_settings_before_creating_config(
    destination: Path, download: Mock, setting: str
) -> None:
    header = b"[providers.antigravity]"
    candidate = _TEMPLATE.replace(header, header + b"\n" + setting.encode(), 1)
    assert candidate != _TEMPLATE and b"[[providers.antigravity.credentials]]" in candidate
    download.side_effect = [_project(), _Response(candidate)]
    with pytest.raises(ValueError, match="Agent"):
        _run()
    assert download.call_count == 2
    assert not os.path.lexists(destination)


def test_installer_rejects_wrong_dblp_release(destination: Path, download: Mock) -> None:
    stale = _TEMPLATE.replace(
        f"agent-search-gateway_{_VERSION}".encode(), b"agent-search-gateway_0.28.0"
    )
    assert stale != _TEMPLATE
    download.side_effect = [_project(), _Response(stale)]
    with pytest.raises(ValueError, match="DBLP"):
        _run()
    assert not os.path.lexists(destination)


def test_installer_rejects_version_matched_pre_instance_template(
    destination: Path, cli: Mock, download: Mock
) -> None:
    # Keep the old interface tables independent of the checkout's candidate template.
    legacy = b"""
[providers.tavily]
web.enabled = true
fetch.enabled = true

[[providers.tavily.credentials]]
api_url = "https://tavily.example.org"

[providers.openai_main]
type = "llm"
protocol = "openai"
api_endpoint = "chat_completions"

[[providers.openai_main.credentials]]
api_url = "https://openai.example.org"

[providers.openai_main.web]
enabled = true
model = "gpt-4o-mini"

[[fetch_llm.providers]]
provider = "openai_main"
model = "gpt-4o-mini"

[retry]
max_attempts = 3
base_delay_seconds = 0.25
max_delay_seconds = 2.0
request_timeout_seconds = 180.0
"""
    cli.return_value = "agent-search-gateway 11.2.0\n"
    download.side_effect = [_project("11.2.0"), _Response(legacy, length=len(legacy))]
    with pytest.raises(ValueError, match="Obsolete provider interface"):
        _run()
    assert [call.args[0] for call in download.call_args_list] == [
        f"{_RAW}/v11.2.0/pyproject.toml",
        f"{_RAW}/v11.2.0/config.example.toml",
    ]
    assert not destination.parent.exists() or not list(destination.parent.iterdir())


@pytest.mark.parametrize(
    ("provider", "reason"),
    [
        ("tavily", "Obsolete endpoint array"),
        ("openai_main", "Obsolete provider settings"),
    ],
)
def test_installer_rejects_previous_instance_template(
    destination: Path, cli: Mock, download: Mock, provider: str, reason: str
) -> None:
    legacy = (_ROOT / "tests/fixtures/instance_config/legacy.toml").read_bytes()
    template = legacy[legacy.index(f"[providers.{provider}]".encode()) :]
    if provider == "openai_main":
        # Neither Native arrays nor api_endpoint may mask a provider-level protocol.
        template = template.replace(b'api_endpoint = "chat_completions"\n', b"", 1)
        assert b'protocol = "openai"' in template and b"api_endpoint" not in template
    cli.return_value = "agent-search-gateway 0.28.0\n"
    download.side_effect = [_project("0.28.0"), _Response(template, length=len(template))]
    with pytest.raises(ValueError) as exc:
        _run()
    assert exc.type is ValueError and exc.value.args == (reason,)
    assert [call.args[0] for call in download.call_args_list] == [
        f"{_RAW}/v0.28.0/pyproject.toml",
        f"{_RAW}/v0.28.0/config.example.toml",
    ]
    assert not destination.parent.exists() or not list(destination.parent.iterdir())


def test_installer_accepts_omitted_enabled_flags(destination: Path, download: Mock) -> None:
    candidate = _TEMPLATE.replace(b"\nenabled = true\n", b"\n")
    assert candidate != _TEMPLATE
    download.side_effect = [_project(), _Response(candidate)]
    _run()
    assert destination.read_bytes() == candidate


@pytest.mark.parametrize(
    "declaration",
    [
        '[[providers.antigravity.instances]]\ninterface = "processing"',
        '[[providers.tavily.instances]]\ninterface = "processing"\nendpoint = "search"',
        '[[providers.tavily.instances]]\ninterface = "fetch"\nendpoint = "search"',
        '[[providers.tavily.instances]]\ninterface = "web"\nendpoint = "extract"',
        '[[providers.tavily.instances]]\ninterface = "web"\nendpoint = "unknown"',
        '[providers.relay]\ntype = "llm"\n[[providers.relay.instances]]\n'
        'interface = "processing"\nprotocol = "anthropic"\nendpoint = "responses"',
    ],
    ids=["agent", "native", "search-fetch", "extract-web", "unknown-endpoint", "llm"],
)
def test_installer_rejects_invalid_disabled_combinations(
    destination: Path, download: Mock, declaration: str
) -> None:
    candidate = _TEMPLATE + f'\n{declaration}\nname = "stage"\nenabled = false\n'.encode()
    download.side_effect = [_project(), _Response(candidate)]
    with pytest.raises(ValueError):
        _run()
    assert not os.path.lexists(destination)


@pytest.mark.parametrize("provider", ["tavily", "antigravity"])
def test_installer_rejects_builtin_provider_type(
    destination: Path, download: Mock, provider: str
) -> None:
    header = f"[providers.{provider}]".encode()
    candidate = _TEMPLATE.replace(header, header + b'\ntype = "native"', 1)
    assert candidate != _TEMPLATE
    download.side_effect = [_project(), _Response(candidate)]
    with pytest.raises(ValueError):
        _run()
    assert not os.path.lexists(destination)


def test_installer_rejects_legacy_provider_roots(destination: Path, download: Mock) -> None:
    download.side_effect = [_project(), _Response(b"[web_providers.tavily]")]
    with pytest.raises(ValueError, match="Obsolete provider settings"):
        _run()
    assert download.call_count == 2
    assert not destination.parent.exists() or not list(destination.parent.iterdir())


@pytest.mark.parametrize(
    "version",
    [
        "7.1.0.dev1",
        "7.1.0.post1",
        "7.1.0+local",
        "7.1.0b1",
        "1!7.1.0",
        "07.1.0",
        "7.01.0",
        "7.1.00",
        "7.1.0rc01",
        "7.1.0a00",
        "7.1.0\nother",
    ],
)
def test_unsupported_versions_never_guess_a_tag(
    destination: Path, cli: Mock, download: Mock, version: str
) -> None:
    cli.return_value = f"agent-search-gateway {version}\n"
    with pytest.raises(ValueError):
        _run()
    download.assert_not_called()
    assert not os.path.lexists(destination)


@pytest.mark.parametrize("symlink", [True, False])
def test_existing_config_skips_cli_and_download(
    destination: Path, cli: Mock, download: Mock, symlink: bool
) -> None:
    original = (_ROOT / "tests/fixtures/instance_config/legacy.toml").read_bytes()
    destination.parent.mkdir(parents=True)
    if symlink:
        destination.symlink_to("absent")
    else:
        destination.write_bytes(original)
    _run()
    cli.assert_not_called()
    download.assert_not_called()
    if symlink:
        assert destination.readlink() == Path("absent") and not destination.exists()
    else:
        assert destination.read_bytes() == original


@pytest.mark.parametrize(
    "metadata",
    [_project("7.1.1"), _project(name="other"), _Response(b"[project"), _Response(b"project=0")],
)
def test_rejects_wrong_package_before_template_download(
    destination: Path, download: Mock, metadata: _Response
) -> None:
    download.side_effect = [metadata]
    with pytest.raises(ValueError):
        _run()
    assert download.call_count == 1
    assert not os.path.lexists(destination)


@pytest.mark.parametrize(
    ("source", "replacement"),
    [
        (b"[[providers.antigravity.credentials]]", b"[[other.credentials]]"),
        (b'command = "agy"', b'command = "agy --flag"'),
        (b"pass_env = []", b'pass_env = ["PRIVATE"]'),
        (
            b'[[providers.zenrows.instances]]\nendpoint = "fetch"',
            b'[[providers.zenrows.instances]]\nendpoint = "scrape"',
        ),
        (
            b'name = "web_search"\ninterface = "web"\nendpoint = "search"',
            b'name = "web_search"\ninterface = "web"\nendpoint = "web_search"',
        ),
        (
            b"# extra_body.limit = 10\n\n[[providers.context_dev.instances]]",
            b"extra_body.numResults = 10\n\n[[providers.context_dev.instances]]",
        ),
        (b"https://api.nimbleway.com", b"https://sdk.nimbleway.com"),
        (b"[[providers.tavily.instances]]", b"[[other.instances]]"),
        (b"[[providers.tavily.instances]]", b"[[providers.tavily.search]]"),
        (b'name = "search"', b'name = "different"'),
        (b'endpoint = "search"\nenabled = true', b'endpoint = "search"\nenabled = false'),
        (b'interface = "web"\nendpoint = "search"', b'interface = "fetch"\nendpoint = "search"'),
        (b'endpoint = "search"', b'endpoint = "extract"'),
        (b'endpoint = "search"', b'api_endpoint = "search"'),
        (b'name = "search"', b""),
        (b'interface = "web"', b""),
        (b"enabled = true", b"enabled = 1"),
        (b"[providers.openai_main]", b'[providers.openai_main]\nprotocol = "openai"'),
        (b"[providers.openai_main]", b'[providers.openai_main]\napi_endpoint = "chat_completions"'),
        (b'protocol = "openai"', b""),
        (b'endpoint = "chat_completions"', b'endpoint = "messages"'),
        (b'endpoint = "chat_completions"', b'api_endpoint = "chat_completions"'),
        (b"[[providers.tavily.credentials]]", b"[[other.credentials]]"),
        (b"[[providers.openai_main.credentials]]", b"[[other.credentials]]"),
        (b'interface = "web"\nenabled = true\nmodel', b'interface = "web"\nenabled = false\nmodel'),
        (b'interface = "processing"\nenabled = true', b'interface = "processing"\nenabled = false'),
        (
            b'interface = "processing"\nenabled = true\nmodel = "gpt-4o-mini"',
            b'interface = "processing"\nenabled = true',
        ),
        (b'name = "processing"', b'name = "different"'),
        (b'name = "processing"', b'name = "web"'),
        (b'name = "processing"', b""),
        (b'instance = "processing"', b'instance = "web"'),
        (b'instance = "processing"', b'instance = "missing"'),
        (b'instance = "processing"', b'model = "gpt-4o-mini"'),
        (b'instance = "processing"', b'instance = "processing"\nextra_body = {}'),
        (b'instance = "processing"', b'instance = "processing"\nmodel = "gpt-4o-mini"'),
        (b'provider = "openai_main"\ninstance', b'provider = "other"\ninstance'),
        (b"[fetch_llm]", b'[fetch_llm]\nmodel = "legacy"'),
        (b"[providers.openai_main]", b'[providers.openai_main]\nmodel = "legacy"'),
        (b"max_attempts = 3", b"max_attempts = 0"),
        (b"base_delay_seconds = 0.25", b"base_delay_seconds = nan"),
    ],
)
def test_installer_validates_instance_template(
    destination: Path,
    download: Mock,
    source: bytes,
    replacement: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    temporary = Mock(wraps=tempfile.NamedTemporaryFile)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", temporary)
    assert source in _TEMPLATE
    download.side_effect = [_project(), _Response(_TEMPLATE.replace(source, replacement, 1))]
    with pytest.raises(ValueError):
        _run()
    assert download.call_count == 2
    temporary.assert_not_called()
    assert not destination.parent.exists() or not list(destination.parent.iterdir())


def test_installer_accepts_consumers_before_provider_tables(
    destination: Path, download: Mock
) -> None:
    providers, consumers = _TEMPLATE.split(b"\n[input_limits]\n")
    candidate = b"[input_limits]\n" + consumers + b"\n" + providers
    assert candidate != _TEMPLATE
    download.side_effect = [_project(), _Response(candidate)]
    _run()
    assert destination.read_bytes() == candidate
    assert_fresh_template(destination)


def test_installer_resolves_explicit_processing_name(destination: Path, download: Mock) -> None:
    candidate = _TEMPLATE.replace(b'name = "processing"', b'name = "clean"', 1).replace(
        b'instance = "processing"', b'instance = "clean"', 1
    )
    assert b'name = "clean"' in candidate and b'instance = "clean"' in candidate
    download.side_effect = [_project(), _Response(candidate)]
    _run()
    assert destination.read_bytes() == candidate


@pytest.mark.parametrize(
    "failure",
    [
        OSError("network unavailable"),
        KeyboardInterrupt(),
        _Response(_TEMPLATE, status=206),
        _Response(_TEMPLATE, length=len(_TEMPLATE) + 1),
        _Response(b"[invalid"),
        _Response(_TEMPLATE.split(b"[retry]")[0]),
        _Response(_TEMPLATE.split(b"request_timeout_seconds = 180.0")[0]),
        _Response(
            _TEMPLATE.split(b"request_timeout_seconds = 180.0")[0] + b"request_timeout_seconds = 1",
            chunked=False,
        ),
        _Response(_TEMPLATE.replace(b"[[fetch_llm.providers]]", b"[[other.providers]]")),
        _Response(_TEMPLATE.replace(b'type = "llm"', b"", 1)),
        _Response(_TEMPLATE.replace(b"providers.tavily", b"providers.missing_tavily")),
        _Response(_TEMPLATE.replace(b'model = "gpt-4o-mini"', b'model = " "', 1)),
        _Response(_TEMPLATE.replace(b'model = "gpt-4o-mini"', b"model = 1", 1)),
        _Response(_TEMPLATE.replace(b'model = "gpt-4o-mini"', b"", 1)),
        _Response(_TEMPLATE + b"\n[providers.tavily.web]\nenabled = true\n"),
        _Response(
            _TEMPLATE
            + b"\n[[fetch_llm.judge.providers]]\nprovider = 'openai_main'\ninstance = 'web'\n"
        ),
        _Response(_TEMPLATE + b"\n[[search_llm.providers]]\n"),
        _Response(_TEMPLATE + b"\n[[search_agent.providers]]\n"),
        _Response(_TEMPLATE.replace(b"[providers.", b"[other_providers.")),
        *(
            _Response(_TEMPLATE + f"\n[{root}]\n".encode())
            for root in (
                "web_providers",
                "academic_providers",
                "oa_resolvers",
                "llm_providers",
                "agent_providers",
                "global_default_llm",
            )
        ),
        _Response(_TEMPLATE.replace(b"max_attempts = 3", b"max_attempts = []")),
    ],
)
def test_failed_download_cannot_install_partial_config(
    destination: Path, download: Mock, failure: BaseException | _Response
) -> None:
    download.side_effect = [_project(), failure]
    with pytest.raises((OSError, ValueError, KeyboardInterrupt)):
        _run()
    assert download.call_count == 2
    assert not destination.parent.exists() or not list(destination.parent.iterdir())


def test_partial_write_is_cleaned_up(destination: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    destination.parent.mkdir(parents=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
        write = temporary.write

        def partial(data: bytes) -> int:
            write(data[:10])
            raise OSError("disk full")

        monkeypatch.setattr(temporary, "write", partial)
        monkeypatch.setattr(tempfile, "NamedTemporaryFile", Mock(return_value=temporary))
        with pytest.raises(OSError, match="disk full"):
            _run()
    assert temporary.closed and not Path(temporary.name).exists()
    assert not os.path.lexists(destination)


@pytest.mark.parametrize("race", [True, False])
def test_link_only_after_complete_write_and_preserve_competitor(
    destination: Path, monkeypatch: pytest.MonkeyPatch, race: bool
) -> None:
    destination.parent.mkdir(parents=True)
    unrelated = destination.with_name("other.tmp")
    unrelated.write_bytes(b"unrelated")
    link = os.link

    def compete(source: Path, target: Path) -> None:
        assert Path(target) == destination and not os.path.lexists(destination)
        assert Path(source).parent == destination.parent
        assert Path(source).read_bytes() == _TEMPLATE
        if not race:
            raise OSError("no hard links")
        destination.write_bytes(b"winner")
        link(source, target)

    monkeypatch.setattr(os, "link", compete)
    if race:
        _run()
        assert destination.read_bytes() == b"winner"
    else:
        with pytest.raises(OSError, match="no hard links"):
            _run()
        assert not os.path.lexists(destination)
    assert unrelated.read_bytes() == b"unrelated"
    assert set(destination.parent.iterdir()) == ({unrelated, destination} if race else {unrelated})
