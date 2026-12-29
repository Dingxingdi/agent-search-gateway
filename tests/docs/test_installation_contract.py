import re
from pathlib import Path

import pytest

from scripts.release_migration.manifest import load_manifest
from tests.support import installation_smoke

_ROOT = Path(__file__).parents[2]


def _check_official_pins() -> None:
    rows = {row.target_tag: row for row in load_manifest()}
    versions = ("0.18.0", "0.19.0")
    for version in versions:
        row = rows[f"v{version}"]
        assert installation_smoke._COMMITS.get(version) == row.target_commit, row.target_tag
        assert installation_smoke._TAG_OIDS.get(version) == row.target_oid, row.target_tag
    assert installation_smoke._COMMITS.keys() == set(versions)
    assert installation_smoke._TAG_OIDS.keys() == set(versions)


def test_sdist_matrix_covers_base_and_mcp_with_migrated_tags() -> None:
    import subprocess
    import sys

    _check_official_pins()
    path = "tests/integration/test_installation_smoke.py"
    collected = subprocess.check_output(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", path],
        cwd=_ROOT,
        env={"WEB_SEARCH_RUN_INTEGRATION": "0", "ASG_RUN_INSTALLATION_SMOKE": "0"},
        text=True,
        timeout=30,
    )
    prefix = f"{path}::"
    names = [
        line.removeprefix(prefix) for line in collected.splitlines() if line.startswith(prefix)
    ]
    candidates = [
        f"test_candidate_{source}[{mode}]"
        for source in ("wheel", "sdist", "checkout")
        for mode in ("base", "mcp")
    ]
    expected = [
        *candidates,
        "test_candidate_template_install",
        "test_official_tag_upgrade_and_uninstall",
        "test_official_legacy_template_is_rejected",
    ]
    assert sorted(names) == sorted(expected)


