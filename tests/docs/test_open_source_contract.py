import os
import re
import subprocess
import textwrap
import tomllib
from pathlib import Path
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[2]
REQUIRED_PATHS = (
    ".editorconfig",
    ".github/ISSUE_TEMPLATE/bug_report.yml",
    ".github/ISSUE_TEMPLATE/feature_request.yml",
    ".github/dependabot.yml",
    ".github/pull_request_template.md",
    ".github/workflows/ci.yml",
    ".github/workflows/pages.yml",
    ".github/workflows/release.yml",
    "CHANGELOG.md",
    "CODE_OF_CONDUCT.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "README.md",
    "RELEASING.md",
    "SECURITY.md",
    "SUPPORT.md",
    "docs/maintainers/repository-settings.md",
    "docs/provider-rate-limits.md",
    "docs/public-interface.md",
    "docs/site/index.html",
)
GOVERNANCE_MARKDOWN = tuple(
    ROOT / path for path in REQUIRED_PATHS if path.endswith(".md") and (ROOT / path).is_file()
)
MARKDOWN_LINK = re.compile(r"(?<!!)\[[^]]+\]\(([^)]+)\)")
ACTION_REFERENCE = re.compile(r"^\s*uses:\s*([^\s#]+)", re.MULTILINE)
PINNED_ACTION = re.compile(r"[^@]+@[0-9a-f]{40}")


def test_required_open_source_files_exist() -> None:
    missing = [path for path in REQUIRED_PATHS if not (ROOT / path).is_file()]
    assert not missing


def test_governance_markdown_has_no_broken_local_links() -> None:
    broken: list[str] = []
    for document in GOVERNANCE_MARKDOWN:
        text = document.read_text(encoding="utf-8")
        for raw_target in MARKDOWN_LINK.findall(text):
            target = raw_target.strip().split(maxsplit=1)[0].strip("<>")
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            path_text = unquote(target.split("#", 1)[0])
            if not path_text:
                continue
            resolved = (document.parent / path_text).resolve()
            if not resolved.exists():
                broken.append(f"{document.relative_to(ROOT)} -> {target}")
    assert not broken


def test_v10_provider_options_breaking_change() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text()
    notice = changelog.split("## [0.23.0]", 1)[1].split("\n## ", 1)[0]
    assert "(README.md#migrating-provider-request-options)" in notice
    for term in ("breaking", "omitted", "asg doctor", "restart"):
        assert term in notice.lower()


def test_v9_release_links_to_unified_search_migration() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text()
    release = changelog.split("## [0.22.0]", 1)[1].split("\n## ", 1)[0]
    assert "(README.md#unified-search-migration)" in release
    readme = (ROOT / "README.md").read_text()
    migration = readme.split("### Unified search migration\n", 1)[1].split("\n### ", 1)[0]
    for name in ("keyword-search", "paper-search", "llm-search", "agent-search", "url-fetch"):
        assert f"`{name}`" in migration
        assert f"`{name.replace('-', '_')}`" in migration


def test_python_package_metadata_is_open_source_ready() -> None:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        project = tomllib.load(handle)["project"]

    assert project["license"] == "MIT"
    assert project["license-files"] == ["LICENSE"]
    assert project["readme"] == "README.md"
    assert project["requires-python"] == ">=3.11"
    assert project["urls"]["Documentation"] == (
        "https://dingxingdi.github.io/agent-search-gateway/"
    )
    assert project["urls"]["Repository"].endswith("agent-search-gateway.git")
    assert project["urls"]["Security"].endswith("/security/policy")


def test_readme_links_to_the_published_documentation() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "https://dingxingdi.github.io/agent-search-gateway/" in readme
    assert "After a repository administrator enables GitHub Pages" not in readme


def test_workflow_actions_are_pinned_and_checkout_does_not_persist_credentials() -> None:
    workflows = tuple(sorted((ROOT / ".github" / "workflows").glob("*.yml")))
    assert workflows

    checkout_count = 0
    disabled_credentials_count = 0
    for workflow in workflows:
        text = workflow.read_text(encoding="utf-8")
        assert "permissions: {}" in text
        for reference in ACTION_REFERENCE.findall(text):
            if reference.startswith("./"):
                continue
            assert PINNED_ACTION.fullmatch(reference), (
                f"{workflow.relative_to(ROOT)} has mutable action reference {reference!r}"
            )
        checkout_count += text.count("uses: actions/checkout@")
        disabled_credentials_count += text.count("persist-credentials: false")

    assert checkout_count > 0
    assert disabled_credentials_count == checkout_count


