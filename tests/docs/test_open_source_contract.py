import hashlib
import json
import os
import re
import shutil
import subprocess
import textwrap
import tomllib
from pathlib import Path
from urllib.parse import unquote

import pytest

from tests.scripts.test_migration_snapshot import packages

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


def test_v0_30_provider_and_doctor_migration() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [Unreleased]" in changelog
    notice = changelog.split("## [0.30.0]", 1)[1].split("\n## ", 1)[0]
    assert "README.md#provider-configuration-migration" in notice
    for term in ("Breaking", "ZenRows", "Context.dev", "Nimble", "Antigravity", "doctor --verbose"):
        assert term in notice


def test_v0_23_provider_options_breaking_change() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text()
    notice = changelog.split("## [0.23.0]", 1)[1].split("\n## ", 1)[0]
    assert "/README.md#migrating-provider-request-options)" in notice
    for term in ("breaking", "omitted", "asg doctor", "restart"):
        assert term in notice.lower()


def test_v0_22_release_links_to_unified_search_migration() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text()
    release = changelog.split("## [0.22.0]", 1)[1].split("\n## ", 1)[0]
    assert "/README.md#unified-search-migration)" in release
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

    assert "needs: [route, build, provenance, history-verify]" in release
    assert "actions/attest-build-provenance@" in release
    assert "contents: write" in release
    assert "enable-cache: false" in release
    assert "uv audit --locked --preview-features audit-command" in release
    assert "workflow_dispatch:" in release
    assert "tag_name:" in release
    assert "GH_REPO: ${{ github.repository }}" in release
    assert "ref: ${{ needs.route.outputs.tag_ref }}" in release
    assert "Check whether Pages is enabled" in pages
    assert "GitHub Pages is not enabled; documentation deployment is skipped." in pages