@pytest.mark.parametrize("source", ["wheel", "sdist", "checkout"])
@pytest.mark.parametrize("mode", ["base", "mcp"])
def test_candidate_checks_installed_source_and_mode(
    source: str, mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import runpy
    from unittest.mock import Mock

    smoke = runpy.run_path(str(_ROOT / "tests/integration/test_installation_smoke.py"))
    tool = installation_smoke.Installation(tmp_path, tmp_path / "uv")
    wheel, sdist = tmp_path / "candidate.whl", tmp_path / "candidate.tar.gz"
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setattr(type(tool), "copy_checkout", lambda self: checkout)
    run, install, check = Mock(), Mock(), Mock()
    monkeypatch.setattr(type(tool), "run", run)
    monkeypatch.setattr(type(tool), "install", install)
    monkeypatch.setattr(type(tool), "check", check)
    test = smoke[f"test_candidate_{source}"]
    args = (tool, mode) if source == "checkout" else (tool, (wheel, sdist), mode)
    origin = {"wheel": wheel, "sdist": sdist, "checkout": checkout}[source]
    kind = "dir_info" if source == "checkout" else "archive_info"
    run.return_value = json.dumps({"url": (tmp_path / "other").as_uri(), kind: {}})
    with pytest.raises(AssertionError, match="source"):
        test(*args)

    install.reset_mock()
    check.reset_mock()
    run.reset_mock()
    run.return_value = json.dumps({"url": origin.as_uri(), kind: {}})
    test(*args)
    extra = "[mcp]" if mode == "mcp" else ""
    if source == "checkout":
        install.assert_called_once_with(f".{extra}", cwd=checkout)
    else:
        install.assert_called_once_with(f"agent-search-gateway{extra} @ {origin.as_uri()}")
    check.assert_called_once_with(installation_smoke.VERSION, mcp=mode == "mcp")
    assert [call.args[0] for call in run.call_args_list] == [tool.python, tool.python]
    run.assert_called_with(
        tool.python,
        "-I",
        _ROOT / "tests/mcp/wheel_smoke.py",
        "--mode",
        mode,
        "--bin-dir",
        tool.bin_dir,
    )


def test_candidate_template_uses_checkout_without_querying_tags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import runpy
    import subprocess
    import urllib.request
    from contextlib import redirect_stdout
    from io import StringIO
    from unittest.mock import Mock

    smoke = runpy.run_path(str(_ROOT / "tests/integration/test_installation_smoke.py"))
    tool = installation_smoke.Installation(tmp_path, tmp_path / "uv")
    monkeypatch.setenv("HOME", str(tmp_path))
    cli = Mock(return_value=f"agent-search-gateway {installation_smoke.VERSION}\n")
    monkeypatch.setattr(subprocess, "check_output", cli)
    download = Mock(side_effect=AssertionError("candidate requested a remote tag"))
    monkeypatch.setattr(urllib.request, "urlopen", download)

    def local_probe(python: Path, isolated: str, flag: str, script: str) -> str:
        assert (python, isolated, flag) == (tool.python, "-I", "-c")
        with redirect_stdout(StringIO()) as output:
            exec(script, {})
        return output.getvalue()

    run = Mock(side_effect=local_probe)
    monkeypatch.setattr(type(tool), "run", run)
    monkeypatch.setattr(type(tool), "install_candidate", Mock())
    monkeypatch.setattr(type(tool), "uninstall", Mock())
    smoke["test_candidate_template_install"](tool, (tmp_path / "candidate.whl", tmp_path / "sdist"))
    run.assert_called_once()
    cli.assert_called_once_with(["agent-search-gateway", "--version"], text=True)
    download.assert_not_called()


def test_official_installation_pins_use_migrated_commits() -> None:
    _check_official_pins()


@pytest.mark.parametrize("version", ["0.18.0", "0.19.0"])
@pytest.mark.parametrize("empty", [False, True])
def test_official_installation_pin_mismatch_names_tag(
    version: str, empty: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = next(row for row in load_manifest() if row.target_tag == f"v{version}")
    monkeypatch.setitem(installation_smoke._COMMITS, version, "" if empty else row.source_commit)
    with pytest.raises(AssertionError, match=re.escape(row.target_tag)):
        _check_official_pins()


def test_official_installation_requires_annotated_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    version = "0.18.0"
    tool = installation_smoke.Installation(tmp_path, tmp_path / "uv")
    oid = installation_smoke._TAG_OIDS[version]
    commit = installation_smoke._COMMITS[version]
    ref = f"refs/tags/v{version}"
    peeled = f"{ref}^{{}}"
    run = Mock()
    install = Mock()
    monkeypatch.setattr(type(tool), "run", run)
    monkeypatch.setattr(type(tool), "install", install)
    monkeypatch.setattr(type(tool), "check_tag", Mock())
    for invalid in (
        f"{commit}\t{peeled}\n",
        f"{'1' * 40}\t{ref}\n{commit}\t{peeled}\n",
        f"{oid}\t{ref}\n{'2' * 40}\t{peeled}\n",
    ):
        run.return_value = invalid
        with pytest.raises(AssertionError, match=re.escape(version)):
            tool.install_tag(version, mcp=False)
    install.assert_not_called()

    run.return_value = f"{oid}\t{ref}\n{commit}\t{peeled}\n"
    tool.install_tag(version, mcp=False)
    run.assert_called_with("git", "ls-remote", installation_smoke._REPO, ref, peeled)
    install.assert_called_once()


@pytest.mark.parametrize("version", ["0.18.0", "0.19.0"])
def test_official_template_rejection_requires_pinned_download(
    version: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import runpy
    import subprocess
    import urllib.request
    from unittest.mock import Mock

    smoke = runpy.run_path(str(_ROOT / "tests/integration/test_installation_smoke.py"))
    docs = runpy.run_path(str(_ROOT / "tests/docs/test_installation_template.py"))
    expected = b"[web_providers.tavily]\n"
    probe = smoke["_official_template_script"](version, expected)
    monkeypatch.setenv("HOME", str(tmp_path))
    cli = Mock(return_value=f"{installation_smoke.NAME} {version}\n")
    monkeypatch.setattr(subprocess, "check_output", cli)
    download = Mock()
    monkeypatch.setattr(urllib.request, "urlopen", download)
    download.side_effect = [docs["_project"](version), docs["_Response"](expected + b"# changed")]
    with pytest.raises(AssertionError, match="config.example.toml"):
        exec(probe, {})
    download.side_effect = [docs["_project"](version), OSError("network")]
    with pytest.raises(OSError, match="network"):
        exec(probe, {})
    for invalid in (docs["_project"](version, name="other"), docs["_project"]("0.28.0")):
        download.side_effect = [invalid]
        with pytest.raises(ValueError, match="does not declare"):
            exec(probe, {})
    # Even a matching exception from the network cannot stand in for a parsed template.
    download.side_effect = [docs["_project"](version), ValueError("Obsolete provider settings")]
    with pytest.raises(AssertionError):
        exec(probe, {})
    wrong_format = b"[[providers.tavily.search]]\n"
    download.side_effect = [docs["_project"](version), docs["_Response"](wrong_format)]
    with pytest.raises(ValueError, match="Obsolete endpoint array"):
        exec(smoke["_official_template_script"](version, wrong_format), {})

    download.reset_mock()
    download.side_effect = [docs["_project"](version), docs["_Response"](expected)]
    exec(probe, {})
    root = f"https://raw.githubusercontent.com/Dingxingdi/agent-search-gateway/refs/tags/v{version}"
    assert [call.args[0] for call in download.call_args_list] == [
        f"{root}/pyproject.toml",
        f"{root}/config.example.toml",
    ]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("failure", "category"),
    [
        ("network", "network"),
        ("missing", "missing object"),
        ("project", "identity"),
        ("bytes", "identity"),
        ("incomplete", "network"),
        ("format", "format"),
        ("unexpected", "unknown"),
        ("legacy", None),
    ],
)
def test_official_template_probe_reports_safe_failures(
    failure: str, category: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import runpy
    import sys

    smoke = runpy.run_path(str(_ROOT / "tests/integration/test_installation_smoke.py"))
    version = "0.18.0"
    check = smoke["_run_official_template_probe"]
    template = b"[[providers.tavily.search]]\n" if failure == "format" else b"[web_providers]\n"

    name = "other" if failure == "project" else "agent-search-gateway"
    project = f'[project]\nname="{name}"\nversion="{version}"'.encode()
    prelude = f"""
import subprocess, sys, urllib.request
from io import BytesIO
from urllib.error import HTTPError

print("private stdout")
print("private stderr", file=sys.stderr)
subprocess.check_output = lambda *a, **kw: "agent-search-gateway {version}"
def download(url, *, timeout):
    if url.endswith("/pyproject.toml"):
        data = {project!r}
    elif {failure!r} == "network":
        raise OSError("private network detail")
    elif {failure!r} == "missing":
        raise HTTPError(url, 404, "private reason", {{}}, None)
    elif {failure!r} == "unexpected":
        raise SystemExit(47)
    else:
        data = b"changed" if {failure!r} == "bytes" else {template!r}
    response = BytesIO(data)
    response.status = 200
    length = len(data) + int({failure!r} == "incomplete")
    response.headers = {{"Content-Length": str(length)}}
    return response

urllib.request.urlopen = download
"""
    script = prelude + smoke["_official_template_script"](version, template)
    tool = installation_smoke.Installation(tmp_path, tmp_path / "uv")
    monkeypatch.setattr(type(tool), "python", Path(sys.executable))
    if category is None:
        check(tool, version, script)
    else:
        with pytest.raises(AssertionError) as exc:
            check(tool, version, script)
        if category == "unknown":
            assert str(exc.value) == f"{tool.python.name} exited 47"
        else:
            assert str(exc.value) == f"official template v{version}: {category}"
    assert not list(tmp_path.iterdir())


def _section(document: str, heading: str) -> str:
    match = re.search(rf"^{re.escape(heading)}$", document, re.MULTILINE)
    assert match, f"Missing documentation section: {heading}"
    level = len(heading.split()[0])
    return re.split(rf"^#{{1,{level}}} ", document[match.end() :], maxsplit=1, flags=re.M)[0]


def test_installation_sources_and_extras() -> None:
    installation = _section((_ROOT / "README.md").read_text(encoding="utf-8"), "## Installation")
    assert "after verified publication" in installation.lower()
    assert "agent-search-gateway==7.1.0" not in installation
    version = installation_smoke.VERSION
    git = f"git+https://github.com/Dingxingdi/agent-search-gateway.git@v{version}"
    for extra in ("", "[mcp]"):
        name = f"agent-search-gateway{extra}"
        assert f"uv tool install '{name} @ {git}'" in installation
        assert f"uv tool install '{name}==<published PEP 440 version>'" in installation
        requirement = f"'{name}'" if extra else name
        assert f"uv tool install {requirement}`" in installation
    for suffix in ("-py3-none-any.whl", ".tar.gz"):
        filename = f"agent_search_gateway-{version}{suffix}"
        assert f"uv tool install ./{filename}" in installation
        requirement = f"agent-search-gateway[mcp] @ file://$PWD/{filename}"
        assert f'uv tool install "{requirement}"' in installation
    assert "agent-search-gateway-mcp --help" in installation
    assert "MCP SDK" in installation


def test_source_aware_upgrade_and_removal() -> None:
    guide = _prose((_ROOT / "README.md").read_text(encoding="utf-8"), "### Upgrade or uninstall")
    for term in (
        "uv tool upgrade agent-search-gateway",
        "version constraint",
        "source",
        "new tag",
        "uv tool install '<complete new requirement>'",
        "uv tool install --upgrade 'agent-search-gateway[mcp]'",
        "uv tool uninstall agent-search-gateway",
        "configuration",
        "results",
        "restart",
        "OA cache",
        "no TTL",
    ):
        assert term in guide
    assert guide.index("agent-search-gateway stop") < guide.index("uv tool upgrade")
    assert guide.index("agent-search-gateway stop") < guide.index("uv tool uninstall")


def test_installation_routes_existing_users_to_safe_migration() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    install = _section(readme, "### Version-matched configuration")
    assert "v0.28.0" in install and "endpoint arrays" in install
    assert "/blob/19d01878b82f01f9b7b0af30f4222c50a4719970/README.md#" in install
    assert "#provider-configuration-migration" in install.split("```bash", 1)[0]
    assert "omitted `enabled`" in install and "`enabled = false`" in install
    migration = _section(readme, "### Provider configuration migration")
    for provider, fields in {
        "ZenRows": ('endpoint = "scrape"', 'endpoint = "fetch"'),
        "Context.dev": ('endpoint = "web_search"', 'endpoint = "search"', "numResults", "limit"),
        "Nimble": ("sdk.nimbleway.com", "https://api.nimbleway.com"),
    }.items():
        assert any(
            provider in row and all(field in row for field in fields)
            for row in migration.splitlines()
        ), provider
    assert migration.index("Back up") < migration.index("asg doctor") < migration.index("asg start")
    rollback = migration.partition("Roll back")[2]
    assert "saved package" in rollback and "original configuration" in rollback
    assert "MCP" in rollback and "CLI" in rollback
    for path in ("docs/public-interface.md", "docs/site/index.html", "docs/youcom-free-mcp.md"):
        document = (_ROOT / path).read_text(encoding="utf-8")
        assert "README.md#provider-configuration-migration" in document, path
        assert "enabled = false" in document and "Agent" in document, path
    policy = (_ROOT / "docs/public-interface.md").read_text(encoding="utf-8")
    assert "README.md#mixed-protocols-in-one-pool" in policy
    rates = (_ROOT / "docs/provider-rate-limits.md").read_text(encoding="utf-8")
    assert "omitting `interface` in the configuration selects one default" not in rates
    release = (_ROOT / "RELEASING.md").read_text(encoding="utf-8")
    assert "providers.dblp.instances" in release and 'endpoint = "search_publ"' in release
    assert "providers.dblp.search_publ" not in release
    assert 'interface = "academic"' in release and "does not publish" in release
    assert "v0.29.0" in release and "Unreleased" in release and "uv.lock" in release


def test_site_and_release_guides_link_to_tested_installation() -> None:
    site = (_ROOT / "docs/site/index.html").read_text(encoding="utf-8")
    assert "/main/config.example.toml" not in site
    version = installation_smoke.VERSION
    assert f"git clone --branch v{version} " in site
    assert "after verified publication" in site.lower()
    assert "asg --version" in site
    assert "README.md" in site and "config.example.toml" in site
    assert "/blob/v12.0.0/" not in site and f"/blob/v{version}/" not in site
    assert site.index("The v0.27.0 CLI rejects this syntax") < site.index("&quot;deep&quot;")
    assert "agent-search-gateway#version-matched-configuration" in site
    assert "agent-search-gateway#installation" in site
    for path in ("README.md", "docs/site/index.html"):
        document = (_ROOT / path).read_text(encoding="utf-8")
        assert "uv tool install ." in document
        assert "uv tool install '.[mcp]'" in document
        assert "PyPI" in document and f"v{version}" in document
    assert "README.md#version-matched-configuration" in (_ROOT / "RELEASING.md").read_text()
    settings = (_ROOT / "docs/maintainers/repository-settings.md").read_text()
    assert "../../RELEASING.md#after-publishing" in settings


def test_zero_series_release_surfaces_share_the_mapping() -> None:
    spec = "docs/designs/architectures/20261227-release-history-migration.md"
    table = (_ROOT / spec).read_text(encoding="utf-8")
    rows = re.findall(r"^\| `v([\d.]+)` \| `v([\d.]+)` \| `([a-f0-9]{40})`", table, re.M)
    mapped = {old: target for old, target, _ in rows}
    assert len(mapped) == 31 and mapped["12.0.0"] == "0.28.0"
    changelog = (_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert changelog.count("## [Unreleased]") == 1
    headings = re.findall(r"^## \[([\d.]+)\] - \d{4}-\d{2}-\d{2}$", changelog, re.MULTILINE)
    assert headings[-31:] == [target for _, target, _ in reversed(rows)]
    assert "## [0.28.0] - 2026-12-25" in changelog
    migrations = {
        "8.0.0": "provider-options-migration",
        "9.0.0": "unified-search-migration",
        "10.0.0": "migrating-provider-request-options",
        "11.0.0": "provider-configuration-migration",
        "12.0.0": "provider-configuration-migration",
    }
    for old, target, commit in rows:
        if old in migrations:
            note = changelog.partition(f"## [{target}]")[2].split("\n## ", 1)[0]
            assert f"/blob/{commit}/README.md#{migrations[old]}" in note
    assert "12.0.0 → 0.28.0" in changelog and spec in changelog
    assert "original dates" in changelog and "reissue" in changelog

    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    site = (_ROOT / "docs/site/index.html").read_text(encoding="utf-8")
    policy = (_ROOT / "docs/public-interface.md").read_text(encoding="utf-8")
    for document in (readme, site):
        assert "12.0.0 → 0.28.0" in document and spec in document
        assert "github.com/Dingxingdi/agent-search-gateway/releases" in document
        assert "pypi.org/project/agent-search-gateway/" in document
    for document in (readme, site, policy):
        for old in ("8.0.0", "9.0.0", "10.0.0", "11.2.0", "12.0.0"):
            assert f"v{mapped[old]}" in document
        for old in ("8.0.0", "9.0.0", "10.1.0", "11.2.0"):
            assert f"/blob/v{old}/" not in document
    upgrade = _section(readme, "### Upgrade or uninstall")
    assert "higher" in upgrade and "configuration" in upgrade
    for extra in ("", "[mcp]"):
        assert f"uv tool install --force 'agent-search-gateway{extra}==" in upgrade
    assert f"Provider options require v{mapped['8.0.0']}" in readme
    assert f"v{mapped['10.1.0']}" in readme and f"v{mapped['10.1.0']}" in policy

    versions = _section(policy, "## Versioning")
    releasing = (_ROOT / "RELEASING.md").read_text(encoding="utf-8")
    for document in (versions, releasing):
        assert "0.x" in document and "features and breaking changes" in document
        assert "minor version" in document and "patch version" in document
        assert "require a major release" not in document and "use a major version" not in document
    assert "Do not force-move or reuse a published release tag" in releasing
    assert "docs/maintainers/20261227-release-and-instance-rollout.md" in releasing
    assert "final.json" in releasing and "release:<CONTROL_SHA>" in releasing


def test_migration_runbook_registers_evidence_before_each_check() -> None:
    runbook = (_ROOT / "docs/maintainers/20261227-release-and-instance-rollout.md").read_text(
        encoding="utf-8"
    )
    steps = [
        'restore-check --root "$D" --drill',
        "$M/history.json",
        "$M/history/$TAG/checkout",
        'history-check --root "$M" --tag "$TAG"',
        "$M/target/$TAG/publication.json",
        'accept --root "$M" --tag "$TAG"',
        "`gate.json`",
        'gate --root "$M"',
        "issue_tags(",
        "review_recovery(",
        'pypi-review --root "$M" --version "$VERSION"',
        "--owner-status absent",
        'final --root "$M"',
        "$M/final.json",
        "$M/release-review.json",
        'release --root "$M"',
        "$M/release.json",
    ]
    for step in steps:
        _, found, runbook = runbook.partition(step)
        assert found, f"Missing or out-of-order migration step: {step}"


def test_site_options_example_builds_a_canonical_request() -> None:
    import html
    import shlex

    from agent_search_gateway.cli.parser import build_parser, request_from_args
    from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest

    site = (_ROOT / "docs/site/index.html").read_text(encoding="utf-8")
    section = site.split('<section id="provider-options">', 1)[1].split("</section>", 1)[0]
    assert "v0.23.0" in section and "unreleased" not in section.lower()
    assert "README.md#unified-search-migration" in section
    assert "asg doctor" in section and "11 settings" in section
    heading = "Provider options migration"
    assert _section((_ROOT / "README.md").read_text(encoding="utf-8"), f"### {heading}")
    readme = "https://github.com/Dingxingdi/agent-search-gateway/blob/main/README.md"
    anchor = heading.lower().replace(" ", "-")
    assert f'href="{readme}#{anchor}"' in section
    assert f'href="{readme}#migrating-provider-request-options"' in section

    example = re.search(r"<pre><code>([^<]+)</code></pre>", section)
    assert example, "Missing search example"
    executable, *argv = shlex.split(html.unescape(example.group(1)))
    assert executable == "asg"
    request = request_from_args(build_parser().parse_args(argv))
    assert request == SearchRequest(
        question="Which studies evaluate retrieval?",
        providers={"tavily": (SearchEntry(instance="deep", extra_body={"max_results": 5}),)},
    )


def _prose(document: str, heading: str) -> str:
    return " ".join(_section(document, heading).split())


def test_readme_separates_end_user_tool_install_from_locked_development() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    installation = _section(readme, "## Installation")

    assert "uv tool install ." in installation
    assert "agent-search-gateway doctor" in installation
    assert "agent-search-gateway start" in installation
    assert "agent-search-gateway start --debug" in installation
    assert "\nagent-search-gateway status\n" in installation

    assert "uv sync --locked --all-groups --extra mcp" in readme
    assert "uv run --extra mcp ruff format --check src tests scripts" in readme
    assert "uv run --extra mcp ruff check ." in readme
    assert "uv run --extra mcp mypy src tests scripts" in readme
    assert "uv run --extra mcp pytest -v" in readme
    assert "uv run --group docs --extra mcp python scripts/build_docs.py" in readme

    tool_install_index = readme.index("uv tool install .")
    development_index = readme.index("uv sync --locked")
    assert tool_install_index < development_index


def test_installed_cli_alias_is_documented_with_its_canonical_names() -> None:
    for path in ("README.md", "docs/public-interface.md"):
        document = (_ROOT / path).read_text(encoding="utf-8")
        assert "`asg`" in document
        assert "`asg --version`" in document
        assert "`agent-search-gateway <version>`" in document
        assert "`agent-search-gateway-mcp`" in document


async def test_installed_command_examples_match_unified_parser() -> None:
    import sysconfig
    from tempfile import TemporaryDirectory

    from tests.mcp.wheel_smoke import _check_cli_parity, _check_daemon_commands, _check_mcp

    scripts = Path(sysconfig.get_path("scripts"))
    cli = scripts / "agent-search-gateway"
    alias = scripts / "asg"
    # Keep the Unix socket path short even on macOS.
    with TemporaryDirectory(dir="/tmp", prefix="asg-") as directory:
        home = Path(directory)
        _check_cli_parity(cli, alias, home)
        mcp = scripts / "agent-search-gateway-mcp"
        await _check_daemon_commands(cli, alias, home, mcp)
        await _check_mcp(mcp, home)


def test_optional_mcp_install_and_client_setup() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    assert "uv tool install '.[mcp]'" in readme
    assert "`agent-search-gateway-mcp`" in readme
    assert "STDIO (default)" in readme
    assert "agent-search-gateway-mcp --transport streamable-http" in readme
    assert "http://127.0.0.1:8765/mcp" in readme

    setup = readme.partition("### MCP client setup")[2].partition("\n## ")[0]
    for term in (
        "agent-search-gateway start",
        "foreground",
        "independent",
        "discovery",
        "single trust domain",
        "authentication",
        "TLS",
    ):
        assert term in setup


def test_public_mcp_tool_signatures_and_result_contract() -> None:
    policy = (_ROOT / "docs/public-interface.md").read_text(encoding="utf-8")
    contract = policy.partition("### MCP server")[2].partition("\n### ")[0]
    signatures = {line.split("`")[1] for line in contract.splitlines() if line.startswith("| `")}
    assert signatures == {
        "search(keywords?, question?, providers?, include_others?)",
        "fetch(url, focus?, options?)",
        "status()",
    }
    for term in (
        "`web`",
        "`paper`",
        "include_others",
        "optional object",
        "complete JSONL text",
        "JSON text",
        '`{"running":false,"providers":{}}`',
        "`isError=false`",
        "daemon_shutting_down",
        "cannot select a Fetch provider",
        "refresh the client's tool list once",
        "no rediscovery",
        "empty string",
        "literal text",
        "URL unavailable: it may have failed content validation or been flagged as unsafe.",
        "TextContent",
        "isError",
        "INVALID_PARAMS",
    ):
        assert term in contract


def mcp_request_examples() -> dict[str, dict[str, object]]:
    """Load complete tool inputs separately from option and migration examples."""
    import json

    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    section = _section(readme, "### MCP request examples")
    blocks = re.findall(r"```json\n(.*?)```", section, re.S)
    names = ("status", "broad", "dblp", "decodo")
    return {name: json.loads(block) for name, block in zip(names, blocks, strict=True)}


async def test_provider_option_examples_match_mcp_discovery(tmp_path: Path) -> None:
    import json

    from agent_search_gateway.contracts.requests import (
        FetchOverrides,
        SearchEntry,
        SearchRequest,
        URLFetchRequest,
    )
    from agent_search_gateway.storage.paths import RuntimePaths
    from tests.mcp._support import RecordingClient, instance_client, successful_response

    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    section = _section(readme, "### Overriding one request")
    examples = re.findall(r"```json\n(.*?)```", section, re.S)
    assert len(examples) == 2
    paths = RuntimePaths.from_home(tmp_path)
    rpc = RecordingClient()
    async with instance_client(paths, rpc) as client:
        tools = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}
        assert tools.keys() == {"search", "fetch", "status"}
        for name, example in zip(("search", "fetch"), examples, strict=True):
            arguments = json.loads(example)
            schema = tools[name]
            required = set(schema.get("required", []))
            assert required <= arguments.keys() <= schema["properties"].keys()
            field = "providers" if name == "search" else "options"
            assert schema["properties"][field]["type"] == "object"
            rpc.response = successful_response(paths, name, "ok")
            assert not (await client.call_tool(name, arguments)).is_error
    assert [request for _, request in rpc.calls] == [
        SearchRequest(
            ("retrieval",),
            providers={
                "parallel": (
                    SearchEntry(
                        extra_body={
                            "objective": "Find benchmark reports",
                            "advanced_settings": {"fetch_policy": {"timeout_seconds": 8}},
                        },
                        instance="search",
                    ),
                )
            },
        ),
        URLFetchRequest(
            "https://example.org/", options={"firecrawl": FetchOverrides({"parsers": ["pdf"]})}
        ),
    ]


def test_provider_options_are_documented_at_both_entry_points() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    policy = (_ROOT / "docs/public-interface.md").read_text(encoding="utf-8")
    assert "README.md#provider-options-migration" in policy
    assert "(../README.md#migrating-provider-request-options)" in policy
    assert "Enabled Linkup `search` requires `extra_body.depth`" in policy
    assert "alphaXiv `discover_papers` requires `extra_body.difficulty`" in policy
    assert "adapter defaults" not in policy.lower() and "adapter defaults" not in readme.lower()
    before, after = readme.split("### Provider options migration", 1)
    for document in (before + after.split("\n## ", 1)[1], policy):
        for removed in (
            "search_fetch_policy",
            "extract_fetch_policy",
            "search_limit",
            "search_highlights",
            "scrape_formats",
            "scrape_parsers",
            "sort_by",
            "sort_order",
        ):
            assert f"`{removed}`" not in document
        for term in (
            "--options",
            "options.<provider>.extra_body",
            "options.<provider>.instances.<name>.extra_body",
            "processing",
            "instance",
            "32",
            "1 MiB",
            "65,536",
            "shell history",
            "normalized focus",
        ):
            assert term in document, term


def test_pages_builds_api_docs_with_the_mcp_extra() -> None:
    workflow = (_ROOT / ".github/workflows/pages.yml").read_text(encoding="utf-8")
    assert "run: uv sync --locked --all-groups --extra mcp\n" in workflow
    assert "run: uv run --group docs --extra mcp python scripts/build_docs.py\n" in workflow


def test_readme_documents_debug_operational_contract() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    debug = _section(readme, "## DEBUG tracing")

    for term in (
        "~/.cache/agent-search-gateway-cli/logs/debug.log",
        "5 MiB",
        "3 backups",
        "Target URL path/query/fragment values",
        "URI userinfo is stripped",
        "HTTP transport endpoint fields",
        "sensitive local artifacts",
        "upstream_body_preview",
        "request_input_truncated",
        "response_preview_truncated",
        "authentication values",
        "final-output-only",
    ):
        assert term in debug


@pytest.mark.parametrize("path", ("README.md", "docs/public-interface.md"))
def test_diagnostics_document_pre_start_doctor_and_separate_status_terminal(path: str) -> None:
    document = (_ROOT / path).read_text(encoding="utf-8")
    heading = "## Installation" if path == "README.md" else "## Diagnostic interfaces"
    workflow = _prose(document, heading)

    for term in (
        "agent-search-gateway doctor",
        "before starting the Gateway",
        "agent-search-gateway start",
        "foreground terminal",
        "agent-search-gateway status",
        "another terminal",
    ):
        assert term in workflow
    assert (
        workflow.index("agent-search-gateway doctor")
        < workflow.index("agent-search-gateway start")
        < workflow.index("agent-search-gateway status")
    )


@pytest.mark.parametrize("path", ("README.md", "docs/public-interface.md"))
def test_diagnostics_document_doctor_configuration_and_dependency_scope(path: str) -> None:
    document = (_ROOT / path).read_text(encoding="utf-8")
    doctor = _prose(document, "### Configuration doctor")

    for term in (
        "configuration",
        "environment variables",
        "socket parent",
        "results",
        "log directories",
        "writability",
        "creatability",
        "temporary",
        "cleanup",
        "asg doctor --verbose",
        "[ok] all checks passed",
        "failures",
        "credential_strategy",
        "inactive",
        "executable",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "local preflight",
        "no network requests",
        "`open_websearch` is absent",
        "both Search and Fetch are disabled",
        "valid configuration",
        "either capability enabled",
        "one credential-free `GET /health`",
        "per configured open-webSearch",
        "failed probe gives exit code 1",
        "open-webSearch daemon liveness only",
        "does not inspect the Gateway socket",
        "stale or invalid Gateway socket entry",
        "parent directory is valid",
        "invalid configuration still fails",
        "live Gateway listener",
        "fail `doctor`",
        "`status` succeeds",
        "only `[ok]` and `[info]` checks",
        "exit code 0",
    ):
        assert term in doctor
    assert "Agent executable availability and login remain unverified" not in doctor


@pytest.mark.parametrize("path", ("README.md", "docs/public-interface.md"))
def test_diagnostics_document_status_control_frame_scope(path: str) -> None:
    document = (_ROOT / path).read_text(encoding="utf-8")
    status = _prose(document, "### Gateway status")

    for term in (
        "normal runtime path",
        "~/.cache/agent-search-gateway-cli/daemon.sock",
        "once",
        'one `{"type":"status"}` control frame',
        "startup probe",
        "writes no bytes",
        "shared two-second budget",
        "Enabled public instances: (none)",
        'instance="search_publ"',
        "configured model",
        "remaining quota",
        "non-sensitive aliases",
        "multiple lines",
        "[info] provider list unavailable",
        "shutdown",
        "sends no business frame",
        "does not read",
        "configuration or credentials",
        "creates no directories",
        "repairs nothing",
        "point-in-time",
        "accepting listener",
        "Gateway identity",
        "provider health",
        "business readiness",
        "future availability",
        "two-second",
        "connection establishment",
        "end-to-end deadline",
    ):
        assert term in status


@pytest.mark.parametrize("path", ("README.md", "docs/public-interface.md"))
def test_diagnostics_document_status_exit_and_stream_contract(path: str) -> None:
    document = (_ROOT / path).read_text(encoding="utf-8")
    status = _section(document, "### Gateway status")
    outcomes = (
        ("LIVE", "[ok] daemon running", 0),
        ("MISSING", "[info] daemon not running", 1),
        ("REFUSED", "[fail] daemon socket is stale or refusing connections: <path>", 1),
        ("NOT_SOCKET", "[fail] daemon socket path is not a Unix socket: <path>", 1),
        ("TIMEOUT", "[fail] daemon socket did not respond in time: <path>", 1),
        ("OS_ERROR", "[fail] unable to inspect daemon socket: <reason>", 1),
    )
    for state, message, exit_code in outcomes:
        rows = [line for line in status.splitlines() if line.startswith(f"| `{state}` |")]
        assert len(rows) == 1
        assert f"`{message}`" in rows[0]
        assert rows[0].endswith(f"| {exit_code} |")

    assert "[fail] status internal error" in status
    prose = " ".join(status.split())
    for term in (
        "valid invocation",
        "classified outcomes",
        "stdout",
        "stderr empty",
        "informational `[info]` prefix",
        "still exits 1",
        "to stderr",
        "invalid syntax",
        "argparse",
        "exit code 2",
        "use exit codes",
        "human-readable wording",
        "`stop` with an absent Gateway still exits 0",
    ):
        assert term in prose


@pytest.mark.parametrize("path", ("README.md", "docs/public-interface.md"))
def test_diagnostics_document_migration_from_doctor_socket_output(path: str) -> None:
    document = (_ROOT / path).read_text(encoding="utf-8")
    migration = _prose(document, "### Diagnostic migration")

    for term in (
        "`doctor`",
        "no longer emits",
        "Gateway socket status line",
        "`agent-search-gateway status`",
        "separately",
        "compatibility-sensitive",
    ):
        assert term in migration


def test_changelog_records_status_and_breaking_doctor_migration() -> None:
    changelog = (_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    release = changelog.partition("## [0.18.0]")[2].partition("\n## ")[0]
    added = _prose(release, "### Added")
    changed = _prose(release, "### Changed")

    assert "`agent-search-gateway status`" in added
    assert "`LIVE`" in added
    assert "`doctor`" in changed
    assert "Breaking" in changed
    assert "socket status line" in changed
    assert "`status`" in changed


def test_ci_preserves_locked_verification_and_smokes_built_wheel() -> None:
    workflow = (_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")

    assert "run: uv sync --locked --group dev --extra mcp\n" in workflow
    assert "run: uv audit --locked --preview-features audit-command\n" in workflow
    assert "uv run --extra mcp ruff format --check src tests scripts" in workflow
    assert "uv run --extra mcp ruff check ." in workflow
    assert "uv run --extra mcp mypy src tests scripts" in workflow

    assert 'uv sync --locked --group dev --extra mcp --python "$PYTHON_VERSION"' in workflow
    assert "uv run --extra mcp pytest -v" in workflow
    tests_job = workflow.split("\n  tests:\n")[1].split("\n  docs:\n")[0]
    assert 'WEB_SEARCH_RUN_INTEGRATION: "0"' in tests_job
    for version in ("3.11", "3.12", "3.13", "3.14"):
        assert f'- os: ubuntu-latest\n            python-version: "{version}"' in tests_job
    assert '- os: macos-latest\n            python-version: "3.12"' in tests_job

    assert "uv sync --locked --group docs --extra mcp" in workflow
    assert "uv run --group docs --extra mcp python scripts/build_docs.py" in workflow
    assert "test -f site/index.html" in workflow
    assert "test -f site/api/agent_search_gateway.html" in workflow

    assert "Build distributions" in workflow
    assert "Smoke-test the built wheel" in workflow
    base, extra = workflow.split("- name: Smoke-test the built wheel with the MCP extra")
    tool_python = '"$UV_TOOL_DIR/agent-search-gateway/bin/python"'
    wheel_smoke = f"{tool_python} tests/mcp/wheel_smoke.py"
    assert "UV_TOOL_DIR: ${{ runner.temp }}/agent-search-gateway-tools" in base
    assert "UV_TOOL_BIN_DIR: ${{ runner.temp }}/agent-search-gateway-bin" in base
    assert "uv tool install --force dist/*.whl" in base
    assert '"$UV_TOOL_BIN_DIR/agent-search-gateway" --help' in base
    assert '"$UV_TOOL_BIN_DIR/agent-search-gateway" start --help' in base
    assert f'{wheel_smoke} --mode base --bin-dir "$UV_TOOL_BIN_DIR"' in base
    assert "UV_TOOL_DIR: ${{ runner.temp }}/agent-search-gateway-mcp-tools" in extra
    assert "UV_TOOL_BIN_DIR: ${{ runner.temp }}/agent-search-gateway-mcp-bin" in extra
    assert "agent-search-gateway[mcp] @ " in extra
    assert 'uv tool install --force "$mcp_wheel_requirement"' in extra
    assert f'{wheel_smoke} --mode mcp --bin-dir "$UV_TOOL_BIN_DIR"' in extra

    assert "secret-scan:" in workflow
    assert "python scripts/check_sensitive_urls.py" in workflow
    assert "uses: trufflesecurity/trufflehog@" in workflow
    assert "needs: [quality, tests, docs, package, secret-scan]" in workflow
    assert "permissions: {}" in workflow
    assert "persist-credentials: false" in workflow
    assert "uses: actions/checkout@v" not in workflow
    assert "uses: astral-sh/setup-uv@v" not in workflow
