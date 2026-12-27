"""Dependency boundaries for shared infrastructure and provider adapters."""

import ast
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from importlib import import_module
from importlib.util import resolve_name
from pathlib import Path
from unittest.mock import patch

import httpx

_PACKAGE = Path(__file__).resolve().parents[2] / "src" / "agent_search_gateway"
_MODULES = {
    "credentials.pool": ("CredentialPool",),
    "credentials.quota": ("QuotaIndex",),
    "credentials.rate_limit": ("RateGate", "ResolvedRatePolicy", "ResolvedRateWindow"),
    "credentials.retry": ("RetryPolicy",),
    "storage.paths": ("RuntimePaths",),
    "storage.result_writer": ("ResultWriter",),
    "storage.url_store": ("URLRecord", "URLStatus", "URLStore"),
    "observability.body_preview": ("BodyScrubber",),
    "observability.context": ("CredentialIdentity", "credential_context"),
    "observability.diagnostics": ("DiagnosticText", "CandidateCounts"),
    "observability.logging": ("log_event", "configure_debug_logging"),
    "observability.redaction": ("SecretValue", "SecretRedactor"),
    "observability.request_ids": ("RequestIdRegistry",),
}
_RETIRED = {
    "credential_pool",
    "quota",
    "rate_limit",
    "retry",
    "paths",
    "url_store",
    "result_writer",
    "body_preview",
    "request_ids",
    "providers.diagnostics",
    "models",
    "provider_options",
    "search_request",
    "provider_config",
    "protocol",
    "orchestrators",
    "scheduler",
    "mcp._legacy",
    "providers.contracts",
    "providers.registry",
    "providers.defaults",
    "providers.catalog",
    "providers.academic",
    "providers.web",
}


def _probe_imports() -> None:
    sys.path.insert(0, str(_PACKAGE.parent))
    with (
        patch.dict(sys.modules, {"mcp": None}),
        patch.object(httpx.Client, "__init__", side_effect=AssertionError) as client,
        patch.object(httpx.AsyncClient, "__init__", side_effect=AssertionError) as async_client,
        patch("subprocess.Popen", side_effect=AssertionError) as process,
        patch("os.mkdir", side_effect=AssertionError) as mkdir,
    ):
        for name, symbols in _MODULES.items():
            module = import_module(f"agent_search_gateway.{name}")
            assert module.__file__ == str(_PACKAGE / (name.replace(".", "/") + ".py"))
            for symbol in symbols:
                assert getattr(module, symbol).__module__ == module.__name__, symbol

        for name in ("config", "provider_config", "providers", "runtime", "cli", "daemon", "mcp"):
            assert f"agent_search_gateway.{name}" not in sys.modules, name

        import_module("agent_search_gateway.config")
        for mock in (client, async_client, process, mkdir):
            mock.assert_not_called()


def test_storage_and_credentials_import_without_provider_bootstrap(tmp_path: Path) -> None:
    for name in _MODULES:
        package, module = name.split(".")
        assert (_PACKAGE / package / "__init__.py").is_file(), package
        assert (_PACKAGE / package / f"{module}.py").is_file(), name

    # A clean interpreter keeps other tests' imports from hiding side effects.
    subprocess.run(
        [sys.executable, "-IB", str(Path(__file__).resolve())],
        cwd=tmp_path,
        env={"HOME": str(tmp_path)},
        check=True,
    )


def _dependencies(path: Path) -> Iterator[str]:
    """Resolve imports even in functions and TYPE_CHECKING branches."""
    package = ".".join(path.parent.relative_to(_PACKAGE.parents[1]).parts).removeprefix("src.")
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield f"{module}.{alias.name}"


def test_shared_modules_and_providers_respect_dependency_direction() -> None:
    entrypoints = {"cli", "daemon", "doctor", "mcp", "runtime"}
    business = {"orchestrators", "scheduler", "search", "fetch"}
    foundational = {
        "credentials",
        "storage",
        "observability",
        "contracts",
        "concurrency",
        "errors",
        "input_limits",
        "url_normalization",
    }
    for path in _PACKAGE.rglob("*.py"):
        source = path.relative_to(_PACKAGE).with_suffix("").parts[0]
        if source in foundational:
            forbidden = entrypoints | business | {"providers", "config", "provider_config"}
        elif source == "providers":
            forbidden = entrypoints | business | {"storage"}
        else:
            continue
        for dependency in _dependencies(path):
            root, _, target = dependency.partition(".")
            if root == _PACKAGE.name:
                assert target.split(".")[0] not in forbidden, (path, dependency)


def test_package_directories_have_no_module_shadows() -> None:
    for init in _PACKAGE.rglob("__init__.py"):
        assert not init.parent.with_suffix(".py").exists(), init
    for module in _RETIRED:
        assert not (_PACKAGE / (module.replace(".", "/") + ".py")).exists(), module


def test_every_builtin_endpoint_is_packaged_without_legacy_imports() -> None:
    from tests.mcp.wheel_smoke import _CONFIG, _SELECTION
    from tests.support.endpoint_cases import ENDPOINT_CASES

    native = _PACKAGE / "providers" / "native"
    providers = {case.provider for case in ENDPOINT_CASES}
    endpoints = {(case.provider, case.endpoint) for case in ENDPOINT_CASES}
    assert len(providers) == 40 and len(endpoints) == len(ENDPOINT_CASES) == 65
    assert {p.parent.name for p in native.glob("*/__init__.py")} == providers
    for provider, endpoint in sorted(endpoints):
        path = native / provider / f"{endpoint}.py"
        assert path.is_file() and not path.with_suffix("").is_dir()
        module = import_module(f"agent_search_gateway.providers.native.{provider}.{endpoint}")
        assert module.__file__ == str(path)

    smoke_config = tomllib.loads(_CONFIG)
    assert _SELECTION == {"langsearch": [{"instance": "preferred"}]}
    rows = smoke_config["providers"]["langsearch"]["instances"]
    assert [(row["interface"], row["endpoint"]) for row in rows] == [("web", "web_search")] * 2
    assert [row["name"] for row in rows if row["enabled"]] == ["preferred", "other"]
    for stage in smoke_config["fetch_llm"].values():
        (target,) = stage["providers"]
        assert target.keys() == {"provider", "instance"}
        instances = smoke_config["providers"][target["provider"]]["instances"]
        assert any(
            row["enabled"]
            and row["interface"] == "processing"
            and row["name"] == target["instance"]
            for row in instances
        )

    wheel_smoke = Path(__file__).parents[1] / "mcp" / "wheel_smoke.py"
    for path in (*_PACKAGE.rglob("*.py"), wheel_smoke):
        for dependency in _dependencies(path):
            root, _, target = dependency.partition(".")
            if root == _PACKAGE.name:
                assert not any(
                    target == name or target.startswith(f"{name}.") for name in _RETIRED
                ), (path, dependency)


if __name__ == "__main__":
    _probe_imports()