def release_jobs() -> dict[str, str]:
    release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    header, _, jobs = release.partition("\njobs:\n")
    assert re.search(r"^permissions: \{\}$", header, re.MULTILINE)
    parts = re.split(r"^  ([\w-]+):\n", jobs, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


CANDIDATE_ATTEMPT = (
    "(needs.route.outputs.tag_ref != 'refs/tags/v0.29.0' || github.run_attempt == 1)"
)


def test_restricted_writers_cannot_replay_a_previous_route_or_approval() -> None:
    jobs = release_jobs()
    for name in (
        "history-build",
        "history-prepare",
        "history-verify",
        "history-provenance",
        "history-catalog",
    ):
        condition = jobs[name].partition("    if:")[2].partition("    runs-on:")[0]
        assert "github.run_attempt == 1" in condition, name
    for name in ("build", "provenance", "publish", "pypi-publish"):
        condition = jobs[name].partition("    if:")[2].partition("    runs-on:")[0]
        assert CANDIDATE_ATTEMPT in condition, name
    publish = jobs["pypi-publish"].partition("Upload missing distributions")[2]
    assert "github.run_attempt == 1" in publish.partition("uses:")[0]
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "pull_request:" in ci and ": write" not in ci
    pages = (ROOT / ".github/workflows/pages.yml").read_text()
    assert "pull_request" not in pages


def test_release_job_privileges_and_success_dependencies() -> None:
    jobs = release_jobs()
    scopes = {
        "route": {"contents: read", "actions: read"},
        "history-build": {"contents: read"},
        "history-prepare": {"contents: read", "attestations: read", "actions: read"},
        "history-provenance": {"attestations: write", "contents: read", "id-token: write"},
        "history-receipt": set(),
        "history-verify": {"contents: read", "actions: read", "attestations: read"},
        "build": {"contents: read", "actions: read"},
        "provenance": {"attestations: write", "contents: read", "id-token: write"},
        "history-catalog": {"contents: write"},
        "publish": {"contents: write"},
        "pypi-publish": {"id-token: write"},
    }
    assert jobs.keys() == scopes.keys()
    for name, job in jobs.items():
        if scopes[name]:
            permissions = job.split("    permissions:\n")[1]
            permissions = re.split(r"^    \S", permissions, maxsplit=1, flags=re.MULTILINE)[0]
            assert {line.partition("#")[0].strip() for line in permissions.splitlines()} == scopes[
                name
            ]
        else:
            assert "    permissions: {}\n" in job
        assert "continue-on-error" not in job and "always()" not in job
        assert ("environment:" in job) == (name == "pypi-publish")
        if name in ("publish", "pypi-publish", "provenance"):
            needs = {
                "provenance": "[route, build]",
                "publish": "[route, build, provenance, history-verify]",
                "pypi-publish": (
                    "[route, build, provenance, history-verify, publish, history-catalog]"
                ),
            }[name]
            assert f"    needs: {needs}\n" in job
            assert ACTION_REFERENCE.findall(job)[0] == (
                "actions/download-artifact@3e5f45b2cfb9172054b4087a40e8e0b5a5461e7c"
            )
            source = "needs.build.outputs.artifact_id"
            if name != "provenance":
                source += " || needs.history-verify.outputs.artifact_id"
            assert (
                f"artifact-ids: ${{{{ {source} }}}}\n"
                "          merge-multiple: true\n          path: dist/" in job
            )
            assert "uv build" not in job and "actions/checkout@" not in job
            assert "scripts/" not in job and "scripts." not in job
            assert job.count("run:") == (2 if name == "pypi-publish" else 1)
            assert job.count("uses:") == (1 if name == "publish" else 2)
    assert 'subject-path: "dist/*"' in jobs["provenance"]
    assert jobs["provenance"].index(f"{VERIFIER} preflight") < jobs["provenance"].index(
        "actions/attest-build-provenance@"
    )
    assert f"needs.route.outputs.operation == 'normal' && {CANDIDATE_ATTEMPT}" in " ".join(
        jobs["provenance"].split()
    )
    assert (
        release_step("Verify the exact pair before attestation").replace("\\\n", "").strip().split()
        == f"{VERIFIER} preflight {IDENTITY}".split()
    )
    for name in ("version", "manifest"):
        assert f"needs.build.outputs.{name}" in jobs["provenance"]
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
    assert "artifact_id: ${{ steps.distributions.outputs.artifact-id }}" in build
    assert "id: distributions\n        uses: actions/upload-artifact@" in build
    assert "name: distributions\n          path: dist/" in build
    assert "if-no-files-found: error" in build
    retention = "${{ needs.route.outputs.tag_ref == 'refs/tags/v0.29.0' && 30 || 1 }}"
    assert f"retention-days: {retention}" in build
    assert "needs: route" in build
    assert f"needs.route.outputs.operation == 'normal' && {CANDIDATE_ATTEMPT}" in " ".join(
        build.split()
    )
    assert build.count("if:") == 4
    assert "if: needs.route.outputs.tag_ref == 'refs/tags/v0.29.0'" in build


def consumer_steps(name: str) -> list[str]:
    job = release_jobs()[name]
    assert "TAG_NAME: ${{ inputs.tag_name || github.ref_name }}" in job
    for key in ("version", "manifest"):
        assert (
            f"EXPECTED_{key.upper()}: ${{{{ needs.build.outputs.{key} || "
            f"needs.history-verify.outputs.{key} }}}}" in job
        )
    assert "|| true" not in job
    return [" ".join(step.replace("\\\n", "").split()) for step in job.split("      - name: ")[1:]]


def test_github_release_rechecks_the_original_bytes_before_create_or_update() -> None:
    download, publish = consumer_steps("publish")
    assert "actions/download-artifact@" in download
    assert "GH_TOKEN: ${{ github.token }}" in publish
    assert "GH_REPO: ${{ github.repository }}" in publish
    assert publish.partition("run: | ")[2] == (
        f"set -eu stage_release() {{ {VERIFIER} stage-github {IDENTITY} "
        '--target "$TARGET_OID:$TARGET_COMMIT" --destination "$1" } '
        'directory=github-upload result=$(stage_release "$directory") '
        'create=$(jq -r .release_missing <<< "$result") '
        'if [[ "$create" == true ]]; then '
        'release_args=(--generate-notes --title "$TAG_NAME" --verify-tag) '
        'if [[ "$TAG_NAME" == *-* ]]; then release_args+=(--prerelease) fi '
        'gh release create "$TAG_NAME" "${release_args[@]}" '
        'directory=github-created result=$(stage_release "$directory") '
        '[[ $(jq -r .release_missing <<< "$result") == false ]] fi '
        'upload=$(jq -r .has_missing <<< "$result") '
        'if [[ "$upload" == true ]]; then gh release upload "$TAG_NAME" "$directory"/* fi '
        f"{VERIFIER} verify-github {IDENTITY}"
    )


def test_pypi_uses_only_fixed_verification_and_missing_file_publishing() -> None:
    job = release_jobs()["pypi-publish"]
    assert "runs-on: ubuntu-latest" in job and "environment: pypi\n" in job
    download, stage, upload, verify = consumer_steps("pypi-publish")
    assert "actions/download-artifact@" in download
    assert job.count("run:") == 2 and job.count("uses:") == 2
    assert job.count("if:") == 2
    assert (
        "REQUIRED_GITHUB: ${{ needs.build.outputs.artifact_id && 'complete' || "
        "needs.history-verify.outputs.release_id }}" in job
    )
    assert "EXPECTED_ASSET_IDS: ${{ needs.history-verify.outputs.asset_ids }}" in job
    assert job.count("shell: bash") == 2
    assert "id: stage " in stage
    assert stage.partition("run: | ")[2] == (
        f'result=$({VERIFIER} stage {IDENTITY} --target "$TARGET_OID:$TARGET_COMMIT" '
        '--require-github "$REQUIRED_GITHUB" --asset-ids "$EXPECTED_ASSET_IDS" '
        "--destination pypi-upload) "
        'has_missing=$(jq -r .has_missing <<< "$result") '
        'printf \'has_missing=%s\\n\' "$has_missing" >> "$GITHUB_OUTPUT"'
    )
    assert upload.endswith(
        "if: >- steps.stage.outputs.has_missing == 'true' && "
        "(github.run_attempt == 1 || (needs.route.outputs.operation == 'normal' && "
        "needs.route.outputs.tag_ref != 'refs/tags/v0.29.0')) "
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
    assert "--clobber" not in guide and "in-flight" in guide
    assert "stage-github" in guide and "verify-github" in guide
    for document in (guide, settings):
        for value in ("ASG_RELEASE_TRANSITION", "history:<CONTROL_SHA>", "release:<CONTROL_SHA>"):
            assert value in document
        assert "first attempt" in document
    assert "operation=normal" in guide and "candidate receipt" in guide


def release_step(name: str) -> str:
    release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    step = release.partition(f"      - name: {name}\n")[2].partition("\n      - name:")[0]
    script = step.partition("        run: |\n")[2]
    assert script, f"missing fixed release guard: {name}"
    return textwrap.dedent(re.split(r"^ {0,8}\S", script, maxsplit=1, flags=re.MULTILINE)[0])


def test_release_workflow_binds_the_selected_tag_before_running_project_code() -> None:
    release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert 'on:\n  push:\n    tags:\n      - "v*.*.*"\n  workflow_dispatch:' in release
    assert "pull_request" not in release
    assert "run-name: Release ${{ inputs.tag_name || github.ref_name }}" in release
    assert "group: release-${{ inputs.tag_name || github.ref_name }}" in release
    assert "cancel-in-progress: false" in release
    assert (
        "options:\n          - normal\n          - prepare-history\n          - publish-history"
        in release
    )
    build = release.split("  build:\n", 1)[1].split("\n  provenance:", 1)[0]
    assert "TAG_NAME: ${{ inputs.tag_name || github.ref_name }}" in build
    steps = build.split("      - name: ")[1:]
    route = release_jobs()["route"]
    assert "ref: refs/heads/main" in route and "fetch-depth: 0" in route
    assert route.index("actions/checkout@") < route.index("Validate release event and tag")
    assert "github.event.deleted != true && github.event.after != '" + "0" * 40 + "'" in route
    assert "ASG_RELEASE_TRANSITION: ${{ vars.ASG_RELEASE_TRANSITION }}" in route
    assert "PREPARE_RUN_ID: ${{ inputs.prepare_run_id }}" in route
    assert "MANIFEST_SHA256: ${{ inputs.manifest_sha256 }}" in route
    assert "EXPECTED_OID: ${{ needs.route.outputs.target_oid }}" in steps[1]
    assert "EXPECTED_COMMIT: ${{ needs.route.outputs.target_commit }}" in steps[1]
    assert "uses: actions/checkout@" in steps[0]
    assert "ref: ${{ needs.route.outputs.tag_ref }}" in steps[0]
    assert "fetch-depth: 0" in steps[0]
    assert "persist-credentials: false" in steps[0]
    assert steps[1].startswith("Verify checked out release commit\n")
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
def test_release_event_gate(
    tmp_path: Path, release_repo: Path, event: str, ref: str, tag: str, allowed: bool
) -> None:
    result = run_release_event(
        release_repo, tmp_path / "output", tag, GITHUB_EVENT_NAME=event, GITHUB_REF=ref
    )
    assert (result is not None) == allowed
    if result is not None:
        assert result["tag_ref"] == f"refs/tags/{tag}"
        assert result["operation"] == "normal"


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

    head = _git(tmp_path, "rev-parse", "HEAD")
    oid = _git(tmp_path, "rev-parse", f"refs/tags/{tag}") if allowed else head

    def checkout(expected_oid: str, expected_commit: str) -> bool:
        result = subprocess.run(
            ["bash", "-e", "-c", script],
            cwd=tmp_path,
            env={
                "PATH": os.environ["PATH"],
                "TAG_NAME": tag,
                "EXPECTED_OID": expected_oid,
                "EXPECTED_COMMIT": expected_commit,
                "GITHUB_OUTPUT": str(tmp_path / "output"),
            },
            capture_output=True,
            text=True,
        )
        return result.returncode == 0

    assert checkout(oid, head) == allowed
    if allowed:
        assert not checkout("a" * 40, head)
        assert not checkout(oid, "a" * 40)
        assert (tmp_path / "output").read_text(encoding="utf-8") == f"tag_commit={head}\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


@pytest.fixture(scope="module")
def release_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Exercise the actual workflow script against a synthetic main and tag namespace."""
    repo = tmp_path_factory.mktemp("release")
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Release Test")
    _git(repo, "config", "user.email", "release@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "tag.gpgsign", "false")
    mapping = "docs/designs/architectures/20261227-release-history-migration.md"
    for path in (
        mapping,
        "scripts/release_migration/manifest.py",
        "scripts/release_migration/__init__.py",
        "scripts/verify_pypi_distributions.py",
        "scripts/verify_release_version.py",
    ):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, repo / path)
    targets = "scripts/release_migration/targets.json"
    rows = json.loads((ROOT / targets).read_text())
    table = (repo / mapping).read_text()
    for index, row in enumerate(rows):
        if row["mode"] == "rebuild":
            row["target_oid"] = f"{100 + index:040x}"
            row["target_commit"] = f"{200 + index:040x}"
        if row["mode"] == "rebuild" and row["target_tag"] != "v0.5.0":
            continue
        for side in ("source", "target"):
            tag = row[f"{side}_tag"]
            if side == "source" or row["mode"] == "rebuild":
                _git(repo, "commit", "--allow-empty", "-m", tag)
                _git(repo, "tag", "-a", tag, "-m", tag)
            commit = _git(repo, "rev-parse", "HEAD")
            if side == "source":
                table = table.replace(row["source_commit"], commit)
            row[f"{side}_oid"] = _git(repo, "rev-parse", f"refs/tags/{tag}")
            row[f"{side}_commit"] = commit
    (repo / mapping).write_text(table)
    (repo / targets).write_text(json.dumps(rows))
    _git(repo, "add", "scripts", "docs")
    _git(repo, "commit", "-m", "reviewed main")
    for tag in ("v1.2.3", "v1.2.3-rc.0", "v0.1.0-pre.2", "v0.29.0"):
        _git(repo, "tag", "-a", tag, "-m", tag)
    _git(repo, "branch", "v0.5.0")
    _git(repo, "branch", "v0.6.0")
    return repo


def run_release_event(
    repo: Path, output: Path, tag: str, **overrides: str
) -> dict[str, str] | None:
    head = _git(repo, "rev-parse", "HEAD")
    output.write_text("")
    result = subprocess.run(
        ["bash", "-e", "-c", release_step("Validate release event and tag")],
        cwd=repo,
        env={
            "PATH": os.environ["PATH"],
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_REF_PROTECTED": "true",
            "GITHUB_SHA": head,
            "GITHUB_WORKFLOW_SHA": head,
            "GITHUB_REPOSITORY": "Dingxingdi/agent-search-gateway",
            "GITHUB_WORKFLOW_REF": (
                "Dingxingdi/agent-search-gateway/.github/workflows/release.yml@refs/heads/main"
            ),
            "GITHUB_RUN_ATTEMPT": "1",
            "TAG_NAME": tag,
            "OPERATION": "normal",
            "PREPARE_RUN_ID": "",
            "MANIFEST_SHA256": "",
            "ASG_RELEASE_TRANSITION": f"history:{head}",
            "PUSH_DELETED": "false",
            "PUSH_AFTER": head,
            "GITHUB_OUTPUT": str(output),
            **overrides,
        },
        capture_output=True,
        text=True,
    )
    lines = output.read_text().splitlines()
    if result.returncode:
        assert not lines
        return None
    return dict(line.split("=", 1) for line in lines)


def test_release_transition_starts_closed_and_separates_history_from_candidate(
    release_repo: Path, tmp_path: Path
) -> None:
    head = _git(release_repo, "rev-parse", "HEAD")
    output = tmp_path / "output"
    tag = "v0.29.0"
    ref = f"refs/tags/{tag}"
    push = {
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": ref,
        "GITHUB_WORKFLOW_REF": (
            f"Dingxingdi/agent-search-gateway/.github/workflows/release.yml@{ref}"
        ),
        "PUSH_AFTER": _git(release_repo, "rev-parse", ref),
        "GITHUB_SHA": head,
        "ASG_RELEASE_TRANSITION": "",
    }
    assert run_release_event(release_repo, output, tag, **push) is None
    authorized = {**push, "ASG_RELEASE_TRANSITION": f"release:{head}"}
    result = run_release_event(release_repo, output, tag, **authorized)
    assert result is not None and result["operation"] == "normal"
    assert result["target_commit"] == result["control_sha"] == head
    assert result["target_oid"] == push["PUSH_AFTER"]
    release = {"ASG_RELEASE_TRANSITION": f"release:{head}"}
    assert run_release_event(release_repo, output, tag, **release) == result
    for value in ("", f"history:{head}", "release:" + "0" * 40, f"release:{head}\n", head):
        invalid = {**authorized, "ASG_RELEASE_TRANSITION": value}
        assert run_release_event(release_repo, output, tag, **invalid) is None
    for change in (
        {"GITHUB_RUN_ATTEMPT": "2"},
        {"GITHUB_REF_PROTECTED": "false"},
        {"GITHUB_WORKFLOW_SHA": "f" * 40},
        {"GITHUB_WORKFLOW_REF": "other.yml@refs/heads/main"},
        {"GITHUB_REPOSITORY": "fork/agent-search-gateway"},
        {"PUSH_DELETED": "true"},
    ):
        assert run_release_event(release_repo, output, tag, **(authorized | change)) is None
        assert run_release_event(release_repo, output, tag, **(release | change)) is None
    for value in ("", f"release:{head}", f"history:{head[:-1]}", f"history:{head}\n"):
        for history in ("v0.1.0", "v0.5.0"):
            for operation in (
                {},
                {"OPERATION": "prepare-history"},
                {
                    "OPERATION": "publish-history",
                    "PREPARE_RUN_ID": "3",
                    "MANIFEST_SHA256": "a" * 64,
                },
            ):
                assert (
                    run_release_event(
                        release_repo, output, history, ASG_RELEASE_TRANSITION=value, **operation
                    )
                    is None
                )
    for ordinary in ("v1.2.3", "v1.2.3-rc.0"):
        assert run_release_event(
            release_repo, output, ordinary, ASG_RELEASE_TRANSITION="", GITHUB_RUN_ATTEMPT="2"
        )


def test_transition_rejects_nonstandard_control_id_even_if_every_value_matches() -> None:
    from scripts.release_migration import manifest

    repository = "Dingxingdi/agent-search-gateway"
    control = "f" * 64
    ref = "refs/heads/main"
    env = {
        "GITHUB_REF": ref,
        "GITHUB_REF_PROTECTED": "true",
        "GITHUB_REPOSITORY": repository,
        "GITHUB_WORKFLOW_REF": f"{repository}/.github/workflows/release.yml@{ref}",
        "GITHUB_WORKFLOW_SHA": control,
        "GITHUB_RUN_ATTEMPT": "1",
        "ASG_RELEASE_TRANSITION": f"history:{control}",
    }
    with pytest.raises(ValueError):
        manifest._check_transition(env, control, "history")


@pytest.mark.parametrize("target", ["HEAD~", "HEAD"])
def test_candidate_requires_annotated_tag_at_the_approved_commit(
    release_repo: Path, tmp_path: Path, target: str
) -> None:
    repo = shutil.copytree(release_repo, tmp_path / "repo")
    tag = "v0.29.0"
    _git(repo, "tag", "-f", *(["-a", "-m", tag] if target != "HEAD" else []), tag, target)
    head = _git(repo, "rev-parse", "HEAD")
    assert (
        run_release_event(repo, tmp_path / "out", tag, ASG_RELEASE_TRANSITION=f"release:{head}")
        is None
    )


def test_candidate_receipt_comes_from_first_attempt_on_reviewed_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import verify_pypi_distributions as verifier
    from scripts.release_migration import ledger, manifest

    route = release_jobs()["route"]
    assert "candidate_digest: ${{ steps.previous.outputs.digest }}" in route
    assert "if: steps.release_tag.outputs.tag_ref == 'refs/tags/v0.29.0'" in route
    assert "TARGET_OID: ${{ steps.release_tag.outputs.target_oid }}" in route
    assert "CONTROL_SHA: ${{ steps.release_tag.outputs.control_sha }}" in route
    assert "GH_TOKEN: ${{ github.token }}" in route
    assert "candidate_run: ${{ steps.previous.outputs.run }}" in route
    step_source = release_step("Recover the original candidate manifest digest")
    assert "candidate_artifact: ${{ steps.previous.outputs.artifact }}" in route
    assert "digest, run, artifact = candidate_receipt(" in step_source
    assert 'print(f"run={run}")' in step_source
    assert 'print(f"artifact={artifact}")' in step_source

    control, oid, digest = "1" * 40, "2" * 40, "a" * 64
    repository = {"full_name": ledger.REPOSITORY}
    current = dict(
        id=4,
        head_sha=control,
        head_branch="main",
        path=".github/workflows/release.yml",
        event="workflow_dispatch",
        status="in_progress",
        display_title="Release v0.29.0",
        repository=repository,
        head_repository=repository,
    )
    prior = dict(current, id=1, event="push", head_branch="v0.29.0", status="completed")
    runs = [current]
    build = dict(
        name="Verify and build distributions",
        status="completed",
        run_id=1,
        run_attempt=1,
        conclusion="failure",
    )
    step = dict(name=f"Attest build provenance {oid} {digest}")
    proof = dict(build, name="Attest build provenance", steps=[step], conclusion="skipped")
    archive = dict(id=101, name="distributions", expired=False)
    latest = dict(archive, id=103, workflow_run=dict(id=3, head_sha=control))
    newer = [latest]

    def api(path: str) -> object:
        if path == f"actions/workflows/release.yml/runs?head_sha={control}&per_page=100&page=1":
            return dict(workflow_runs=runs, total_count=len(runs))
        if path == "actions/runs/1/artifacts?name=distributions&per_page=100":
            return dict(artifacts=[archive], total_count=1)
        if path == "actions/runs/3/artifacts?name=distributions&per_page=100":
            return dict(artifacts=newer, total_count=len(newer))
        if path == "actions/runs/3/attempts/1/jobs?per_page=100":
            second = dict(proof, run_id=3, steps=[second_step])
            return dict(jobs=[dict(build, run_id=3), second], total_count=2)
        assert path == "actions/runs/1/attempts/1/jobs?per_page=100"
        return dict(jobs=[build, proof], total_count=2)

    public: dict[str, str] = {}
    monkeypatch.setattr(ledger, "github", api)
    monkeypatch.setattr(verifier, "fetch_github", lambda *args, **kwargs: public)
    monkeypatch.setattr(verifier, "fetch_index", lambda version: None)

    def recover() -> tuple[str, str, str]:
        return manifest.candidate_receipt("4", control, oid)

    assert recover() == ("initial", "", "")
    runs.append(prior)
    assert recover() == ("initial", "", "")
    public["wheel"] = "a" * 64
    with pytest.raises(ValueError):
        recover()
    build["conclusion"] = proof["conclusion"] = "success"
    assert recover() == (digest, "1", "101")
    second_step = step.copy()
    runs.append(dict(prior, id=3, event="workflow_dispatch", head_branch="main"))
    assert recover() == (digest, "3", "103")
    latest["expired"] = True
    assert recover() == (digest, "1", "101")
    newer.clear()
    assert recover() == (digest, "1", "101")
    with monkeypatch.context() as patch:
        patch.setitem(archive, "expired", True)
        with pytest.raises(ValueError, match="no unexpired distributions artifact"):
            recover()
    # A missing archive cannot hide conflicting receipts.
    second_step["name"] = f"Attest build provenance {oid} {'c' * 64}"
    with pytest.raises(ValueError):
        recover()
    runs.pop()
    with monkeypatch.context() as patch:
        patch.setitem(current, "event", "push")
        patch.setitem(current, "head_branch", "v0.29.0")
        with pytest.raises(ValueError):
            recover()
    for record, key, value in (
        (prior, "head_sha", "f" * 40),
        (prior, "status", "waiting"),
        (prior, "head_branch", "other"),
        (proof, "run_attempt", 2),
        (step, "name", "Attest build provenance"),
        (step, "name", f"Attest build provenance {'b' * 40} {digest}"),
    ):
        with monkeypatch.context() as patch:
            patch.setitem(record, key, value)
            with pytest.raises(ValueError):
                recover()


def test_candidate_artifact_rejects_inconsistent_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts.release_migration import ledger, manifest

    control = "a" * 40
    entry = dict(id=123, name="distributions", expired=False)
    for response in (
        dict(total_count=1, artifacts=[]),
        dict(total_count=2, artifacts=[entry, entry]),
        dict(total_count=1, artifacts=[dict(entry, expired="false")]),
        dict(total_count=1, artifacts=[dict(entry, id=True)]),
        dict(total_count=1, artifacts=[dict(entry, name="other")]),
        dict(total_count=1, artifacts=[dict(entry, workflow_run=dict(id=9, head_sha=control))]),
        dict(total_count=1, artifacts=[dict(entry, workflow_run=dict(id=7, head_sha="b" * 40))]),
    ):
        monkeypatch.setattr(ledger, "github", lambda path, data=response: data)
        with pytest.raises(ValueError):
            manifest._candidate_artifact(7, control)


def test_candidate_recovery_restores_bytes_instead_of_rebuilding() -> None:
    build = release_jobs()["build"]
    restore = build.split("      - name: Restore the original candidate distributions\n")[1]
    download, rest = restore.split("      - name: Build distributions\n")
    assert "if: needs.route.outputs.candidate_run != ''" in download
    assert "actions/download-artifact@" in download
    assert "github-token: ${{ github.token }}" in download
    assert "run-id: ${{ needs.route.outputs.candidate_run }}" in download
    assert "artifact-ids: ${{ needs.route.outputs.candidate_artifact }}" in download
    assert "merge-multiple: true\n          path: dist/" in download
    assert rest.startswith("        if: needs.route.outputs.candidate_run == ''\n")
    assert rest.index("uv build") < rest.index("Verify distributions against GitHub and PyPI")
    assert rest.index("Verify distributions against GitHub and PyPI") < rest.index(
        "Bind the candidate distribution pair"
    )


def test_candidate_recovery_requires_the_original_pair_before_attestation(tmp_path: Path) -> None:
    build = release_jobs()["build"]
    assert "CANDIDATE_DIGEST: ${{ needs.route.outputs.candidate_digest }}" in build
    assert "TARGET_OID: ${{ needs.route.outputs.target_oid }}" in build
    assert "candidate_receipt: ${{ steps.receipt.outputs.candidate_receipt }}" in build
    assert (
        "Attest build provenance ${{ needs.build.outputs.candidate_receipt }}"
        in release_jobs()["provenance"]
    )
    assert "MANIFEST: ${{ steps.identity.outputs.manifest }}" in build
    assert build.index("Bind the candidate distribution pair") < build.index(
        "actions/upload-artifact@"
    )
    script = release_step("Bind the candidate distribution pair")
    pair = {"wheel": "a" * 64, "sdist": "b" * 64}
    digest = hashlib.sha256(
        json.dumps(pair, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    output = tmp_path / "output"

    def build_pair(expected: str, files: dict[str, str]) -> bool:
        output.write_text("")
        result = subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", script],
            cwd=tmp_path,
            env={
                "PATH": os.environ["PATH"],
                "GITHUB_OUTPUT": str(output),
                "MANIFEST": json.dumps(files),
                "CANDIDATE_DIGEST": expected,
                "TARGET_OID": "f" * 40,
            },
            capture_output=True,
        )
        return result.returncode == 0

    for expected in ("initial", digest):
        assert build_pair(expected, pair)
        assert f"candidate_receipt={'f' * 40} {digest}" in output.read_text().splitlines()
    assert not build_pair("", pair)
    # GitHub may already have the exact wheel but no sdist yet.
    assert not build_pair(digest, dict(pair, sdist="c" * 64))
    assert not output.read_text()


def test_migration_tags_publish_only_from_controlled_main_dispatch(
    tmp_path: Path, release_repo: Path
) -> None:
    tag = "v0.5.0"
    output = tmp_path / "output"
    push = {
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": f"refs/tags/{tag}",
        "GITHUB_SHA": _git(release_repo, "rev-parse", f"refs/tags/{tag}^{{commit}}"),
        "PUSH_AFTER": _git(release_repo, "rev-parse", f"refs/tags/{tag}"),
    }
    assert run_release_event(release_repo, output, tag, **push) is None
    assert run_release_event(release_repo, output, tag) is None
    assert run_release_event(release_repo, output, "v1.0.0") is None
    prepared = run_release_event(release_repo, output, tag, OPERATION="prepare-history")
    assert prepared is not None and prepared["operation"] == "prepare-history"
    assert prepared["target_oid"] == push["PUSH_AFTER"]
    assert prepared["target_commit"] == push["GITHUB_SHA"]
    assert prepared["mode"] == "rebuild"
    assert prepared["control_sha"] == _git(release_repo, "rev-parse", "HEAD")
    retained = run_release_event(release_repo, output, "v0.1.0", OPERATION="prepare-history")
    assert retained is not None and retained["mode"] == "retain"
    publish = {"OPERATION": "publish-history", "PREPARE_RUN_ID": "43", "MANIFEST_SHA256": "a" * 64}
    delivered = run_release_event(release_repo, output, tag, **publish)
    assert delivered == {**prepared, "operation": "publish-history"}
    for change in (
        {"GITHUB_REF": "refs/heads/v0.5.0"},
        {"GITHUB_REF": "refs/tags/v0.5.0"},
        {"GITHUB_REF_PROTECTED": "false"},
        {"GITHUB_SHA": "0" * 40},
        {"GITHUB_WORKFLOW_SHA": "0" * 40},
        {"ASG_RELEASE_TRANSITION": ""},
        {"GITHUB_REPOSITORY": "fork/agent-search-gateway"},
        {"GITHUB_RUN_ATTEMPT": "2"},
        {"GITHUB_WORKFLOW_REF": "other.yml@refs/heads/main"},
        {"PUSH_DELETED": "true"},
    ):
        assert run_release_event(release_repo, output, tag, **publish, **change) is None

    for invalid in (
        {"OPERATION": "normal"},
        {"OPERATION": "prepare-history"},
        {"OPERATION": "publish-HISTORY"},
        {"PREPARE_RUN_ID": "042"},
        {"PREPARE_RUN_ID": ""},
        {"MANIFEST_SHA256": ""},
        {"MANIFEST_SHA256": "a" * 63 + "\n"},
    ):
        assert run_release_event(release_repo, output, tag, **(publish | invalid)) is None
    for unknown in ("v0.6.0", "v0.29.0", "v1.2.3", "v1.0.0", "refs/tags/v0.5.0"):
        assert run_release_event(release_repo, output, unknown, **publish) is None
    assert run_release_event(release_repo, output, "v0.1.0") is None
    assert run_release_event(release_repo, output, tag, **push, **publish) is None

    ordinary_push = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/tags/v1.2.3"}
    for deletion in ({"PUSH_DELETED": "true"}, {"PUSH_AFTER": "0" * 40}):
        assert (
            run_release_event(release_repo, output, "v1.2.3", **ordinary_push, **deletion) is None
        )


@pytest.mark.parametrize("moved", ["v0.5.0", "v1.0.0", "v0.1.0"])
def test_history_rejects_replaced_tag_even_at_same_commit(
    tmp_path: Path, release_repo: Path, moved: str
) -> None:
    repo = shutil.copytree(release_repo, tmp_path / "repo")
    commit = _git(repo, "rev-parse", f"refs/tags/{moved}^{{commit}}")
    _git(repo, "tag", "-f", "-a", moved, "-m", "replacement", commit)
    target = "v0.1.0" if moved == "v0.1.0" else "v0.5.0"
    assert run_release_event(repo, tmp_path / "output", target, OPERATION="prepare-history") is None


@pytest.mark.parametrize(
    "tag", ["v0.1.0", "v0.2.0", "v0.2.1", "v0.2.2", "v0.3.0", "v0.4.0", "v0.5.0"]
)
def test_history_prepare_cannot_publish_or_rebuild_retained_files(
    tmp_path: Path, release_repo: Path, tag: str
) -> None:
    event = run_release_event(release_repo, tmp_path / "out", tag, OPERATION="prepare-history")
    assert event and event["operation"] == "prepare-history"
    jobs = release_jobs()
    assert "history-prepare" in jobs, "no isolated historical verification job"
    rebuild = tag == "v0.5.0"
    assert (event["mode"] == "rebuild") == rebuild
    build, prepare = jobs["history-build"], jobs["history-prepare"]
    assert "    needs: route\n" in build
    assert (
        "github.run_attempt == 1 && needs.route.outputs.operation == 'prepare-history' && "
        "needs.route.outputs.mode == 'rebuild'" in " ".join(build.split())
    )
    assert "    needs: [route, history-build]\n" in prepare
    condition = " ".join(prepare.partition("    if: >-")[2].partition("    runs-on:")[0].split())
    assert condition == (
        "!cancelled() && needs.route.result == 'success' && "
        "github.run_attempt == 1 && needs.route.outputs.operation == 'prepare-history' && "
        "((needs.route.outputs.mode == 'retain' && needs.history-build.result == 'skipped') || "
        "(needs.route.outputs.mode == 'rebuild' && needs.history-build.result == 'success'))"
    )
    for job in (build, prepare):
        assert "ref: ${{ needs.route.outputs.control_sha }}" in job
        assert "ref: ${{ needs.route.outputs.target_commit }}" in job
        assert job.count("persist-credentials: false") == 2
        assert "path: source" in job and "path: control" in job
        assert "working-directory: control" in job
        assert "GH_TOKEN" not in build and "outputs:" not in build
    assert "if: needs.route.outputs.mode == 'rebuild'" in prepare
    assert "needs.history-build.outputs" not in prepare
    assert prepare.count("actions/upload-artifact@") == 2
    assert prepare.count("retention-days: 30") == 2
    assert "history-pair-${{ github.run_id }}" in prepare
    assert "history-manifest-${{ github.run_id }}" in prepare
    running = [prepare, jobs["history-receipt"]]
    if rebuild:
        running.extend([build, jobs["history-provenance"]])
    assert sum(j.count("scripts.release_migration.preparation build") for j in running) == int(
        rebuild
    )
    assert sum(j.count("actions/attest-build-provenance@") for j in running) == int(rebuild)
    assert f"needs.route.outputs.operation == 'normal' && {CANDIDATE_ATTEMPT}" in " ".join(
        jobs["build"].split()
    )
    assert (
        "    if: github.run_attempt == 1 && needs.route.outputs.operation == 'publish-history'\n"
        in jobs["history-verify"]
    )
    proof = jobs["history-provenance"]
    assert "needs: [route, history-prepare]" in proof
    assert "if: github.run_attempt == 1 && needs.route.outputs.mode == 'rebuild'" in proof
    assert "artifact-ids: ${{ needs.history-prepare.outputs.artifact_id }}" in proof
    assert "actions/checkout@" not in proof and "scripts/" not in proof
    assert proof.index(f"{VERIFIER} preflight") < proof.index("actions/attest-build-provenance@")
    assert 'subject-path: "dist/*"' in proof
    assert "needs: history-prepare" in jobs["history-receipt"]
    assert "needs.history-prepare.outputs.manifest_id" in jobs["history-receipt"]
    assert "needs.history-prepare.outputs.manifest_sha256" in jobs["history-receipt"]


def test_history_publish_rechecks_identity_and_never_clobbers(
    tmp_path: Path, release_repo: Path
) -> None:
    tag = "v0.5.0"
    request = {"OPERATION": "publish-history", "PREPARE_RUN_ID": "43", "MANIFEST_SHA256": "a" * 64}
    event = run_release_event(release_repo, tmp_path / "output", tag, **request)
    assert event and event["operation"] == "publish-history" and event["mode"] == "rebuild"
    job = release_jobs()["publish"]
    assert "--clobber" not in job and "gh release view" not in job
    script = release_step("Create or update GitHub Release")
    # The mock endpoint stores asset IDs as inodes. A lost response after writing
    # the wheel must leave that exact asset in place on every subsequent dispatch.
    files = packages(tag[1:])
    hashes = {name: hashlib.sha256(payload).hexdigest() for name, payload in files.items()}
    wheel, sdist = sorted(files)
    server = tmp_path / "release"
    endpoint = """
    gh() {
      [[ "$1" == release && "$3" == "$TAG_NAME" ]]
      case "$2" in
        create) mkdir "$SERVER" ;;
        upload)
          shift 3
          for asset in "$@"; do
            ln "$asset" "$SERVER/"
            if [[ "$asset" == *.whl ]]; then return 124; fi
          done ;;
        *) return 2 ;;
      esac
    }
    jq() {
      python3 -I -c 'import sys,json; print(str(json.loads(input())[sys.argv[1]]).lower())' "${2#.}"
    }
    """
    transport = """