def test_release_and_pages_workflows_preserve_privilege_separation() -> None:
    release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    pages = (ROOT / ".github/workflows/pages.yml").read_text(encoding="utf-8")

    assert "needs: [build, provenance]" in release
    assert "actions/attest-build-provenance@" in release
    assert "contents: write" in release
    assert "enable-cache: false" in release
    assert "uv audit --locked --preview-features audit-command" in release
    assert "workflow_dispatch:" in release
    assert "tag_name:" in release
    assert "GH_REPO: ${{ github.repository }}" in release
    assert "ref: ${{ steps.release_tag.outputs.tag_ref }}" in release
    assert "Check whether Pages is enabled" in pages
    assert "GitHub Pages is not enabled; documentation deployment is skipped." in pages


def release_jobs() -> dict[str, str]:
    release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    header, _, jobs = release.partition("\njobs:\n")
    assert re.search(r"^permissions: \{\}$", header, re.MULTILINE)
    parts = re.split(r"^  ([\w-]+):\n", jobs, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_release_job_privileges_and_success_dependencies() -> None:
    jobs = release_jobs()
    scopes = {
        "build": {"contents: read"},
        "provenance": {"attestations: write", "contents: read", "id-token: write"},
        "publish": {"contents: write"},
        "pypi-publish": {"id-token: write"},
    }
    assert jobs.keys() == scopes.keys()
    for name, job in jobs.items():
        permissions = job.split("    permissions:\n")[1]
        permissions = re.split(r"^    \S", permissions, maxsplit=1, flags=re.MULTILINE)[0]
        assert {line.partition("#")[0].strip() for line in permissions.splitlines()} == scopes[name]
        assert "continue-on-error" not in job and "always()" not in job
        assert ("environment:" in job) == (name == "pypi-publish")
        if name != "build":
            needs = "build" if name == "provenance" else "[build, provenance]"
            assert f"    needs: {needs}\n" in job
            assert ACTION_REFERENCE.findall(job)[0] == (
                "actions/download-artifact@3e5f45b2cfb9172054b4087a40e8e0b5a5461e7c"
            )
            assert "name: distributions\n          path: dist/" in job
            assert "uv build" not in job and "actions/checkout@" not in job
    assert 'subject-path: "dist/*"' in jobs["provenance"]
    for workflow in ("ci", "pages"):
        other = (ROOT / f".github/workflows/{workflow}.yml").read_text(encoding="utf-8")
        assert "gh-action-pypi-publish" not in other and "environment: pypi" not in other
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "  verify:\n    name: verify\n" in ci
    assert "needs: [quality, tests, docs, package, secret-scan]" in ci


VERIFIER = 'python3 -I -c "$PYPI_VERIFIER_SOURCE"'
REPOSITORY = '--repository "$GITHUB_REPOSITORY"'
IDENTITY = '--tag "$TAG_NAME" --directory dist --expected-version "$EXPECTED_VERSION"'
IDENTITY += f' {REPOSITORY} --manifest "$EXPECTED_MANIFEST"'


def test_release_build_gates_and_artifact_identity() -> None:
    build = release_jobs()["build"]
    gates = [
        'python scripts/verify_release_version.py "$TAG_NAME"',
        "uv sync --locked --all-groups --extra mcp",
        "uv audit --locked --preview-features audit-command",
        "ruff format --check src tests scripts",
        "ruff check .",
        "mypy src tests scripts",
        "pytest -v",
        "python scripts/build_docs.py",
        "mkdir dist",
        "uv build",
        "-f dist/.gitignore && ! -L dist/.gitignore",
        "rm -- dist/.gitignore",
        f'{VERIFIER} preflight --tag "$TAG_NAME" --directory dist {REPOSITORY}',
        'jq -r .version <<< "$result"',
        'jq -c .manifest <<< "$result"',
        "uses: actions/upload-artifact@",
    ]
    positions = [build.index(gate) for gate in gates]
    assert positions == sorted(positions)
    assert "tag_commit: ${{ steps.checkout_commit.outputs.tag_commit }}" in build
    assert "version: ${{ steps.identity.outputs.version }}" in build
    assert "manifest: ${{ steps.identity.outputs.manifest }}" in build
    assert "id: identity\n" in build and "id: checkout_commit\n" in build
    assert (
        'printf \'version=%s\\nmanifest=%s\\n\' "$version" "$manifest" >> "$GITHUB_OUTPUT"' in build
    )
    assert build.count("actions/upload-artifact@") == 1
    assert "name: distributions\n          path: dist/" in build
    assert "if-no-files-found: error\n          retention-days: 1" in build
    assert build.startswith("    if: ${{ false }}\n") and build.count("if:") == 1


def consumer_steps(name: str) -> list[str]:
    job = release_jobs()[name]
    assert "TAG_NAME: ${{ inputs.tag_name || github.ref_name }}" in job
    assert "EXPECTED_VERSION: ${{ needs.build.outputs.version }}" in job
    assert "EXPECTED_MANIFEST: ${{ needs.build.outputs.manifest }}" in job
    assert "|| true" not in job
    return [" ".join(step.replace("\\\n", "").split()) for step in job.split("      - name: ")[1:]]


def test_github_release_rechecks_the_original_bytes_before_create_or_update() -> None:
    download, check, publish = consumer_steps("publish")
    assert "actions/download-artifact@" in download
    assert check.endswith(f"{VERIFIER} preflight {IDENTITY}")
    assert "if:" not in check
    assert "GH_REPO: ${{ github.repository }}" in publish
    assert 'gh release upload "$TAG_NAME" dist/* --clobber' in publish
    assert 'gh release create "$TAG_NAME" dist/*' in publish
    assert "--verify-tag" in publish and "--prerelease" in publish


def test_pypi_uses_only_fixed_verification_and_missing_file_publishing() -> None:
    job = release_jobs()["pypi-publish"]
    assert "runs-on: ubuntu-latest" in job and "environment: pypi\n" in job
    download, stage, upload, verify = consumer_steps("pypi-publish")
    assert "actions/download-artifact@" in download
    assert job.count("run:") == 2 and job.count("uses:") == 2
    assert job.count("if:") == 1
    assert job.count("shell: bash") == 2
    assert "id: stage " in stage
    assert stage.partition("run: | ")[2] == (
        f"result=$({VERIFIER} stage {IDENTITY} --destination pypi-upload) "
        'has_missing=$(jq -r .has_missing <<< "$result") '
        'printf \'has_missing=%s\\n\' "$has_missing" >> "$GITHUB_OUTPUT"'
    )
    assert upload.endswith(
        "if: steps.stage.outputs.has_missing == 'true' "
        "uses: pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086 # v1.14.3 "
        "with: packages-dir: pypi-upload/ skip-existing: false "
        "verify-metadata: true verbose: false print-hash: true"
    )
    assert verify.partition("run: | ")[2] == f"{VERIFIER} verify {IDENTITY}"
    for forbidden in ("secrets.", "github.token", "password", "pip ", "uv ", "scripts/", "eval "):
        assert forbidden not in job


def test_release_prerequisites_and_partial_recovery_are_documented() -> None:
    settings = (ROOT / "docs/maintainers/repository-settings.md").read_text(encoding="utf-8")
    guide = (ROOT / "RELEASING.md").read_text(encoding="utf-8")
    for value in (
        "Dingxingdi",
        "agent-search-gateway",
        "release.yml",
        "`pypi`",
        "Pending Publisher",
        "pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086",
    ):
        assert value in settings
    assert "without protection rules" in settings
    assert "Trusted Publishing" in guide and "docs/maintainers/repository-settings.md" in guide
    assert "Re-run failed jobs" in guide and "one day" in guide
    assert "GitHub only" in guide and "PyPI only" in guide
    assert "new version" in guide and "SHA-256" in guide


def release_step(name: str) -> str:
    release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    step = release.partition(f"      - name: {name}\n")[2].partition("\n      - name:")[0]
    script = step.partition("        run: |\n")[2]
    assert script, f"missing fixed release guard: {name}"
    return textwrap.dedent(script)


def test_release_workflow_binds_the_selected_tag_before_running_project_code() -> None:
    release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert 'on:\n  push:\n    tags:\n      - "v*.*.*"\n  workflow_dispatch:' in release
    assert "pull_request" not in release
    assert "group: release-${{ inputs.tag_name || github.ref_name }}" in release
    build = release.split("  build:\n", 1)[1].split("\n  provenance:", 1)[0]
    assert "TAG_NAME: ${{ inputs.tag_name || github.ref_name }}" in build
    steps = build.split("      - name: ")[1:]
    assert steps[0].startswith("Validate release event and tag\n")
    assert "id: release_tag" in steps[0]
    assert "uses: actions/checkout@" in steps[1]
    assert "ref: ${{ steps.release_tag.outputs.tag_ref }}" in steps[1]
    assert "fetch-depth: 0" in steps[1]
    assert "persist-credentials: false" in steps[1]
    assert steps[2].startswith("Verify checked out release commit\n")
    assert 'python scripts/verify_release_version.py "$TAG_NAME"' in build
    assert "release_args+=(--prerelease)" in release
    for command in re.findall(r"^        run: (.*(?:\n(?:          .*)?)*)", release, re.MULTILINE):
        assert "${{" not in command


@pytest.mark.parametrize(
    ("event", "ref", "tag", "allowed"),
    [
        ("push", "refs/tags/v1.2.3", "v1.2.3", True),
        ("push", "refs/tags/v1.2.3-rc.0", "v1.2.3-rc.0", True),
        ("workflow_dispatch", "refs/heads/main", "v0.1.0-pre.2", True),
        ("workflow_dispatch", "refs/heads/main", "v1.2.3", True),
        ("workflow_dispatch", "refs/heads/other", "v1.2.3", False),
        ("workflow_dispatch", "refs/tags/v1.2.3", "v1.2.3", False),
        ("push", "refs/heads/main", "v1.2.3", False),
        ("push", "refs/tags/v1.2.4", "v1.2.3", False),
        ("pull_request", "refs/heads/main", "v1.2.3", False),
        ("workflow_dispatch", "refs/heads/main", "v1.2.3-rc.01", False),
        ("workflow_dispatch", "refs/heads/main", "v01.2.3", False),
        ("workflow_dispatch", "refs/heads/main", "v1.2.3-beta.1", False),
        ("workflow_dispatch", "refs/heads/main", "v1.2.3+build", False),
        ("workflow_dispatch", "refs/heads/main", "v1.2.3\nother=bad", False),
        ("push", "refs/tags/v1.2.3$(false)", "v1.2.3$(false)", False),
    ],
)
def test_release_event_gate(tmp_path: Path, event: str, ref: str, tag: str, allowed: bool) -> None:
    output = tmp_path / "output"
    output.touch()
    result = subprocess.run(
        ["bash", "-e", "-c", release_step("Validate release event and tag")],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "GITHUB_EVENT_NAME": event,
            "GITHUB_REF": ref,
            "TAG_NAME": tag,
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == allowed, result.stderr
    assert output.read_text(encoding="utf-8") == (f"tag_ref=refs/tags/{tag}\n" if allowed else "")


@pytest.mark.parametrize(
    ("tag", "allowed"),
    [
        ("v1.2.3", True),  # Lightweight tag, same-named branch elsewhere.
        ("v1.2.3-rc.1", True),  # Annotated tag.
        ("v1.2.2", False),  # Stale tag, same-named branch at HEAD.
        ("v1.2.4", False),  # Branch only.
        ("v1.2.5", False),  # No ref.
    ],
)
def test_release_checkout_guard(tmp_path: Path, tag: str, allowed: bool) -> None:
    script = release_step("Verify checked out release commit")

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Release Test")
    git("config", "user.email", "release@example.invalid")
    git("config", "commit.gpgsign", "false")
    git("config", "tag.gpgsign", "false")
    git("commit", "--allow-empty", "-m", "initial")
    git("tag", "v1.2.2")
    git("branch", "v1.2.3")
    git("commit", "--allow-empty", "-m", "release")
    git("tag", "v1.2.3")
    git("tag", "-a", "-m", "candidate", "v1.2.3-rc.1")
    git("branch", "v1.2.2")
    git("branch", "v1.2.4")

    result = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "TAG_NAME": tag,
            "GITHUB_OUTPUT": str(tmp_path / "output"),
        },
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == allowed, result.stderr
    if allowed:
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True)
        assert (tmp_path / "output").read_text(encoding="utf-8") == f"tag_commit={head}"