import hashlib, os, sys
from pathlib import Path
sys.path.insert(0, os.environ["CONTROL"])
from scripts import verify_pypi_distributions as verifier
server = Path(os.environ["SERVER"])
def read(repo, tag, **kwargs):
    if not server.exists():
        return None
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in server.iterdir()}
verifier.fetch_github = read
def check_target(repo, tag, target, token):
    assert target == os.environ["TARGET_OID"] + ":" + os.environ["TARGET_COMMIT"]
verifier._check_target = check_target
raise SystemExit(verifier.main(lookup=lambda version: None))
"""
    for attempt in range(3):
        root = tmp_path / str(attempt)
        (root / "dist").mkdir(parents=True)
        for name, data in files.items():
            (root / "dist" / name).write_bytes(data)
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", endpoint + script],
            cwd=root,
            env={
                "PATH": os.environ["PATH"],
                "CONTROL": str(ROOT),
                "SERVER": str(server),
                "TAG_NAME": tag,
                "GITHUB_REPOSITORY": "Dingxingdi/agent-search-gateway",
                "EXPECTED_VERSION": tag[1:],
                "EXPECTED_MANIFEST": json.dumps(hashes),
                "PYPI_VERIFIER_SOURCE": transport,
                "TARGET_OID": event["target_oid"],
                "TARGET_COMMIT": event["target_commit"],
            },
            text=True,
            capture_output=True,
        )
        assert result.returncode == (124 if not attempt else 0), result.stderr
        if not attempt:
            asset_id = (server / wheel).stat().st_ino
            assert not (server / sdist).exists()
        else:
            assert (server / wheel).stat().st_ino == asset_id
            assert {p.name: p.read_bytes() for p in server.iterdir()} == files


def test_publish_history_uses_a_fresh_read_only_verification_job() -> None:
    jobs = release_jobs()
    assert "history-verify" in jobs, "publication requires an independent receipt check"
    job = jobs["history-verify"]
    assert "    needs: route\n" in job
    assert (
        "    if: github.run_attempt == 1 && needs.route.outputs.operation == 'publish-history'\n"
        in job
    )
    assert job.count("actions/checkout@") == 1
    assert (
        "ref: refs/heads/main\n          fetch-depth: 0\n          persist-credentials: false"
        in job
    )
    assert "PREPARE_RUN_ID: ${{ inputs.prepare_run_id }}" in job
    assert "MANIFEST_SHA256: ${{ inputs.manifest_sha256 }}" in job
    assert "ASG_RELEASE_TRANSITION: ${{ vars.ASG_RELEASE_TRANSITION }}" in job
    assert "target_commit" not in job and "uv " not in job
    assert "GH_TOKEN: ${{ github.token }}" in job
    assert job.count("run:") == 1
    assert job.index("scripts.release_migration.preparation delivery") < job.index(
        "actions/upload-artifact@"
    )
    assert "path: delivery/dist/\n          if-no-files-found: error" in job
    for name in ("version", "manifest", "release_id", "asset_ids"):
        assert f"{name}: ${{{{ steps.checked.outputs.{name} }}}}" in job
    assert "artifact_id: ${{ steps.delivery.outputs.artifact-id }}" in job
    receipt = jobs["history-receipt"]
    assert (
        "Verified pair ${{ needs.history-prepare.outputs.artifact_id }} "
        "${{ needs.history-prepare.outputs.artifact_sha256 }}" in receipt
    )


def test_publishers_require_one_verified_path_and_skip_retained_github_writes() -> None:
    jobs = release_jobs()
    common = "!cancelled() && needs.route.result == 'success' && "
    normal = (
        f"needs.route.outputs.operation == 'normal' && {CANDIDATE_ATTEMPT} && "
        "needs.build.result == 'success' && "
        "needs.provenance.result == 'success' && needs.history-verify.result == 'skipped'"
    )
    history = (
        "needs.route.outputs.operation == 'publish-history' && github.run_attempt == 1 && "
        "needs.build.result == 'skipped' && needs.provenance.result == 'skipped' && "
        "needs.history-verify.result == 'success'"
    )

    def condition(name: str) -> str:
        job = jobs[name]
        return " ".join(job.partition("    if: >-")[2].partition("    runs-on:")[0].split())

    assert condition("publish") == (
        f"{common}(({normal}) || ({history} && needs.route.outputs.mode == 'rebuild'))"
    )
    assert condition("pypi-publish") == (
        f"{common}(({normal} && needs.publish.result == 'success' && "
        f"needs.history-catalog.result == 'skipped') || ({history} && "
        "((needs.route.outputs.mode == 'rebuild' && needs.publish.result == 'success' && "
        "needs.history-catalog.result == 'skipped') || "
        "(needs.route.outputs.mode == 'retain' && needs.publish.result == 'skipped' && "
        "needs.history-catalog.result == 'success'))))"
    )


def test_consumers_recheck_the_exact_tag_at_each_write_boundary() -> None:
    jobs = release_jobs()
    for name, mode in (("publish", "stage-github"), ("pypi-publish", "stage")):
        job = jobs[name]
        assert "TARGET_OID: ${{ needs.route.outputs.target_oid }}" in job
        assert "TARGET_COMMIT: ${{ needs.route.outputs.target_commit }}" in job
        command = job.split(f"{VERIFIER} {mode} ", 1)[1].split(")", 1)[0]
        assert '--target "$TARGET_OID:$TARGET_COMMIT"' in command
    script = release_step("Create or update GitHub Release")
    create = script.index("gh release create ")
    assert create < script.index("stage_release", create) < script.index("gh release upload ")


def test_retained_catalog_only_reads_the_inventory_and_gates_pypi() -> None:
    jobs = release_jobs()
    assert "history-catalog" in jobs, "retained tags must not bypass authenticated draft checks"
    job = jobs["history-catalog"]
    assert "needs: [route, history-verify]" in job
    assert "    if: >-\n" in job
    condition = " ".join(job.partition("    if: >-")[2].partition("    runs-on:")[0].split())
    assert condition == (
        "needs.route.outputs.operation == 'publish-history' && github.run_attempt == 1 && "
        "needs.route.outputs.mode == 'retain'"
    )
    assert job.count("run:") == 1 and "uses:" not in job and "environment:" not in job
    assert "GH_TOKEN: ${{ github.token }}" in job
    for name, source in (
        ("TAG_NAME", "inputs.tag_name"),
        ("REQUIRED_GITHUB", "needs.history-verify.outputs.release_id"),
        ("EXPECTED_ASSET_IDS", "needs.history-verify.outputs.asset_ids"),
        ("EXPECTED_MANIFEST", "needs.history-verify.outputs.manifest"),
    ):
        assert f"{name}: ${{{{ {source} }}}}" in job
    assert " ".join(job.split("run: |")[1].replace("\\\n", "").split()) == (
        f'{VERIFIER} catalog --tag "$TAG_NAME" {REPOSITORY} '
        '--require-github "$REQUIRED_GITHUB" --asset-ids "$EXPECTED_ASSET_IDS" '
        '--manifest "$EXPECTED_MANIFEST"'
    )
    assert "needs.history-catalog.result == 'success'" in jobs["pypi-publish"]


def test_local_archive_recovery_is_explicit_and_only_for_approved_rebuilds(
    release_repo: Path, tmp_path: Path
) -> None:
    publish = {
        "OPERATION": "publish-history",
        "PREPARE_RUN_ID": "43",
        "MANIFEST_SHA256": "a" * 64,
        "RECOVER_ARCHIVE": "true",
    }
    output = tmp_path / "output"
    assert run_release_event(release_repo, output, "v0.5.0", **publish)
    assert not run_release_event(release_repo, output, "v0.1.0", **publish)
    assert not run_release_event(release_repo, output, "v1.2.3", RECOVER_ARCHIVE="true")
    assert not run_release_event(
        release_repo, output, "v0.5.0", OPERATION="prepare-history", RECOVER_ARCHIVE="true"
    )
    for value in ("other", "https://example.invalid", "a" * 40, "true\n"):
        invalid = dict(publish, RECOVER_ARCHIVE=value)
        assert not run_release_event(release_repo, output, "v0.5.0", **invalid)

    jobs = release_jobs()
    for job in ("route", "history-verify"):
        assert "RECOVER_ARCHIVE: ${{ inputs.recover_archive" in jobs[job]
    assert "blob_oids: ${{ steps.seal.outputs.blob_oids }}" in jobs["history-prepare"]
    receipt = jobs["history-receipt"]
    assert "Recovery blobs ${{ needs.history-prepare.outputs.blob_oids }}" in receipt
    assert "uses:" not in receipt
    assert all(
        "recover_archive" not in jobs[name]
        for name in ("publish", "history-catalog", "pypi-publish")
    )
